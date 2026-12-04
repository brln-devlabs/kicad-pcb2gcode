"""Pocket in the spoilboard for double-sided machining.

Instead of a frame fixed on the machine, a pocket of the board's size is
milled into the spoilboard. Its lower-left corner is X0/Y0 (it may be set
anew after the outline was cut from the blank); the board is pushed into that
corner every time it goes in, bottom side up after turning over.
The clearance is added on the right and at the top only, so the pushed board
sits exactly on the origin whichever way round it lies.

An end mill leaves round inner corners, which would hold a square board away
from the corner. Corner reliefs ("dog-bones") move the tool diagonally into
each corner until its edge touches the corner point.

The G-code is written here, not by pcb2gcode: pcb2gcode mills around or
inside copper shapes, in one depth, not a stepped pocket. Coordinates are
those of the G-code files - the board outline covers [0, width] x [0, height]
(double-sided machining puts its corner on X0/Y0) - and Z0 is the surface of the
spoilboard.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import List, Optional, Tuple

from . import __version__
from .settings import Settings
from .tools import fmt, parse_overlap

Point = Tuple[float, float]
_EPS = 1e-9


@dataclass(frozen=True)
class Rect:
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0


def pocket_rect(board_width: float, board_height: float, clearance: float) -> Rect:
    """The pocket: the board's rectangle, larger by the clearance to the right and to the top."""
    return Rect(0.0, 0.0, board_width + clearance, board_height + clearance)


def stepover(settings: Settings) -> float:
    """Distance between neighbouring passes; raises ValueError for an unusable overlap."""
    p = settings.pocket
    overlap = parse_overlap(p.overlap)
    if overlap.endswith("%"):
        step = p.cutter_diameter * (1.0 - float(overlap[:-1]) / 100.0)
    elif overlap.endswith("in"):
        step = p.cutter_diameter - float(overlap[:-2]) * 25.4
    else:
        step = p.cutter_diameter - float(overlap[:-2])
    if not step > 0:
        raise ValueError(p.overlap)
    return step


def depths(zcut: float, infeed: float) -> List[float]:
    """Depth of each pass: equal steps, none deeper than ``infeed``, down to ``zcut``."""
    count = max(1, math.ceil(abs(zcut) / infeed - 1e-6))
    return [zcut * k / count for k in range(1, count + 1)]


def corner_relief_reach(diameter: float) -> float:
    """How far (in X and in Y) a corner relief moves the tool beyond its normal
    corner position: then its edge touches the pocket's corner point."""
    r = diameter / 2.0
    return r - r / math.sqrt(2.0)


def _ring(x0: float, y0: float, x1: float, y1: float) -> List[Point]:
    """A rectangle counter-clockwise from its lower-left corner (climb milling
    on the walls with a clockwise spindle), ending where it began. A rectangle
    without width or height is a line, milled there and back, or a point."""
    flat_x, flat_y = x1 - x0 < _EPS, y1 - y0 < _EPS
    if flat_x and flat_y:
        return [(x0, y0)]
    if flat_x or flat_y:
        return [(x0, y0), (x1, y1), (x0, y0)]
    return [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]


def tool_path(rect: Rect, diameter: float, step: float, corner_relief: bool = True) -> List[Point]:
    """The tool centre's path for one depth: rings from the middle outward,
    each joined to the next at its lower-left corner; the last ring runs along
    the walls, with corner reliefs if asked."""
    r = diameter / 2.0
    cx0, cy0, cx1, cy1 = rect.x0 + r, rect.y0 + r, rect.x1 - r, rect.y1 - r
    if cx1 < cx0 or cy1 < cy0:
        raise ValueError("pocket smaller than the tool")
    half = min(cx1 - cx0, cy1 - cy0) / 2.0
    count = math.ceil(half / step - 1e-9)
    points: List[Point] = []
    for k in range(count, -1, -1):
        inset = min(k * step, half)
        x0, y0 = cx0 + inset, cy0 + inset
        x1, y1 = max(cx1 - inset, x0), max(cy1 - inset, y0)
        if k == 0 and corner_relief:
            e = corner_relief_reach(diameter)
            ring = [(cx0, cy0), (cx0 - e, cy0 - e), (cx0, cy0),
                    (cx1, cy0), (cx1 + e, cy0 - e), (cx1, cy0),
                    (cx1, cy1), (cx1 + e, cy1 + e), (cx1, cy1),
                    (cx0, cy1), (cx0 - e, cy1 + e), (cx0, cy1), (cx0, cy0)]
        else:
            ring = _ring(x0, y0, x1, y1)
        for point in ring:
            if not points or abs(points[-1][0] - point[0]) > _EPS or abs(points[-1][1] - point[1]) > _EPS:
                points.append(point)
    return points


def validate(settings: Settings, board_width: Optional[float], board_height: Optional[float]) -> List[str]:
    """Problem keys (texts in :mod:`i18n`); empty if the pocket can be milled."""
    p = settings.pocket
    problems: List[str] = []
    if p.cutter_diameter <= 0:
        problems.append("pocket_cutter_positive")
    if p.zcut >= 0:
        problems.append("pocket_zcut_negative")
    if p.infeed <= 0:
        problems.append("infeed_positive")
    if p.feed <= 0 or p.vertfeed <= 0:
        problems.append("feed_positive")
    if p.clearance < 0:
        problems.append("pocket_clearance_range")
    if p.cutter_diameter > 0:
        try:
            stepover(settings)
        except ValueError:
            problems.append("pocket_overlap_invalid")
        if board_width is not None and board_height is not None:
            rect = pocket_rect(board_width, board_height, max(p.clearance, 0.0))
            if min(rect.width, rect.height) <= p.cutter_diameter:
                problems.append("pocket_too_small")
    return problems


