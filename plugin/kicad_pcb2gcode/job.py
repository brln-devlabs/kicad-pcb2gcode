"""The export → pcb2gcode pipeline, independent of KiCad's API and of any GUI.

Layout of the output folder (``<project>/gcode`` by default)::

    gcode/
      millproject          configuration handed to pcb2gcode
      01_<name>_front.ngc  … G-code written by pcb2gcode, numbered in the order of work
      03_<name>_pocket.ngc pocket in the spoilboard (double-sided; written by the plugin)
      cam/                 intermediate files
        front.gbr back.gbr outline.gbr drill.drl
        <name>.kicad_pcb   copy of the open board (when exported from KiCad)
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Set, Tuple

from . import gerber, pocket, preview, tiling
from .boardfile import board_thickness, copper_zone_clearances, inner_copper_layers, read_board, special_via_kinds
from .export import (
    COPPER_LAYERS,
    OUTLINE_LAYER,
    drill_command,
    gerber_command,
    gerbers_fallback_command,
    gerbers_fallback_file,
    split_drill_files,
    split_separate_drill_files,
)
from .i18n import problem_text, tr
from .millproject import Inputs, extra_option, mask_settings, mill_diameters, render, validate
from .settings import PocketSettings, Settings
from .tools import fmt

Log = Callable[[str], None]
CAM_SUBDIR = "cam"


class JobError(Exception):
    """A failure with a message meant for the user."""


@dataclass
class JobRequest:
    board_file: str  # the .kicad_pcb kicad-cli reads (original or fresh copy)
    board_name: str  # used as pcb2gcode basename unless the settings override it
    output_dir: str
    kicad_cli: str
    pcb2gcode: str
    settings: Settings
    pcb2gcode_host: bool = False  # outside a Flatpak sandbox, via flatpak-spawn --host
    pcb2gcode_searched: List[str] = field(default_factory=list)


@dataclass
class JobResult:
    output_dir: str
    sides: str
    inputs: Inputs
    files: List[str] = field(default_factory=list)
    millproject_path: str = ""
    mask_inputs: Optional[Inputs] = None
    npth_inputs: Optional[Inputs] = None
    tiled: List[str] = field(default_factory=list)  # files with all copies of the board (tiling)


def _popen_kwargs() -> dict:
    kwargs = {}
    if sys.platform == "win32":
        kwargs["creationflags"] = 0x08000000  # CREATE_NO_WINDOW: no console flashing up
    return kwargs


def _run(cmd: List[str], log: Log, cwd: Optional[str] = None) -> int:
    """Run a command, streaming its merged output line by line into ``log``."""
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **_popen_kwargs(),
        )
    except OSError as exc:
        raise JobError(tr("Cannot start {}: {}", "Kann {} nicht starten: {}").format(cmd[0], exc)) from exc
    assert proc.stdout is not None
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            log("  " + line)
    return proc.wait()


def _quiet_run(cmd: List[str]) -> "subprocess.CompletedProcess[str]":
    return subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        text=True,
        encoding="utf-8",
        errors="replace",
        **_popen_kwargs(),
    )


def export_layer(req: JobRequest, layer: str, target: str, log: Log) -> None:
    aux = req.settings.general.use_aux_origin
    cam_dir = os.path.dirname(target)
    result = _quiet_run(gerber_command(req.kicad_cli, req.board_file, layer, target, aux))
    if result.returncode == 0 and os.path.isfile(target):
        return
    # Fall back to the multi-file command and rename its output.
    fallback = _quiet_run(gerbers_fallback_command(req.kicad_cli, req.board_file, layer, cam_dir, aux))
    produced = gerbers_fallback_file(cam_dir, req.board_file, layer)
    if fallback.returncode == 0 and os.path.isfile(produced):
        os.replace(produced, target)
        return
    details = (result.stdout or "").strip() or (fallback.stdout or "").strip()
    raise JobError(
        tr("kicad-cli could not export layer {}:\n{}", "kicad-cli konnte die Lage {} nicht exportieren:\n{}").format(
            layer, details
        )
    )


def export_drill(req: JobRequest, cam_dir: str, log: Log) -> Dict[str, Optional[str]]:
    """Export the drill file(s). Returns {"merged": …} or {"pth": …, "npth": …}
    with paths below ``cam_dir`` (None where KiCad wrote nothing)."""
    separate = req.settings.drill.holes != "merged"
    drill_dir = os.path.join(cam_dir, "drill")
    shutil.rmtree(drill_dir, ignore_errors=True)
    os.makedirs(drill_dir, exist_ok=True)
    result = _quiet_run(drill_command(req.kicad_cli, req.board_file, drill_dir,
                                      req.settings.general.use_aux_origin, separate=separate))
    if result.returncode != 0:
        raise JobError(
            tr("kicad-cli could not export the drill file:\n{}", "kicad-cli konnte die Bohrdatei nicht exportieren:\n{}").format(
                (result.stdout or "").strip()
            )
        )
    if separate:
        pth, npth, layer_pairs = split_separate_drill_files(drill_dir, req.board_file)
        produced = {"pth": pth, "npth": npth}
    else:
        merged, layer_pairs = split_drill_files(drill_dir, req.board_file)
        produced = {"merged": merged}
    if layer_pairs:
        raise JobError(_special_vias_message(["blind"]) + "\n" + ", ".join(os.path.basename(f) for f in layer_pairs))
    names = {"merged": "drill.drl", "pth": "drill_pth.drl", "npth": "drill_npth.drl"}
    for old in names.values():
        stale = os.path.join(cam_dir, old)
        if os.path.isfile(stale):
            os.remove(stale)
    targets: Dict[str, Optional[str]] = {}
    for kind, path in produced.items():
        if path is None:
            targets[kind] = None
            continue
        target = os.path.join(cam_dir, names[kind])
        os.replace(path, target)
        targets[kind] = target
    shutil.rmtree(drill_dir, ignore_errors=True)
    return targets


def _special_vias_message(kinds: List[str]) -> str:
    names = {"blind": tr("blind/buried", "Blind-/Buried-"), "buried": tr("blind/buried", "Blind-/Buried-"),
             "micro": tr("micro", "Micro-")}
    label = tr(" and ", " und ").join(sorted({names.get(k, k) for k in kinds}))
    return tr(
        "The board uses {} vias. They end in inner layers and cannot be made by milling and drilling.",
        "Das Board verwendet {}Vias. Sie enden in Innenlagen und lassen sich durch Fräsen und Bohren nicht herstellen.",
    ).format(label)


def check_layer_stack(req: JobRequest, cam_dir: str, log: Log) -> None:
    """Refuse boards milling cannot make: inner layers with copper (unless the
    user opted to mill the outer layers only) and blind, buried or micro vias."""
    text = read_board(req.board_file)
    vias = special_via_kinds(text)
    if vias:
        raise JobError(_special_vias_message(vias))
    inner = inner_copper_layers(text)
    if not inner:
        return
    inner_dir = os.path.join(cam_dir, "inner")
    os.makedirs(inner_dir, exist_ok=True)
    used = []
    for layer in inner:
        target = os.path.join(inner_dir, layer.replace(".", "_") + ".gbr")
        export_layer(req, layer, target, log)
        if gerber.layer_stats(target).draws:
            used.append(layer)
    count = len(inner) + 2
    if not used:
        log(tr("Note: the board has {} copper layers, the inner layers are empty.",
               "Hinweis: Das Board hat {} Kupferlagen, die Innenlagen sind leer.").format(count))
        return
    if not req.settings.general.outer_layers_only:
        raise JobError(tr(
            "The board has {} copper layers and {} carry copper. Isolation milling can only make "
            "the top and bottom side.\nTo ignore the inner layers on purpose, tick 'Mill outer "
            "layers only' in the General tab.",
            "Das Board hat {} Kupferlagen, {} sind belegt. Isolationsfräsen kann nur Ober- und "
            "Unterseite herstellen.\nUm die Innenlagen bewusst zu ignorieren, im Reiter Allgemein "
            "„Nur Außenlagen fräsen“ ankreuzen.",
        ).format(count, ", ".join(used)))
    log(tr("Warning: ignoring copper on {} - those connections will be missing.",
           "Warnung: Kupfer auf {} wird ignoriert - diese Verbindungen fehlen.").format(", ".join(used)))


def isolation_hint(req: JobRequest, sides: str, log: Log) -> None:
    """Copper pours leave gaps of the zone clearance only; a much wider
    isolation width mills hardly more there but costs pcb2gcode a lot of time
    (every extra pass is a geometry operation on the whole pour)."""
    width = req.settings.isolation.isolation_width
    layers = {"front": ["F.Cu"], "back": ["B.Cu"], "both": ["F.Cu", "B.Cu"]}.get(sides, [])
    zones = [(layer, c) for layer, c in copper_zone_clearances(read_board(req.board_file)) if layer in layers]
    if not zones or width <= 0:
        return
    clearance = max(c for _, c in zones)
    if width <= clearance + 1e-9:
        return
    log(tr("Note: copper pours on {} leave gaps of {} mm. An isolation width of {} mm mills hardly more "
           "there but makes pcb2gcode much slower; {} to {} mm is usually enough (tab Isolation).",
           "Hinweis: Kupferflächen auf {} lassen {} mm Abstand. Eine Isolationsbreite von {} mm fräst dort "
           "kaum mehr frei, macht pcb2gcode aber deutlich langsamer; {} bis {} mm reichen meist (Reiter Isolation).")
        .format(", ".join(sorted({layer for layer, _ in zones})), fmt_mm(clearance), fmt_mm(width),
                fmt_mm(clearance / 2), fmt_mm(clearance)))


def fmt_mm(value: float) -> str:
    text = "{:.2f}".format(value).rstrip("0").rstrip(".")
    return text.replace(".", ",") if tr("en", "de") == "de" else text


def _rel(path: str, start: str) -> str:
    return os.path.relpath(path, start).replace(os.sep, "/")


def prepare_inputs(req: JobRequest, log: Log) -> "tuple[Inputs, str, Dict[str, Optional[Inputs]]]":
    """Export everything pcb2gcode needs into ``<output>/cam``; return the
    inputs of the main run (paths relative to the output folder), the chosen
    copper sides and the inputs of the extra runs ("npth", "mask"; None where
    a run is not needed)."""
    s = req.settings
    out = req.output_dir
    cam_dir = os.path.join(out, CAM_SUBDIR)
    os.makedirs(cam_dir, exist_ok=True)
    inputs = Inputs()
    check_layer_stack(req, cam_dir, log)

    wanted = s.general.sides
    sides_to_export = ["front", "back"] if wanted in ("auto", "both") else [wanted]
    copper = {}
    for side in sides_to_export:
        layer = COPPER_LAYERS[side]
        target = os.path.join(cam_dir, side + ".gbr")
        log(tr("Exporting {} ...", "Exportiere {} ...").format(layer))
        export_layer(req, layer, target, log)
        copper[side] = target

    if wanted == "auto":
        front = gerber.layer_stats(copper["front"])
        back = gerber.layer_stats(copper["back"])
        chosen = gerber.choose_sides(front, back)
        names = {"front": tr("front (F.Cu)", "Oberseite (F.Cu)"),
                 "back": tr("back (B.Cu)", "Unterseite (B.Cu)"),
                 "both": tr("both sides", "beide Seiten")}
        log(tr("Copper with traces: {} -> milling {}.", "Kupfer mit Leiterbahnen: {} -> fräse {}.").format(
            "F.Cu {}/B.Cu {}".format(front.draws, back.draws), names[chosen]))
    else:
        chosen = wanted
        stats = gerber.layer_stats(copper[chosen]) if chosen != "both" else None
        if stats is not None and stats.empty:
            log(tr("Warning: {} is empty.", "Warnung: {} ist leer.").format(COPPER_LAYERS[chosen]))

    isolation_hint(req, chosen, log)
    if chosen in ("front", "both"):
        inputs.front = _rel(copper["front"], out)
    if chosen in ("back", "both"):
        inputs.back = _rel(copper["back"], out)

    g = s.general
    if g.export_outline or g.zero_start or g.double_sided or s.tiles.enabled:
        # Also needed when the outline is not cut: its rectangle defines the
        # origin, the flip axis and the size of each copy when tiling.
        target = os.path.join(cam_dir, "outline.gbr")
        log(tr("Exporting {} ...", "Exportiere {} ...").format(OUTLINE_LAYER))
        export_layer(req, OUTLINE_LAYER, target, log)
        inputs.board_box = gerber.outline_box(target)
        box = inputs.board_box
        if box is not None:
            log(tr("Board outline: {:.3f} x {:.3f} mm", "Platinenkontur: {:.3f} x {:.3f} mm").format(box.width, box.height))
        if g.export_outline:
            if box is not None and gerber.layer_stats(target).draws:
                inputs.outline = _rel(target, out)
            else:
                log(tr("No board outline on Edge.Cuts - skipping outline.",
                       "Keine Platinenkontur auf Edge.Cuts - Kontur wird übersprungen."))
        if box is None and g.zero_start and not g.double_sided:
            log(tr("No board outline: pcb2gcode places the origin itself (with a margin), "
                   "a bottom side is mirrored into negative X.",
                   "Keine Platinenkontur: pcb2gcode legt den Nullpunkt selbst fest (mit Rand), "
                   "eine Unterseite wird in den negativen X-Bereich gespiegelt."))

    npth_inputs = None
    if s.general.export_drill:
        log(tr("Exporting drill file ...", "Exportiere Bohrdatei ..."))
        drills = export_drill(req, cam_dir, log)

        def usable(kind: str) -> Optional[str]:
            path = drills.get(kind)
            return _rel(path, out) if path and gerber.drill_hits(path) else None

        mode = s.drill.holes
        if mode == "merged":
            inputs.drill = usable("merged")
        elif mode in ("pth", "npth"):
            inputs.drill = usable(mode)
            log(tr("Drilling {} holes only.", "Es werden nur {}-Löcher gebohrt.").format(mode.upper()))
        else:  # separate: plated holes in the main run, non-plated ones in a run of their own
            inputs.drill = usable("pth")
            npth = usable("npth")
            if npth:
                npth_inputs = Inputs(drill=npth, board_box=inputs.board_box)
            if not inputs.drill:
                log(tr("No plated holes (PTH).", "Keine durchkontaktierten Löcher (PTH)."))
            if not npth:
                log(tr("No non-plated holes (NPTH).", "Keine nicht durchkontaktierten Löcher (NPTH)."))
        if not inputs.drill and npth_inputs is None:
            log(tr("No holes - skipping drilling.", "Keine Bohrungen - Bohren wird übersprungen."))

    mask_inputs = None
    if s.mask.enabled:
        mask_inputs = Inputs(board_box=inputs.board_box, invert=True)
        for side, layer in (("front", "F.Mask"), ("back", "B.Mask")):
            target = os.path.join(cam_dir, "mask_{}.gbr".format(side))
            log(tr("Exporting {} ...", "Exportiere {} ...").format(layer))
            export_layer(req, layer, target, log)
            if gerber.layer_stats(target).empty:
                log(tr("{} has no openings - skipped.", "{} hat keine Öffnungen - übersprungen.").format(layer))
            else:
                setattr(mask_inputs, side, _rel(target, out))
        if not mask_inputs.mills:
            mask_inputs = None

    if g.double_sided and inputs.outline:
        # The board is cut out of the blank from the top, before it is turned
        # over into the frame or the pocket.
        inputs.cut_side = "front"
        if s.pocket.enabled:
            log(tr("Double-sided: the outline is cut from the top, out of the blank, before the board is turned "
                   "over into the pocket.",
                   "Doppelseitig: Die Kontur wird von oben aus dem Rohling gefräst, bevor die Platine gewendet in "
                   "die Tasche kommt."))
        else:
            log(tr("Double-sided: the outline is cut from the top, out of the blank, before the board is turned "
                   "over into the frame.",
                   "Doppelseitig: Die Kontur wird von oben aus dem Rohling gefräst, bevor die Platine gewendet in "
                   "den Rahmen kommt."))

    return inputs, chosen, {"npth": npth_inputs, "mask": mask_inputs}


def _job_name(path: str) -> str:
    """"front", "drill", "mask_back" … from a pcb2gcode output file name."""
    stem = os.path.splitext(os.path.basename(path))[0]
    for job in ("mask_front", "mask_back", "npth_drill", "npth_milldrill"):
        if stem.endswith("_" + job):
            return job
    return stem.rsplit("_", 1)[-1]


HOLE_JOBS = ("drill", "milldrill", "npth_drill", "npth_milldrill")


def holes_after_mask(jobs: Set[str]) -> bool:
    """Double-sided machining drills after the solder mask when there is one,
    so no lacquer runs into the holes - at the very end, board by board."""
    return any(job in jobs for job in ("mask_front", "mask_back"))


def blank_jobs(jobs: Set[str]) -> Set[str]:
    """Double-sided machining: the jobs milled on the blank, before the board
    is cut out - top side, outline and the holes unless they come after the
    solder mask. Without an outline the blank already has the board's size
    and goes into the frame or pocket right away: nothing is milled on a
    larger blank."""
    if "outline" not in jobs:
        return set()
    on_blank = {"front", "outline"}
    if not holes_after_mask(jobs):
        on_blank.update(HOLE_JOBS)
    return on_blank & set(jobs)


def tiled_jobs(jobs: Set[str], settings: Settings) -> Set[str]:
    """The jobs whose files get all copies of the board: every one without
    double-sided machining, only those on the blank with it."""
    if not settings.tiles.enabled:
        return set()
    if settings.general.double_sided:
        return blank_jobs(jobs)
    return set(jobs) - {"pocket"}


# A step of the order of work: (job, label) runs a G-code file, (None, text)
# is something the operator does.
Step = Tuple[Optional[str], str]


def frame_plan(jobs: Set[str], inputs: Inputs, flip_axis: str,
               pocket_settings: Optional[PocketSettings] = None,
               layout: Optional[tiling.Layout] = None) -> List[Step]:
    """The order of work for double-sided machining, given the jobs that
    have a G-code file ("front", "drill", "mask_back" ...).

    With an outline, the top side, the holes and the outline are milled from
    the top on a blank larger than the board. The cut-out board is then
    turned over into a frame of its size or into a pocket milled into the
    spoilboard - X0/Y0 may be set anew for it, at the lower-left corner of
    the frame or pocket - and the bottom side is milled. Without an outline
    (a blank of the final size) the blank goes into the frame or pocket
    first.

    The solder mask comes last: after it is applied and cured the board goes
    back in with the side up that came off the machine, those openings are
    milled, the board is turned over and the other side follows. When there
    are solder mask openings, the holes are drilled at the very end, after
    the mask, top side up.

    With tiling (``layout``) the jobs on the blank cover all copies of the
    board; after they are cut out every file is for one board."""
    box = inputs.board_box
    size = "{:.2f} x {:.2f} mm".format(box.width, box.height) if box else "?"
    flip = (tr("left/right (about the vertical centre line)", "links/rechts (um die senkrechte Mittelachse)")
            if flip_axis == "leftright" else
            tr("top/bottom (about the horizontal centre line)", "oben/unten (um die waagerechte Mittelachse)"))
    side_up = {"front": tr("top side up", "Oberseite oben"), "back": tr("bottom side up", "Unterseite oben")}
    in_pocket = "pocket" in jobs
    masks = [job for job in ("mask_front", "mask_back") if job in jobs]
    holes = [job for job in HOLE_JOBS if job in jobs]
    holes_last = holes_after_mask(jobs)  # no lacquer in the holes: drill after the solder mask
    tiled = blank_jobs(jobs) if layout is not None and layout.count > 1 else set()
    split = "npth_drill" in jobs or "npth_milldrill" in jobs
    hole_labels = {"drill": tr("drill PTH", "bohren PTH") if split else tr("drill", "bohren"),
                   "milldrill": tr("mill holes PTH", "Löcher fräsen PTH") if split else tr("mill holes", "Löcher fräsen"),
                   "npth_drill": tr("drill NPTH", "bohren NPTH"),
                   "npth_milldrill": tr("mill holes NPTH", "Löcher fräsen NPTH")}

    steps: List[Step] = []
    state = {"up": "front", "held": False}  # side facing up; board in the frame or pocket

    def run(job: str, label: str) -> None:
        if job in tiled:
            label += tr(" - {} boards", " - {} Platinen").format(layout.count)
        steps.append((job, label))

    def do(text: str) -> None:
        steps.append((None, text))

    def drill_holes(after_mask: bool) -> None:
        for i, job in enumerate(holes):
            label = hole_labels[job]
            if after_mask and i == 0:
                label += tr(" - after the solder mask", " - nach dem Lötstopp")
            run(job, label)

    def turn() -> None:
        if in_pocket:
            do(tr("Turn the board over {} and push it into the lower-left corner again - keep the origin.",
                  "Platine {} wenden und wieder in die linke untere Ecke schieben - Nullpunkt bleibt.").format(flip))
        else:
            do(tr("Turn the board over {} - keep the origin.", "Platine {} wenden - Nullpunkt bleibt.").format(flip))
        state["up"] = "back" if state["up"] == "front" else "front"

    def put_in(side: str, prefix: str = "") -> None:
        """Put the cut-out board into the frame or pocket, ``side`` up."""
        if in_pocket and side == "back":
            text = tr("turn the board over {} and put it into the pocket, bottom side up, pushed into the "
                      "lower-left corner.",
                      "Platine {} wenden und in die Tasche legen, Unterseite oben, in die linke untere Ecke "
                      "schieben.").format(flip)
        elif in_pocket:
            text = tr("put the board into the pocket, top side up, pushed into the lower-left corner.",
                      "Platine in die Tasche legen, Oberseite oben, in die linke untere Ecke schieben.")
        elif side == "back":
            text = tr("turn the board over {} and put it into the frame, bottom side up.",
                      "Platine {} wenden und in den Rahmen legen, Unterseite oben.").format(flip)
        else:
            text = tr("put the board into the frame, top side up.", "Platine in den Rahmen legen, Oberseite oben.")
        do(prefix + text if prefix else text[0].upper() + text[1:])
        state.update(up=side, held=True)

    if tiled:
        take_off = tr("Take off the boards and the rest of the blank.", "Platinen und Rohlingsrest abnehmen.")
    else:
        take_off = tr("Take off the board and the rest of the blank.", "Platine und Rohlingsrest abnehmen.")

    if "outline" in jobs:
        if tiled:
            do(tr("Blank larger than the panel of {} boards ({} x {}, {:.2f} x {:.2f} mm) on the machine, top side "
                  "up; X0/Y0 = lower-left corner of the lower-left board, Z0 on the copper.",
                  "Rohling, größer als der Nutzen aus {} Platinen ({} x {}, {:.2f} x {:.2f} mm), auf der Maschine, "
                  "Oberseite oben; X0/Y0 = linke untere Ecke der linken unteren Platine, Z0 auf dem Kupfer.")
               .format(layout.count, layout.columns, layout.rows, layout.width, layout.height))
        else:
            do(tr("Blank larger than the board ({}) on the machine, top side up; X0/Y0 = lower-left corner of the "
                  "board, Z0 on the copper.",
                  "Rohling, größer als die Platine ({}), auf der Maschine, Oberseite oben; X0/Y0 = linke untere "
                  "Ecke der Platine, Z0 auf dem Kupfer.").format(size))
        if "front" in jobs:
            run("front", tr("top side", "Oberseite"))
        if not holes_last:
            drill_holes(after_mask=False)
        run("outline", tr("cut the outline, top side up", "Kontur ausfräsen, Oberseite oben"))
        if in_pocket:
            p = pocket_settings or PocketSettings()
            pocket_size = ("{:.2f} x {:.2f} mm".format(box.width + p.clearance, box.height + p.clearance)
                           if box else "?")
            do(take_off + " " + tr(
                "Set Z0 on the surface of the spoilboard. X0/Y0 may be set anew, at the lower-left corner of the "
                "pocket (e.g. beside the groove of the outline).",
                "Z0 auf die Oberfläche der Opferplatte setzen. X0/Y0 darf neu gesetzt werden, auf die linke untere "
                "Ecke der Tasche (z. B. neben der Nut der Kontur)."))
            run("pocket", tr("mill the pocket into the spoilboard, {}, {} mm deep",
                             "Tasche in die Opferplatte fräsen, {}, {} mm tief").format(pocket_size, fmt(abs(p.zcut))))
        elif "back" in jobs or masks or (holes and holes_last):
            do(take_off + " " + tr("From now on X0/Y0 = lower-left corner of the frame.",
                                   "Ab jetzt X0/Y0 = linke untere Rahmenecke."))
        if tiled and ("back" in jobs or masks or (holes and holes_last)):
            do(tr("From here on every file is for one board: run it for each of the {} boards in turn.",
                  "Ab hier gilt jede Datei für eine Platine: nacheinander für jede der {} Platinen ausführen.")
               .format(layout.count))
        if "back" in jobs:
            put_in("back")
            steps[-1] = (None, steps[-1][1] + " " + tr("Set Z0 on the copper.", "Z0 auf das Kupfer setzen."))
    else:
        if in_pocket:
            p = pocket_settings or PocketSettings()
            pocket_size = ("{:.2f} x {:.2f} mm".format(box.width + p.clearance, box.height + p.clearance)
                           if box else "?")
            run("pocket", tr("mill the pocket into the spoilboard, {}, {} mm deep - Z0 on the surface of the "
                             "spoilboard, X0/Y0 = lower-left corner of the pocket",
                             "Tasche in die Opferplatte fräsen, {}, {} mm tief - Z0 auf der Oberfläche der "
                             "Opferplatte, X0/Y0 = linke untere Ecke der Tasche").format(pocket_size, fmt(abs(p.zcut))))
            do(tr("Put the blank ({}) into the pocket, top side up, pushed into the lower-left corner (X0/Y0). "
                  "Set Z0 on the copper.",
                  "Rohling ({}) in die Tasche legen, Oberseite oben, in die linke untere Ecke (X0/Y0) schieben. "
                  "Z0 auf das Kupfer setzen.").format(size))
        else:
            do(tr("Blank {} in the frame, origin X0/Y0 = lower-left corner of the frame.",
                  "Rohling {} in den Rahmen, Nullpunkt X0/Y0 = linke untere Rahmenecke.").format(size))
        state["held"] = True
        if "front" in jobs:
            run("front", tr("top side", "Oberseite"))
        if not holes_last:
            drill_holes(after_mask=False)
        if "back" in jobs:
            turn()

    if "back" in jobs:
        run("back", tr("bottom side", "Unterseite"))

    if masks:
        # start with the side that came off the machine facing up
        order = sorted(masks, key=lambda job: job != "mask_" + state["up"])
        labels = {"mask_front": tr("solder mask top", "Lötstopp Oberseite"),
                  "mask_back": tr("solder mask bottom", "Lötstopp Unterseite")}
        first = order[0].split("_", 1)[1]
        apply = tr("Apply and cure the solder mask, ", "Lötstopplack auftragen und aushärten, ")
        if state["held"]:
            if in_pocket:
                text = tr("put the board back into the pocket ({}) and push it into the lower-left corner.",
                          "Platine wieder in die Tasche legen ({}) und in die linke untere Ecke schieben.")
            else:
                text = tr("put the board back into the frame ({}).", "Platine wieder in den Rahmen ({}).")
            do(apply + text.format(side_up[first]))
            state["up"] = first
        else:
            put_in(first, prefix=apply)
        for i, job in enumerate(order):
            if i:
                turn()
            run(job, labels[job])

    if holes and holes_last:
        if state["up"] != "front":
            turn()
        drill_holes(after_mask=True)

    return steps


def frame_steps(files: List[str], inputs: Inputs, flip_axis: str,
                pocket_settings: Optional[PocketSettings] = None,
                layout: Optional[tiling.Layout] = None) -> List[str]:
    """Operator instructions for double-sided machining: the G-code files
    (numbered in this order) and, marked with "-", what to do in between."""
    by_job = {_job_name(path): os.path.basename(path) for path in files}
    lines = [tr("Double-sided - order of work:", "Doppelseitig - Ablauf:")]
    for job, text in frame_plan(set(by_job), inputs, flip_axis, pocket_settings, layout):
        lines.append("  {}  ({})".format(by_job[job], text) if job else "  - " + text)
    return lines


def single_setup_order(jobs: Set[str]) -> List[str]:
    """Order of the files without double-sided machining: copper, solder
    mask (the side milled last first), holes - after the mask, so no lacquer
    runs into them - and the outline last, so the board stays held."""
    copper = [job for job in ("front", "back") if job in jobs]
    up = copper[-1] if copper else "front"
    masks = sorted((job for job in ("mask_front", "mask_back") if job in jobs), key=lambda job: job != "mask_" + up)
    holes = [job for job in HOLE_JOBS if job in jobs]
    return copper + masks + holes + [job for job in ("outline",) if job in jobs]


def work_order(files: List[str], settings: Settings, inputs: Inputs) -> List[str]:
    """The jobs of ``files`` in machining order."""
    jobs = {_job_name(path) for path in files}
    if settings.general.double_sided:
        plan = frame_plan(jobs, inputs, settings.general.flip_axis, settings.pocket)
        order = [job for job, _ in plan if job]
    else:
        order = single_setup_order(jobs)
    return order + sorted(jobs - set(order))


def numbered_name(path: str, number: int) -> str:
    return os.path.join(os.path.dirname(path), "{:02d}_{}".format(number, os.path.basename(path)))


def number_outputs(files: List[str], order: List[str]) -> List[str]:
    """Prefix every file with its place in ``order`` (01_, 02_ ...), so a
    file list sorted by name is the order of work."""
    rank = {job: n for n, job in enumerate(order, 1)}
    numbered = []
    for path in files:
        target = numbered_name(path, rank.get(_job_name(path), len(order) + 1))
        os.replace(path, target)
        numbered.append(target)
    return sorted(numbered)


POCKET_PREVIEW_RUN = "pocket"
TILES_PREVIEW_RUN = "tiles"


def tile_zsafe(settings: Settings) -> float:
    """Height for the move from one copy to the next: the safe height, or the
    one the extra options give pcb2gcode if that is higher."""
    zsafe = settings.general.zsafe
    text = extra_option(settings, "zsafe")
    if text:
        try:
            zsafe = max(zsafe, float(text.strip().lower().rstrip("m").strip()))
        except ValueError:
            pass
    return zsafe


def tile_hints(req: JobRequest, inputs: Inputs, log: Log) -> None:
    s = req.settings
    if s.general.double_sided and not inputs.outline:
        log(tr("Note: double-sided machining tiles only on a blank the boards are cut out of. Without "
               "'Cut board outline' the blank already has the board's size - no tiling.",
               "Hinweis: Doppelseitig wird nur in einem Rohling gekachelt, aus dem die Platinen ausgefräst "
               "werden. Ohne „Kontur ausfräsen“ hat der Rohling schon Platinengröße - keine Kacheln."))
        return
    cutter = s.outline.cutter_diameter
    if inputs.outline and s.tiles.gap < 2 * cutter:
        log(tr("Note: with a gap of {} mm the grooves of neighbouring boards run into each other and may cut "
               "through the holding tabs. {} mm (twice the outline cutter) keep a web between them.",
               "Hinweis: Bei {} mm Abstand laufen die Nuten benachbarter Platinen ineinander und können die "
               "Haltestege durchtrennen. {} mm (doppelter Konturfräser) lassen einen Steg dazwischen.")
            .format(fmt_mm(s.tiles.gap), fmt_mm(2 * cutter)))


def write_tiles_preview(req: JobRequest, layout: tiling.Layout, outline_tiled: bool) -> None:
    image_dir = os.path.join(preview.preview_root(req.output_dir), TILES_PREVIEW_RUN)
    os.makedirs(image_dir, exist_ok=True)
    cutter = req.settings.outline.cutter_diameter if outline_tiled else None
    with open(os.path.join(image_dir, "processed_tiles.svg"), "w", encoding="utf-8") as fh:
        fh.write(tiling.render_svg(layout, cutter))


def tile_outputs(req: JobRequest, files: List[str], layout: tiling.Layout, log: Log) -> Set[str]:
    """Repeat the milling of every file that gets all copies; returns their jobs."""
    s = req.settings
    wanted = tiled_jobs({_job_name(path) for path in files}, s)
    if not wanted:
        return wanted
    zsafe = tile_zsafe(s)
    for path in files:
        if _job_name(path) not in wanted:
            continue
        try:
            tiling.tile_file(path, layout, zsafe)
        except (tiling.TileError, OSError) as exc:
            raise JobError(tr("Cannot tile {}: {}", "Kann {} nicht kacheln: {}").format(
                os.path.basename(path), exc)) from exc
    write_tiles_preview(req, layout, "outline" in wanted)
    log(tr("Tiling: {} boards ({} x {}), {} mm apart - panel {:.2f} x {:.2f} mm.",
           "Kacheln: {} Platinen ({} x {}), {} mm Abstand - Nutzen {:.2f} x {:.2f} mm.").format(
        layout.count, layout.columns, layout.rows, fmt_mm(layout.gap), layout.width, layout.height))
    if s.general.double_sided:
        log(tr("Double-sided: the files milled on the blank have all copies; after the boards are cut out every "
               "file is for one board.",
               "Doppelseitig: Die Dateien im Rohling enthalten alle Kopien; nach dem Ausfräsen gilt jede Datei "
               "für eine Platine."))
    return wanted


def pocket_hints(req: JobRequest, inputs: Inputs, log: Log) -> None:
    """Warn when the pocket will not hold the board well: the outline goes
    into the spoilboard, right where the pocket's walls will be if X0/Y0 is
    kept for the pocket, and a pocket deeper than the board leaves nothing to
    take hold of."""
    s = req.settings
    depth = -s.pocket.zcut
    thickness = board_thickness(read_board(req.board_file))
    known = thickness is not None
    thickness = thickness or 1.6
    into_spoilboard = -s.outline.zcut - thickness
    if inputs.outline and into_spoilboard > 0 and depth - into_spoilboard < 0.5:
        log(tr("Note: the outline goes {} mm into the spoilboard. Milled at the same place (X0/Y0 kept), the "
               "{} mm deep pocket keeps only {} mm of wall there. Set X0/Y0 anew for the pocket, beside the "
               "groove, make the pocket deeper (tab Double-sided) or cut the outline only just through the {} mm "
               "board (tab Outline, e.g. cut depth {} mm).",
               "Hinweis: Die Kontur geht {} mm tief in die Opferplatte. An derselben Stelle gefräst (X0/Y0 "
               "beibehalten), bleiben von der {} mm tiefen Tasche dort nur {} mm Wand. X0/Y0 für die Tasche neu "
               "setzen, neben der Nut, die Tasche tiefer machen (Reiter Doppelseitig) oder die Kontur nur knapp "
               "durch die {} mm dicke Platine fräsen (Reiter Kontur, z. B. Schnitttiefe {} mm).")
            .format(fmt_mm(into_spoilboard), fmt_mm(depth), fmt_mm(max(depth - into_spoilboard, 0.0)),
                    fmt_mm(thickness), fmt_mm(-(thickness + 0.2))))
    if known and depth >= thickness:
        log(tr("Note: the pocket ({} mm) is as deep as the board ({} mm) or deeper - the board will be hard to "
               "take out for turning over.",
               "Hinweis: Die Tasche ({} mm) ist so tief wie die Platine ({} mm) oder tiefer - die Platine lässt "
               "sich zum Wenden schlecht herausnehmen.").format(fmt_mm(depth), fmt_mm(thickness)))


def write_pocket(req: JobRequest, box: gerber.Box, basename: str, log: Log) -> str:
    """Write ``<basename>_pocket.ngc`` and its preview image; return the G-code path."""
    s = req.settings
    path = os.path.join(req.output_dir, basename + "_pocket.ngc")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(pocket.render_gcode(s, box.width, box.height))
    image_dir = os.path.join(preview.preview_root(req.output_dir), POCKET_PREVIEW_RUN)
    os.makedirs(image_dir, exist_ok=True)
    with open(os.path.join(image_dir, "processed_pocket.svg"), "w", encoding="utf-8") as fh:
        fh.write(pocket.render_svg(s, box.width, box.height))
    rect = pocket.pocket_rect(box.width, box.height, s.pocket.clearance)
    log(tr("Pocket in the spoilboard: {:.2f} x {:.2f} mm, {} mm deep - Z0 of this file is the surface of the "
           "spoilboard.",
           "Tasche in der Opferplatte: {:.2f} x {:.2f} mm, {} mm tief - Z0 dieser Datei ist die Oberfläche der "
           "Opferplatte.").format(rect.width, rect.height, fmt(abs(s.pocket.zcut))))
    return path


_PAUSE = re.compile(r"^(\s*)M0+(?![0-9.])", re.IGNORECASE)


def remove_first_pause(path: str) -> bool:
    """Replace the first M0 (program pause) of a G-code file by a comment.

    pcb2gcode writes a tool-change block with M0 before every tool; the first
    one only pauses right after the operator started the file. Returns True
    if a pause was removed.
    """
    try:
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
            lines = fh.readlines()
    except OSError:
        return False
    for i, line in enumerate(lines):
        stripped = line.split("(", 1)[0].split(";", 1)[0]
        if _PAUSE.match(stripped):
            ending = "\r\n" if line.endswith("\r\n") else "\n"
            lines[i] = "(M0 removed by kicad-pcb2gcode: first tool is loaded before starting the file)" + ending
            with open(path, "w", encoding="utf-8", newline="") as fh:
                fh.writelines(lines)
            return True
    return False


START_TAG = "kicad-pcb2gcode start"


def add_start_move(path: str, machine_z: float) -> bool:
    """Insert, right after the units and G90 at the top of a G-code file, a
    move up to ``machine_z`` in machine coordinates (G53) and then over X0/Y0.
    Returns True if the file was changed."""
    try:
        with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
            lines = fh.readlines()
    except OSError:
        return False
    if any(START_TAG in line for line in lines):
        return False
    ending = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    at = None
    for i, line in enumerate(lines):
        code = line.split("(", 1)[0].split(";", 1)[0].strip().upper()
        if re.match(r"^G90(?![0-9.])", code):
            at = i + 1
            break
        if re.match(r"^(G0*[0-3](?![0-9.])|[XYZ]|M0*[0-9])", code):
            at = i  # no G90 before the first move: insert in front of it
            break
    if at is None:
        return False
    block = [
        "G53 G0 Z{} ({}: up in machine coordinates)".format(fmt(machine_z), START_TAG) + ending,
        "G0 X0 Y0 (to the origin)" + ending,
    ]
    lines[at:at] = block
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.writelines(lines)
    return True


def rename_outputs(files: List[str], extension: str) -> List[str]:
    """Give pcb2gcode's .ngc files the chosen extension."""
    if extension == "ngc":
        return files
    renamed = []
    for path in files:
        target = os.path.splitext(path)[0] + "." + extension
        os.replace(path, target)
        renamed.append(target)
    return sorted(renamed)


