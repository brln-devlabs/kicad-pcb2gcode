"""Command line: ``python -m kicad_pcb2gcode BOARD.kicad_pcb [options]``.

Runs the same pipeline as the KiCad plugin on a saved board, without a running
KiCad. Settings come from the board's ``.pcb2gcode.json`` (written by the
plugin) and the user defaults; the options below override them for this run.
"""

from __future__ import annotations

import argparse
import sys
from typing import List, Optional

from . import __version__
from .i18n import set_lang
from .settings import SIDES


def tile_counts(text: str) -> "tuple[int, int]":
    """"3x2" -> (3, 2): columns, rows."""
    parts = text.lower().replace("*", "x").split("x")
    try:
        columns, rows = (int(part) for part in parts) if len(parts) == 2 else (int(parts[0]), 1)
    except ValueError:
        raise argparse.ArgumentTypeError("expected COLUMNSxROWS, e.g. 3x2") from None
    if columns < 1 or rows < 1:
        raise argparse.ArgumentTypeError("columns and rows must be at least 1")
    return columns, rows


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="python -m kicad_pcb2gcode",
        description="Generate CNC milling G-code from a KiCad board with pcb2gcode.",
    )
    p.add_argument("board", help="path to the .kicad_pcb file")
    p.add_argument("--gui", action="store_true", help="open the settings window instead of running directly")
    p.add_argument("--sides", choices=SIDES, help="copper sides to mill (default: from settings, usually auto)")
    p.add_argument("--no-drill", action="store_true", help="skip drilling")
    p.add_argument("--no-outline", action="store_true", help="skip the board outline")
    p.add_argument("--no-mask", action="store_true", help="skip milling the solder mask openings")
    p.add_argument("--skip-first-pause", action="store_true",
                   help="remove the M0 pause at the start of each G-code file")
    p.add_argument("--ext", choices=("ngc", "nc", "gcode", "tap", "cnc", "txt"), help="G-code file extension")
    p.add_argument("--holes", choices=("merged", "separate", "pth", "npth"),
                   help="PTH and NPTH in one drill file, in two, or only one kind")
    p.add_argument("--double-sided", "--frame", dest="double_sided", action="store_true",
                   help="double-sided machining: corner at X0/Y0; top side, holes and outline from the top, "
                        "then the board is turned over into a frame or pocket for the bottom side")
    p.add_argument("--pocket", action="store_true",
                   help="double-sided machining with a pocket milled into the spoilboard instead of a frame "
                        "(implies --double-sided)")
    p.add_argument("--flip", choices=("leftright", "topbottom"), help="axis the board is turned over about")
    p.add_argument("--tiles", metavar="COLSxROWS", type=tile_counts,
                   help="several copies of the board on one blank, e.g. 3x2 (3 columns, 2 rows); double-sided "
                        "machining tiles only what is milled on the blank")
    p.add_argument("--tile-gap", metavar="MM", type=float, help="gap between the copies, edge to edge")
    p.add_argument("--outer-layers-only", action="store_true",
                   help="mill F.Cu/B.Cu even if inner copper layers carry copper")
    p.add_argument("--output", metavar="DIR", help="output folder (absolute, or relative to the board)")
    p.add_argument("--kicad-cli", metavar="PATH", help="kicad-cli executable")
    p.add_argument("--pcb2gcode", metavar="PATH", help="pcb2gcode executable")
    p.add_argument("--lang", choices=("en", "de"), help="message language")
    p.add_argument("--version", action="version", version="kicad-pcb2gcode " + __version__)
    return p.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    if args.lang:
        set_lang(args.lang)
    general = {}
    if args.sides:
        general["sides"] = args.sides
    if args.no_drill:
        general["export_drill"] = False
    if args.no_outline:
        general["export_outline"] = False
    if args.double_sided or args.pocket:
        general["double_sided"] = True
    if args.flip:
        general["flip_axis"] = args.flip
    if args.outer_layers_only:
        general["outer_layers_only"] = True
    if args.ext:
        general["file_extension"] = args.ext
    if args.output:
        general["output_subdir"] = args.output

    overrides = {}
    if general:
        overrides["general"] = general
    if args.no_mask:
        overrides["mask"] = {"enabled": False}
    if args.skip_first_pause:
        overrides["machine"] = {"skip_first_pause": True}
    if args.holes:
        overrides["drill"] = {"holes": args.holes}
    if args.pocket:
        overrides["pocket"] = {"enabled": True}
    tiles = {}
    if args.tiles:
        tiles["columns"], tiles["rows"] = args.tiles
    if args.tile_gap is not None:
        tiles["gap"] = args.tile_gap
    if tiles:
        overrides["tiles"] = tiles

    from .app import main_standalone

    return main_standalone(
        args.board,
        use_gui=args.gui,
        overrides=overrides or None,
        kicad_cli=args.kicad_cli,
        pcb2gcode=args.pcb2gcode,
    )


if __name__ == "__main__":
    sys.exit(main())