def render_gcode(settings: Settings, board_width: float, board_height: float) -> str:
    """The G-code file of the pocket (Z0 = surface of the spoilboard)."""
    p, g, m = settings.pocket, settings.general, settings.machine
    rect = pocket_rect(board_width, board_height, p.clearance)
    path = tool_path(rect, p.cutter_diameter, stepover(settings), p.corner_relief)
    passes = depths(p.zcut, p.infeed)
    out = [
        "( kicad-pcb2gcode {}: pocket in the spoilboard for double-sided machining )".format(__version__),
        "( Pocket {} x {} mm, {} mm deep, lower-left corner at X0 Y0 )".format(
            fmt(rect.width), fmt(rect.height), fmt(abs(p.zcut))),
        "( Board {} x {} mm: push it into the lower-left corner )".format(fmt(board_width), fmt(board_height)),
        "( Z0 = SURFACE OF THE SPOILBOARD, not the copper. X0 Y0 = lower-left corner of the pocket. )",
        "( End mill {} mm, {} pass(es){} )".format(
            fmt(p.cutter_diameter), len(passes), ", corner reliefs" if p.corner_relief else ""),
        "",
        "G94 ( Millimeters per minute feed rate. )",
        "G21 ( Units == Millimeters. )",
        "G90 ( Absolute coordinates. )",
    ]
    if not m.nog64:
        out.append("G61 ( Exact path mode: sharp corners. )")
    out += [
        "G0 Z{} ( Retract to tool change height. )".format(fmt(g.zchange)),
        "T1",
        "M5 ( Spindle stop. )",
        "(MSG, Change tool bit to end mill diameter {}mm)".format(fmt(p.cutter_diameter)),
    ]
    if not m.nom6:
        out.append("M6 ( Tool change. )")
    out += [
        "M0 ( Temporary machine stop. )",
        "M3 S{} ( Spindle on clockwise. )".format(fmt(p.speed)),
        "G4 P1 ( Wait for the spindle to get up to speed. )",
        "G0 Z{}".format(fmt(g.zsafe)),
    ]
    for depth in passes:
        out.append("")
        out.append("( Depth {} )".format(fmt(depth)))
        out.append("G0 X{} Y{}".format(fmt(path[0][0]), fmt(path[0][1])))
        out.append("G1 Z{} F{}".format(fmt(depth), fmt(p.vertfeed)))
        for i, (x, y) in enumerate(path[1:]):
            out.append("G1 X{} Y{}".format(fmt(x), fmt(y)) + (" F{}".format(fmt(p.feed)) if i == 0 else ""))
        out.append("G0 Z{}".format(fmt(g.zsafe)))
    out += [
        "",
        "G0 Z{} ( Retract. )".format(fmt(g.zchange)),
        "M5 ( Spindle off. )",
        "M2 ( Program end. )",
        "",
    ]
    return "\n".join(out)


def render_svg(settings: Settings, board_width: float, board_height: float) -> str:
    """Preview image: spoilboard, milled area (the path stroked with the tool
    width), the board pushed into the lower-left corner, the tool centre line
    and the origin."""
    p = settings.pocket
    rect = pocket_rect(board_width, board_height, p.clearance)
    path = tool_path(rect, p.cutter_diameter, stepover(settings), p.corner_relief)
    margin = max(4.0, p.cutter_diameter * 2)
    width, height = rect.width + 2 * margin, rect.height + 2 * margin
    scale = 10.0  # pixels per mm

    def pt(x: float, y: float) -> str:  # SVG's y axis points down
        return "{},{}".format(fmt(x), fmt(rect.y1 - y))

    line = "M" + " L".join(pt(x, y) for x, y in path)
    cross = 0.6 * margin
    return "\n".join([
        '<svg xmlns="http://www.w3.org/2000/svg" width="{}" height="{}" viewBox="{} {} {} {}">'.format(
            fmt(width * scale), fmt(height * scale), fmt(-margin), fmt(-margin), fmt(width), fmt(height)),
        '<rect x="{}" y="{}" width="{}" height="{}" fill="#e3d3ae"/>'.format(
            fmt(-margin), fmt(-margin), fmt(width), fmt(height)),
        '<path d="{}" fill="none" stroke="#b39a6b" stroke-width="{}" stroke-linecap="round" '
        'stroke-linejoin="round"/>'.format(line, fmt(p.cutter_diameter)),
        '<rect x="0" y="{}" width="{}" height="{}" fill="#2e8b57" fill-opacity="0.3" stroke="#1f6b40" '
        'stroke-width="0.25" stroke-dasharray="1.5,1"/>'.format(
            fmt(rect.y1 - board_height), fmt(board_width), fmt(board_height)),
        '<path d="{}" fill="none" stroke="#000000" stroke-width="0.08"/>'.format(line),
        '<path d="M{} L{} M{} L{}" fill="none" stroke="#d01010" stroke-width="0.3"/>'.format(
            pt(-cross, 0), pt(cross, 0), pt(0, -cross), pt(0, cross)),
        "</svg>",
        "",
    ])