def clean_outputs(output_dir: str, basename: str = "") -> None:
    """Remove G-code from earlier runs so stale files cannot be mistaken for new ones:
    every .ngc (what pcb2gcode writes) and this board's files in any other
    selectable extension, numbered or not."""
    from .settings import FILE_EXTENSIONS

    stale = glob.glob(os.path.join(output_dir, "*.ngc"))
    if basename:
        for ext in FILE_EXTENSIONS:
            for prefix in ("", "[0-9][0-9]_"):
                stale += glob.glob(os.path.join(output_dir, prefix + glob.escape(basename) + "_*." + ext))
    stale += [os.path.join(output_dir, name) for name in ("STEPS.txt", "ABLAUF.txt")]
    for path in stale:
        if not os.path.isfile(path):
            continue
        try:
            os.remove(path)
        except OSError:
            pass


MASK_PROJECT = "millproject_mask"
NPTH_PROJECT = "millproject_npth"


def pcb2gcode_command(req: JobRequest, *args: str) -> List[str]:
    if req.pcb2gcode_host:
        return ["flatpak-spawn", "--host", "--directory=" + req.output_dir, req.pcb2gcode, *args]
    return [req.pcb2gcode, *args]


def pcb2gcode_missing_message(searched: List[str]) -> str:
    from .export import in_flatpak

    lines = [tr("pcb2gcode not found.", "pcb2gcode nicht gefunden.")]
    if in_flatpak():
        lines.append(tr(
            "KiCad runs as a Flatpak and cannot see programs installed on the system. Allow it to start them "
            "once in a terminal, then restart KiCad:",
            "KiCad läuft als Flatpak und sieht im System installierte Programme nicht. Einmal im Terminal "
            "erlauben und KiCad neu starten:"))
        lines.append("  flatpak override --user --talk-name=org.freedesktop.Flatpak org.kicad.KiCad")
    else:
        lines.append(tr(
            "Enter its full path under General > Program (in a terminal: command -v pcb2gcode).",
            "Den vollständigen Pfad unter Allgemein > Programm eintragen (im Terminal: command -v pcb2gcode)."))
    if searched:
        lines.append(tr("Searched:", "Gesucht in:"))
        lines += ["  " + path for path in searched]
    lines.append("PATH=" + os.environ.get("PATH", ""))
    return "\n".join(lines)


