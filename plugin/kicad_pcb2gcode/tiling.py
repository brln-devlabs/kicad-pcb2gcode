"""Tiling: several copies of the board on one blank, in columns and rows.

pcb2gcode has tile-x/tile-y options, but it places the copies one bounding
box apart, and that box depends on the layers of each run: the outline plus
cutter and isolation margin, or the copper alone. The solder mask and NPTH
runs would come out at a different pitch than copper and outline, and the
gap between the boards cannot be chosen. So the plugin tiles the finished
G-code itself:

* the copies are the board's outline rectangle plus the gap apart, the same
  for every file; copy 1 stays where the board was (lower-left corner on
  X0/Y0), the others follow to the right (X) and to the top (Y);
* for every tool of a file the moves of that tool are repeated once per copy,
  shifted in X and Y - so a file changes tools as often as before. The copies
  are milled row by row, every other row backwards, to keep travel short;
* between two copies the tool goes up to the safe height first.

Only X and Y words change. Arc centres (I, J) are relative to the arc start
(pcb2gcode writes G91.1), so they move along by themselves.

The pattern is symmetric, so it fits a mirrored file (the bottom side) too:
turned over about the centre line of the whole panel, copy k of the top side
lands where some copy of the bottom side is.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from .tools import fmt

TAG = "kicad-pcb2gcode tiles"


class TileError(Exception):
    """A G-code file the plugin cannot tile safely."""


@dataclass(frozen=True)
class Tile:
    number: int  # 1, 2 ... in the order of machining
    column: int  # 0 = leftmost
    row: int  # 0 = bottom
    dx: float
    dy: float


@dataclass(frozen=True)
class Layout:
    columns: int
    rows: int
    board_width: float
    board_height: float
    gap: float

    @property
    def count(self) -> int:
        return self.columns * self.rows

    @property
    def pitch_x(self) -> float:
        return self.board_width + self.gap

    @property
    def pitch_y(self) -> float:
        return self.board_height + self.gap

    @property
    def width(self) -> float:
        """Width of the panel: all copies with the gaps between them."""
        return self.columns * self.board_width + (self.columns - 1) * self.gap

    @property
    def height(self) -> float:
        return self.rows * self.board_height + (self.rows - 1) * self.gap

    def tiles(self) -> List[Tile]:
        """All copies in the order of machining: row by row from the bottom,
        every other row from right to left."""
        result = []
        for row in range(self.rows):
            columns = range(self.columns) if row % 2 == 0 else range(self.columns - 1, -1, -1)
            for column in columns:
                result.append(Tile(len(result) + 1, column, row, column * self.pitch_x, row * self.pitch_y))
        return result


# -- reading G-code ------------------------------------------------------------

_WORD = re.compile(r"([A-Z])\s*([-+]?(?:\d+\.?\d*|\.\d+))", re.IGNORECASE)
_XY = re.compile(r"(?<![A-Z])([XY])(\s*)([-+]?(?:\d+\.?\d*|\.\d+))", re.IGNORECASE)


def _split(line: str) -> Tuple[str, str]:
    """(code, rest): the code before the first comment, and the comment with
    the line ending."""
    body = line.rstrip("\r\n")
    ending = line[len(body):]
    cut = len(body)
    for mark in ("(", ";"):
        idx = body.find(mark)
        if 0 <= idx < cut:
            cut = idx
    return body[:cut], body[cut:] + ending


def _words(code: str) -> List[Tuple[str, float]]:
    return [(letter.upper(), float(value)) for letter, value in _WORD.findall(code)]


def _has_xy(code: str) -> bool:
    return any(letter in ("X", "Y") for letter, _ in _words(code))


def _is_spindle_on(code: str) -> bool:
    return any(letter == "M" and value in (3.0, 4.0) for letter, value in _words(code))


def _is_feed_move_without_xy(code: str) -> bool:
    """G1/G2/G3 (or a modal move) with Z only, or G80: still part of the cuts
    after the last X/Y move, e.g. the plunge into the last hole."""
    words = _words(code)
    if not words or any(letter in ("X", "Y", "M", "T") for letter, _ in words):
        return False
    gcodes = [value for letter, value in words if letter == "G"]
    if gcodes == [80.0]:
        return True
    if any(value not in (1.0, 2.0, 3.0) for value in gcodes):
        return False
    return any(letter == "Z" for letter, _ in words)


def _check_body(lines: List[str]) -> None:
    """Refuse moves that a plain X/Y shift would get wrong: incremental
    coordinates, coordinate offsets, machine coordinates with X/Y, subroutines.
    pcb2gcode writes none of them for a single tile."""
    for line in lines:
        code, _ = _split(line)
        words = _words(code)
        gcodes = {value for letter, value in words if letter == "G"}
        bad = gcodes & {91.0, 92.0, 10.0, 52.0}
        if 53.0 in gcodes and _has_xy(code):
            bad.add(53.0)
        if bad:
            raise TileError("G{} in the moves".format(fmt(min(bad))))
        if any(letter == "O" or (letter == "M" and value in (98.0, 99.0)) for letter, value in words):
            raise TileError("subroutine in the moves")


def _shift(code: str, dx: float, dy: float) -> str:
    def repl(m: "re.Match[str]") -> str:
        letter, space, text = m.group(1), m.group(2), m.group(3)
        value = float(text) + (dx if letter.upper() == "X" else dy)
        if "." in text:
            decimals = max(len(text.split(".", 1)[1]), 5)
            out = "{:.{}f}".format(value, decimals)
            if float(out) == 0:
                out = out.lstrip("-")
        else:
            out = fmt(value)
        return letter + space + out

    return _XY.sub(repl, code)


def shift_lines(lines: List[str], dx: float, dy: float) -> List[str]:
    """``lines`` with every X and Y word moved by (dx, dy); comments untouched."""
    out = []
    for line in lines:
        code, rest = _split(line)
        out.append(_shift(code, dx, dy) + rest if (dx or dy) and _has_xy(code) else line)
    return out


@dataclass
class _Section:
    start: int  # first line repeated per copy
    end: int  # one past the last


def sections(lines: List[str]) -> List[_Section]:
    """The moves of every tool: from the first X/Y move after the spindle is
    switched on to the last X/Y move before the next tool change (or the end),
    plus the Z moves that still belong to it (the plunge into the last hole).

    The tool change block before and the retract after stay outside, so they
    run once."""
    starts = [i for i, line in enumerate(lines) if _is_spindle_on(_split(line)[0])]
    result = []
    for n, on in enumerate(starts):
        limit = starts[n + 1] if n + 1 < len(starts) else len(lines)
        xy = [i for i in range(on + 1, limit) if _has_xy(_split(lines[i])[0])]
        if not xy:
            continue
        end = xy[-1] + 1
        while end < limit and (_is_feed_move_without_xy(_split(lines[end])[0]) or not lines[end].strip()):
            end += 1
        while end > xy[-1] + 1 and not lines[end - 1].strip():
            end -= 1
        result.append(_Section(xy[0], end))
    return result


def tile_gcode(text: str, layout: Layout, zsafe: float) -> str:
    """The G-code ``text`` with the moves of every tool repeated for all
    copies of ``layout``. Raises TileError for a file it cannot tile safely."""
    lines = text.splitlines(keepends=True)
    found = sections(lines)
    if not found:
        raise TileError("no tool moves found")
    ending = "\r\n" if lines and lines[0].endswith("\r\n") else "\n"
    tiles = layout.tiles()
    out: List[str] = [
        "( {}: {} boards, {} x {}, {} x {} mm apart )".format(
            TAG, layout.count, layout.columns, layout.rows, fmt(round(layout.pitch_x, 4)),
            fmt(round(layout.pitch_y, 4))) + ending]
    done = 0
    for section in found:
        body = lines[section.start:section.end]
        _check_body(body)
        out.extend(lines[done:section.start])
        for tile in tiles:
            note = "(tile {}/{}: column {}, row {}, X+{} Y+{})".format(
                tile.number, layout.count, tile.column + 1, tile.row + 1, fmt(round(tile.dx, 4)),
                fmt(round(tile.dy, 4)))
            if tile.number > 1:
                out.append("G00 Z{} {}".format(fmt(zsafe), note) + ending)
            else:
                out.append(note + ending)
            out.extend(shift_lines(body, tile.dx, tile.dy))
            if body and not body[-1].endswith(("\n", "\r")):
                out[-1] += ending
        done = section.end
    out.extend(lines[done:])
    return "".join(out)


def is_tiled(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return TAG in fh.readline()
    except OSError:
        return False


def tile_file(path: str, layout: Layout, zsafe: float) -> bool:
    """Tile the G-code file ``path`` in place. Returns False if it was tiled
    already; raises TileError if it cannot be tiled."""
    if is_tiled(path):
        return False
    with open(path, "r", encoding="utf-8", errors="replace", newline="") as fh:
        text = fh.read()
    tiled = tile_gcode(text, layout, zsafe)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fh:
        fh.write(tiled)
    os.replace(tmp, path)
    return True


# -- preview -------------------------------------------------------------------


def render_svg(layout: Layout, cutter_diameter: Optional[float] = None) -> str:
    """Overview image: the copies on the blank, the groove of the outline
    cutter around each (when the outline is cut) and the origin."""
    radius = cutter_diameter / 2.0 if cutter_diameter else 0.0
    margin = max(4.0, 2 * radius + 2.0)
    width, height = layout.width + 2 * margin, layout.height + 2 * margin
    scale = 10.0  # pixels per mm
    top = layout.height  # SVG's y axis points down

    out = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="{}" height="{}" viewBox="{} {} {} {}">'.format(
            fmt(width * scale), fmt(height * scale), fmt(-margin), fmt(-margin), fmt(width), fmt(height)),
        '<rect x="{}" y="{}" width="{}" height="{}" fill="#c9b27c"/>'.format(
            fmt(-margin), fmt(-margin), fmt(width), fmt(height)),
    ]
    for tile in layout.tiles():
        x0, y1 = tile.dx, top - tile.dy
        y0 = y1 - layout.board_height
        if radius:
            out.append('<rect x="{}" y="{}" width="{}" height="{}" rx="{}" fill="none" stroke="#8a7348" '
                       'stroke-width="{}"/>'.format(
                           fmt(x0 - radius), fmt(y0 - radius), fmt(layout.board_width + 2 * radius),
                           fmt(layout.board_height + 2 * radius), fmt(radius), fmt(2 * radius)))
        out.append('<rect x="{}" y="{}" width="{}" height="{}" fill="#2e8b57" fill-opacity="0.55" '
                   'stroke="#1f6b40" stroke-width="0.25"/>'.format(
                       fmt(x0), fmt(y0), fmt(layout.board_width), fmt(layout.board_height)))
    cross = 0.6 * margin
    out += [
        '<path d="M{},{} L{},{} M{},{} L{},{}" fill="none" stroke="#d01010" stroke-width="0.3"/>'.format(
            fmt(-cross), fmt(top), fmt(cross), fmt(top), fmt(0), fmt(top - cross), fmt(0), fmt(top + cross)),
        "</svg>",
        "",
    ]
    return "\n".join(out)


# -- settings ------------------------------------------------------------------


def validate(columns: int, rows: int, gap: float, has_box: bool, outline_cut: bool,
             cutter_diameter: float) -> List[str]:
    """Problem keys (translated for display by :mod:`i18n`)."""
    problems = []
    if columns < 1 or rows < 1:
        problems.append("tiles_range")
    if gap < 0:
        problems.append("tiles_gap_range")
    if max(columns, 1) * max(rows, 1) > 1 and not problems:
        if not has_box:
            problems.append("tiles_need_outline")
        elif outline_cut and gap < cutter_diameter:
            problems.append("tiles_gap_small")
    return problems
