"""Build the ``millproject`` configuration file that pcb2gcode reads.

pcb2gcode picks up a file named ``millproject`` from its working directory, so
the plugin writes one into the output folder and runs pcb2gcode there. The file
stays next to the G-code: you can inspect it and re-run ``pcb2gcode`` by hand
from that folder.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Tuple

from . import __version__
from .gerber import Box
from .settings import Settings
from .tools import fmt, parse_diameter_list, parse_overlap


@dataclass
class Inputs:
    """File names (relative to the output folder) handed to pcb2gcode."""

    front: Optional[str] = None
    back: Optional[str] = None
    drill: Optional[str] = None
    outline: Optional[str] = None
    # Rectangle of the board outline (Edge.Cuts line centres) in Gerber
    # coordinates. When known, the origin and the flip axis are placed on it
    # exactly instead of relying on pcb2gcode's zero-start, which adds a
    # margin of one cutter diameter and mirrors the bottom into negative X.
    board_box: Optional[Box] = None
    # Mill inside the shapes instead of around them (solder mask openings).
    invert: bool = False
    # Side the outline is cut from when the job decides it (double-sided
    # machining: from the top, before turning over); None follows the settings.
    cut_side: Optional[str] = None

    @property
    def mills(self) -> bool:
        return bool(self.front or self.back)

    @property
    def empty(self) -> bool:
        return not (self.front or self.back or self.drill or self.outline)


def mask_settings(settings: Settings) -> Settings:
    """Settings for the solder-mask run: the isolation section is replaced by
    the mask tool, depth and feeds; everything else stays the same, so origin,
    flip axis and G-code dialect match the copper run exactly."""
    s = settings.copy()
    m = settings.mask
    iso = s.isolation
    iso.mill_diameters = m.mill_diameters
    iso.offset = m.offset
    iso.zwork = m.zwork
    iso.mill_feed = m.mill_feed
    iso.mill_vertfeed = m.mill_vertfeed
    iso.mill_speed = m.mill_speed
    iso.isolation_width = m.isolation_width
    iso.milling_overlap = m.milling_overlap
    iso.voronoi = False
    iso.mill_feed_direction = "any"
    return s


def mill_diameters(settings: Settings) -> List[float]:
    """The isolation tool widths; raises ValueError if the field is not usable."""
    sizes = parse_diameter_list(settings.isolation.mill_diameters)
    if not sizes:
        raise ValueError("no mill diameter")
    return sizes


def validate(settings: Settings, inputs: Inputs) -> List[str]:
    """Return problem keys (translated for display by :mod:`i18n`)."""
    problems: List[str] = []
    g, iso, d, o = settings.general, settings.isolation, settings.drill, settings.outline
    if inputs.empty:
        problems.append("nothing_to_do")
    if g.zsafe <= 0:
        problems.append("zsafe_positive")
    if g.zchange <= 0:
        problems.append("zchange_positive")
    if settings.machine.tolerance < 0:
        problems.append("tolerance_range")
    if g.double_sided and inputs.board_box is None:
        problems.append("double_sided_needs_outline")
    if inputs.mills:
        if iso.zwork >= 0:
            problems.append("zwork_negative")
        try:
            mill_diameters(settings)
        except ValueError:
            problems.append("mill_diameters_invalid")
        if iso.mill_feed <= 0 or iso.mill_vertfeed <= 0:
            problems.append("feed_positive")
        try:
            parse_overlap(iso.milling_overlap)
        except ValueError:
            problems.append("overlap_invalid")
        if iso.isolation_width < 0:
            problems.append("isolation_width_range")
        if iso.offset < 0:
            problems.append("offset_range")
    if inputs.drill:
        if d.zdrill >= 0:
            problems.append("zdrill_negative")
        if d.drill_feed <= 0:
            problems.append("feed_positive")
        try:
            parse_diameter_list(d.drills_available)
        except ValueError:
            problems.append("drills_available_invalid")
        if d.milldrill and (d.milldrill_diameter <= 0 or d.zmilldrill >= 0):
            problems.append("milldrill_invalid")
    if inputs.outline:
        if o.zcut >= 0:
            problems.append("zcut_negative")
        if o.cutter_diameter <= 0:
            problems.append("cutter_positive")
        if o.cut_infeed <= 0:
            problems.append("infeed_positive")
        if o.cut_feed <= 0 or o.cut_vertfeed <= 0:
            problems.append("feed_positive")
        if o.bridgesnum < 0:
            problems.append("bridgesnum_range")
        if o.bridgesnum > 0 and not (o.zcut < o.zbridges < 0 and o.bridges > 0):
            problems.append("bridges_invalid")
    seen = set()
    unique = []
    for p in problems:
        if p not in seen:
            seen.add(p)
            unique.append(p)
    return unique


def placement_options(settings: Settings, box: Optional[Box]) -> List[Tuple[str, object]]:
    """Origin and mirror options.

    With the outline rectangle known and "board corner at X0/Y0" on, the
    G-code of every side covers exactly [0, width] x [0, height]:

    * x-offset/y-offset are added to every top-side coordinate; set to
      ``-min`` they move the outline's lower-left corner to the origin;
    * the bottom side comes out as ``2 * mirror_axis - x - x_offset``; with
      the axis at half the width that is ``max_x - x`` - the board turned over
      about its own centre line, its corner staying at the origin.
    (See ngc_exporter.cpp and drill.cpp in pcb2gcode; tests/test_placement.py
    re-implements those formulas to check the alignment.)
    """
    g = settings.general
    # double-sided machining and tiling need the corner at X0/Y0
    if not (g.zero_start or g.double_sided or settings.tiles.enabled):
        return []
    if box is None:
        return [("zero-start", True)]
    opts: List[Tuple[str, object]] = [("x-offset", -box.min_x), ("y-offset", -box.min_y)]
    if g.flip_axis == "topbottom":
        opts += [("mirror-yaxis", True), ("mirror-axis", box.height / 2)]
    else:
        opts.append(("mirror-axis", box.width / 2))
    return opts


def build_options(settings: Settings, inputs: Inputs, basename: str) -> List[Tuple[str, str]]:
    """Ordered (option, value) pairs for pcb2gcode."""
    g, m, iso, d, o = (
        settings.general,
        settings.machine,
        settings.isolation,
        settings.drill,
        settings.outline,
    )
    opts: List[Tuple[str, str]] = []

    def add(key: str, value) -> None:
        opts.append((key, value if isinstance(value, str) else fmt(value)))

    # -- common ------------------------------------------------------------
    add("metric", True)
    add("metricoutput", True)
    add("output-dir", ".")
    add("basename", basename)
    add("zsafe", g.zsafe)
    add("zchange", g.zchange)
    # Switches pcb2gcode defaults to false are only written when set, so a
    # switched-off option never trips an older pcb2gcode that lacks it.
    for key, value in placement_options(settings, inputs.board_box):
        add(key, value)
    for key, enabled in (("nog64", m.nog64), ("nog81", m.nog81), ("nog91-1", m.nog91_1), ("nom6", m.nom6)):
        if enabled:
            add(key, True)
    if m.tolerance > 0:
        add("tolerance", m.tolerance)

    # -- isolation milling -------------------------------------------------
    if inputs.front:
        add("front", inputs.front)
    if inputs.back:
        add("back", inputs.back)
    if inputs.mills:
        sizes = mill_diameters(settings)
        add("zwork", iso.zwork)
        add("mill-diameters", ",".join(fmt(d) for d in sizes))
        if iso.offset > 0:
            add("offset", iso.offset)
        add("mill-feed", iso.mill_feed)
        add("mill-vertfeed", iso.mill_vertfeed)
        add("mill-speed", iso.mill_speed)
        if iso.isolation_width > 0:
            add("isolation-width", iso.isolation_width)
        if iso.isolation_width > 0 or len(sizes) > 1:
            add("milling-overlap", parse_overlap(iso.milling_overlap))
        if inputs.invert:
            add("invert-gerbers", True)
            # The openings are cleared in closed rings that never share a
            # path, so joining paths (on by default) saves no milling - but
            # it takes most of pcb2gcode's time for this run.
            add("eulerian-paths", False)
        if iso.voronoi:
            add("voronoi", True)
            if not iso.preserve_thermal_reliefs:
                add("preserve-thermal-reliefs", False)
        if iso.mill_feed_direction != "any":
            add("mill-feed-direction", iso.mill_feed_direction)

    # -- drilling ----------------------------------------------------------
    if inputs.drill:
        add("drill", inputs.drill)
        add("zdrill", d.zdrill)
        add("drill-feed", d.drill_feed)
        add("drill-speed", d.drill_speed)
        # Double-sided machining drills all holes from the top, before turning over.
        drill_side = "front" if g.double_sided else d.drill_side
        if drill_side != "auto":
            add("drill-side", drill_side)
        sizes = parse_diameter_list(d.drills_available)
        if sizes:
            add("drills-available", ",".join(fmt(s) for s in sizes))
        if d.onedrill:
            add("onedrill", True)
        if d.milldrill:
            add("milldrill-diameter", d.milldrill_diameter)
            add("min-milldrill-hole-diameter", d.min_milldrill_hole_diameter)
            add("zmilldrill", d.zmilldrill)

    # -- board outline -----------------------------------------------------
    if inputs.outline:
        add("outline", inputs.outline)
        add("fill-outline", True)
        add("cutter-diameter", o.cutter_diameter)
        add("zcut", o.zcut)
        add("cut-infeed", o.cut_infeed)
        add("cut-feed", o.cut_feed)
        add("cut-vertfeed", o.cut_vertfeed)
        add("cut-speed", o.cut_speed)
        cut_side = inputs.cut_side or (o.cut_side if o.cut_side != "auto" else None)
        if cut_side:
            add("cut-side", cut_side)
        add("bridgesnum", o.bridgesnum)
        if o.bridgesnum > 0:
            add("bridges", o.bridges)
            add("zbridges", o.zbridges)

    return opts


def extra_lines(settings: Settings) -> List[str]:
    """User-supplied raw option lines; comments and blanks dropped, a leading
    "--" accepted so options can be pasted from a command line."""
    lines = []
    for raw in settings.machine.extra_options.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("--"):
            line = line[2:]
        lines.append(line)
    return lines


def extra_option(settings: Settings, key: str) -> Optional[str]:
    """Value the extra options give ``key``, or None."""
    value = None
    for line in extra_lines(settings):
        name, text = _split_option(line)
        if name == key:
            value = text
    return value


def _split_option(line: str) -> Tuple[str, str]:
    if "=" in line:
        key, value = line.split("=", 1)
        return key.strip(), value.strip()
    # a bare flag such as "voronoi" means "voronoi=true" in a config file
    return line.strip(), "true"


def render(settings: Settings, inputs: Inputs, basename: str) -> str:
    """Text of the millproject file.

    Extra options override generated ones with the same name (pcb2gcode
    rejects an option given twice) and are appended otherwise.
    """
    options = build_options(settings, inputs, basename)
    index = {key: i for i, (key, _) in enumerate(options)}
    appended: List[Tuple[str, str]] = []
    appended_index = {}
    for line in extra_lines(settings):
        key, value = _split_option(line)
        if not key:
            continue
        if key in index:
            options[index[key]] = (key, value)
        elif key in appended_index:
            appended[appended_index[key]] = (key, value)
        else:
            appended_index[key] = len(appended)
            appended.append((key, value))

    out = [
        "# Generated by kicad-pcb2gcode {} - overwritten on every run.".format(__version__),
        "# Put permanent additions into the plugin's 'Extra options' field.",
        "",
    ]
    out.extend("{}={}".format(k, v) for k, v in options)
    if appended:
        out.append("")
        out.append("# Extra options")
        out.extend("{}={}".format(k, v) for k, v in appended)
    out.append("")
    return "\n".join(out)