def _duration(seconds: float) -> str:
    if seconds < 60:
        return "{:.1f} s".format(seconds)
    return "{}:{:02d} min".format(int(seconds // 60), int(seconds % 60))


def _run_pcb2gcode(req: JobRequest, cmd: List[str], log: Log) -> None:
    start = time.monotonic()
    code = _run(cmd, log, cwd=req.output_dir)
    log(tr("  (pcb2gcode took {})", "  (pcb2gcode brauchte {})").format(_duration(time.monotonic() - start)))
    if code != 0:
        raise JobError(tr("pcb2gcode failed (exit code {}). See the log above.",
                          "pcb2gcode ist fehlgeschlagen (Exit-Code {}). Details im Protokoll oben.").format(code))


def basename_for(req: JobRequest) -> str:
    name = req.settings.general.basename or req.board_name
    # pcb2gcode uses it in file names: keep it filesystem-safe
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in name).strip("._")
    return safe or "board"


def run_job(req: JobRequest, log: Log = print) -> JobResult:
    if not req.kicad_cli:
        raise JobError(tr("kicad-cli not found.", "kicad-cli nicht gefunden."))
    if not req.pcb2gcode:
        raise JobError(pcb2gcode_missing_message(req.pcb2gcode_searched))
    if not os.path.isfile(req.board_file):
        raise JobError(tr("Board file not found: {}", "Board-Datei nicht gefunden: {}").format(req.board_file))

    os.makedirs(req.output_dir, exist_ok=True)
    inputs, sides, extra = prepare_inputs(req, log)
    basename = basename_for(req)

    # (config file, settings, inputs, basename, label) for every pcb2gcode run
    runs = []
    if not inputs.empty or not any(extra.values()):
        runs.append(("millproject", req.settings, inputs, basename, ""))
    if extra["npth"] is not None:
        runs.append((NPTH_PROJECT, req.settings, extra["npth"], basename + "_npth", tr("NPTH: ", "NPTH: ")))
    if extra["mask"] is not None:
        runs.append((MASK_PROJECT, mask_settings(req.settings), extra["mask"], basename + "_mask",
                     tr("Solder mask: ", "Lötstopp: ")))

    # The pocket in the spoilboard takes the frame's place.
    s = req.settings
    box = inputs.board_box
    with_pocket = s.general.double_sided and s.pocket.enabled and box is not None

    lines = []
    for _, settings, run_inputs, _, label in runs:
        lines += [label + problem_text(p) for p in validate(settings, run_inputs)]
    if with_pocket:
        lines += [tr("Pocket: ", "Tasche: ") + problem_text(p) for p in pocket.validate(s, box.width, box.height)]
    t = s.tiles
    lines += [problem_text(p) for p in tiling.validate(t.columns, t.rows, t.gap, box is not None,
                                                       bool(inputs.outline), s.outline.cutter_diameter)]
    if lines:
        raise JobError("\n".join(lines))
    if with_pocket:
        pocket_hints(req, inputs, log)
    layout = None
    if t.enabled and box is not None:
        layout = tiling.Layout(t.columns, t.rows, box.width, box.height, t.gap)
    if layout is not None:
        tile_hints(req, inputs, log)

    if inputs.mills:
        log(tr("Mill diameters: {} mm", "Fräserdurchmesser: {} mm").format(
            ", ".join("{:g}".format(d) for d in mill_diameters(req.settings))))

    used = {config for config, *_ in runs}
    for config in ("millproject", NPTH_PROJECT, MASK_PROJECT):
        path = os.path.join(req.output_dir, config)
        if config not in used and os.path.isfile(path):
            os.remove(path)
    for config, settings, run_inputs, run_basename, _ in runs:
        with open(os.path.join(req.output_dir, config), "w", encoding="utf-8", newline="\n") as fh:
            fh.write(render(settings, run_inputs, run_basename))
    millproject_path = os.path.join(req.output_dir, "millproject")

    clean_outputs(req.output_dir, basename)
    preview.clear(req.output_dir)
    run_keys = {"millproject": "main", NPTH_PROJECT: "npth", MASK_PROJECT: "mask"}
    for config, _, _, _, label in runs:
        if config == "millproject":
            log(tr("Running pcb2gcode ...", "Starte pcb2gcode ..."))
            _run_pcb2gcode(req, pcb2gcode_command(req), log)
        else:
            log(tr("Running pcb2gcode ({}) ...", "Starte pcb2gcode ({}) ...").format(label.rstrip(": ")))
            _run_pcb2gcode(req, pcb2gcode_command(req, "--config", config), log)
        # pcb2gcode's SVG names carry no board name: keep each run's images apart
        preview.collect_run(req.output_dir, run_keys[config])
    if with_pocket:
        write_pocket(req, box, basename, log)

    files = sorted(glob.glob(os.path.join(req.output_dir, "*.ngc")))
    files = rename_outputs(files, req.settings.general.file_extension)
    tiled = tile_outputs(req, files, layout, log) if layout is not None else set()
    files = number_outputs(files, work_order(files, req.settings, inputs))
    if req.settings.machine.skip_first_pause:
        removed = sum(remove_first_pause(path) for path in files)
        if removed:
            log(tr("Removed the pause at the start of {} file(s).",
                   "Pause am Dateianfang in {} Datei(en) entfernt.").format(removed))
    m = req.settings.machine
    if m.start_at_origin:
        added = sum(add_start_move(path, m.start_machine_z) for path in files)
        if added:
            log(tr("Each file first moves up to machine Z {} (G53) and over X0/Y0 ({} file(s)).",
                   "Jede Datei fährt zuerst auf Maschinen-Z {} (G53) und über X0/Y0 ({} Datei(en)).")
                .format(fmt(m.start_machine_z), added))
    if not files:
        raise JobError(tr("pcb2gcode finished but wrote no G-code.", "pcb2gcode lief durch, hat aber keinen G-Code geschrieben."))
    log(tr("Done. G-code files:", "Fertig. G-Code-Dateien:"))
    for path in files:
        copies = tr("  ({} boards)", "  ({} Platinen)").format(layout.count) if _job_name(path) in tiled else ""
        log("  " + os.path.basename(path) + copies)
    if req.settings.general.double_sided:
        steps = frame_steps(files, inputs, req.settings.general.flip_axis, req.settings.pocket,
                            layout if tiled else None)
        log("")
        for line in steps:
            log(line)
        try:
            with open(os.path.join(req.output_dir, tr("STEPS.txt", "ABLAUF.txt")), "w", encoding="utf-8") as fh:
                fh.write("\n".join(steps) + "\n")
        except OSError:
            pass
    return JobResult(output_dir=req.output_dir, sides=sides, inputs=inputs, files=files,
                     millproject_path=millproject_path, mask_inputs=extra["mask"], npth_inputs=extra["npth"],
                     tiled=[path for path in files if _job_name(path) in tiled])
