"""Tiling: the moves of every tool repeated for each copy of the board.

The sample files below follow pcb2gcode's writers line by line
(src/ngc_exporter.cpp for isolation and outline, src/drill.cpp for drilling
and milled holes), so the tests see the structure the real files have. A
small simulator then checks that every copy cuts exactly the original paths,
shifted, and that the tool never travels sideways below the safe height.
"""

import math
import re

import pytest

from kicad_pcb2gcode import tiling
from kicad_pcb2gcode.tiling import Layout, TileError, sections, shift_lines, tile_gcode

ZSAFE, ZCHANGE = 5.0, 10.0


def f(value):
    return "{:.5f}".format(value)


def ngc_file(tools, cutter=False, bridges=()):
    """Like NGC_Exporter::export_layer: header, then per tool a tool change and
    the paths; the last tool ends with the retract and the spindle stop."""
    out = ["( pcb2gcode 2.5.0 )", "( Software-independent Gcode )", "", "G94 ( Millimeters per minute feed rate. )",
           "G21 ( Units == Millimeters. )", "", "G90 ( Absolute coordinates. )", "G00 S24000 ( RPM spindle speed. )",
           "G01 F1200.00000 ( Feedrate. )", ""]
    for n, (diameter, paths) in enumerate(tools, 1):
        out += ["", "G00 Z{} (Retract to tool change height)".format(f(ZCHANGE)), "T{}".format(n),
                "M5      (Spindle stop.)", "G04 P1.00000 (Wait for spindle to stop)",
                "(MSG, Change tool bit to {} diameter {}mm)".format("cutter" if cutter else "mill", diameter),
                "M0      (Temporary machine stop.)", "M3 ( Spindle on clockwise. )",
                "G04 P1.00000 (Wait for spindle to get up to speed)"]
        for path in paths:
            out += ["G04 P0 ( dwell for no time -- G64 should not smooth over this point )",
                    "G00 Z{} ( retract )".format(f(ZSAFE)), "",
                    "G00 X{} Y{} ( rapid move to begin. )".format(f(path[0][0]), f(path[0][1]))]
            if cutter:  # one pass with a tab on the second segment
                out += ["G01 Z-2.50000 F60.00000 ( plunge. )",
                        "G04 P0 ( dwell for no time -- G64 should not smooth over this point )", "G01 F800.00000"]
                for i, (x, y) in enumerate(path[1:]):
                    if i in bridges:
                        out.append("G00 Z-0.60000")
                    elif i - 1 in bridges:
                        out += ["G01 Z-2.50000 F60.00000", "G01 F800.00000"]
                    out.append("G01 X{} Y{}".format(f(x), f(y)))
            else:
                out += ["G01 F600.00000", "( Mill infeed pass 1/1 )", "G01 Z-0.25000",
                        "G04 P0 ( dwell for no time -- G64 should not smooth over this point )", "G01 F1200.00000"]
                out += ["G01 X{} Y{}".format(f(x), f(y)) for x, y in path]
        if n == len(tools):
            out += ["", "G04 P0 ( dwell for no time -- G64 should not smooth over this point )",
                    "G00 Z{} ( retract )".format(f(ZCHANGE)), "", "M5 ( Spindle off. )", "G04 P1.00000"]
    out += ["M9 ( Coolant off. )", "M2 ( Program end. )", ""]
    return "\n".join(out) + "\n"


def drill_file(bits):
    """Like ExcellonProcessor::export_ngc (drilling, nog81)."""
    out = ["( pcb2gcode 2.5.0 )", "( Software-independent Gcode )", "",
           "( This file uses only one drill bit. Forced by 'onedrill' option )", "",
           "G94       (Millimeters per minute feed rate.)", "G21       (Units == Millimeters.)",
           "G91.1     (Incremental arc distance mode.)", "G90       (Absolute coordinates.)",
           "G00 S24000     (RPM spindle speed.)", ""]
    for n, holes in enumerate(bits, 1):
        out += ["G00 Z{} (Retract)".format(f(ZCHANGE)), "T{}".format(n), "M5      (Spindle stop.)", "G04 P1.00000",
                "(MSG, Change tool bit to drill size 0.8mm)", "M0      (Temporary machine stop.)",
                "M3      (Spindle on clockwise.)", "G0 Z{}".format(f(ZSAFE)), "G04 P1.00000", "", "G1 F300.00000"]
        for x, y in holes:
            out += ["G0 X{} Y{}".format(f(x), f(y)), "G1 Z-2.50000", "G1 Z{}".format(f(ZSAFE))]
        out.append("")
    out += ["G00 Z{} ( All done -- retract )".format(f(ZCHANGE)), "", "M5      (Spindle off.)", "G04 P1.00000",
            "M9      (Coolant off.)", "M2      (Program end.)", ""]
    return "\n".join(out) + "\n"


def milldrill_file(holes, r=0.5):
    """Like ExcellonProcessor::export_ngc (milldrill): a helix per hole."""
    out = ["( pcb2gcode 2.5.0 )", "( Software-independent Gcode )",
           "( This file uses a mill head of 1.00000mm to drill the 1 hole sizes. )", "( Hole sizes: [3mm] )", "",
           "G94       (Millimeters per minute feed rate.)", "G21       (Units == Millimeters.)",
           "G91.1     (Incremental arc distance mode.)", "G90       (Absolute coordinates.)",
           "S24000    (RPM spindle speed.)", "", "G01 F800.00000 (Feedrate)",
           "G00 Z{} (Retract to tool change height)".format(f(ZCHANGE)), "T1", "M5        (Spindle stop.)",
           "G04 P1.00000", "(MSG, Change tool bit to drill size 1.00000mm)", "M0        (Temporary machine stop.)",
           "M3        (Spindle on clockwise.)", "G04 P1.00000", "G00 Z{}".format(f(ZSAFE)), ""]
    for x, y in holes:
        out += ["G0 X{} Y{}".format(f(x + r), f(y)), "G1 Z0.25000 F60.00000", "G1 F800.00000"]
        for z in (-1.0, -2.0, -2.5, -2.5):
            out.append("G2 X{} Y{} Z{} I{} J0.00000".format(f(x + r), f(y), f(z), f(-r)))
        out.append("G1 Z{}".format(f(ZSAFE)))
    out += ["G00 Z{} ( All done -- retract )".format(f(ZCHANGE)), "", "M5      (Spindle off.)", "G04 P1.00000",
            "M9      (Coolant off.)", "M2      (Program end.)", ""]
    return "\n".join(out) + "\n"


SQUARE = [(0.5, 0.5), (9.5, 0.5), (9.5, 9.5), (0.5, 9.5), (0.5, 0.5)]
TRACE = [(2.0, 2.0), (8.0, 2.0)]
OUTLINE = [(-0.75, -0.75), (10.75, -0.75), (10.75, 10.75), (-0.75, 10.75), (-0.75, -0.75)]
LAYOUT = Layout(columns=3, rows=2, board_width=10.0, board_height=10.0, gap=5.0)


def simulate(text):
    """(cuts, problems): every feed move below Z0 as (tool, start, end, i, j),
    and moves made sideways at full speed below the safe height."""
    pos = {"X": None, "Y": None, "Z": None}
    tool, mode, cuts, problems = None, None, [], []
    for number, raw in enumerate(text.splitlines(), 1):
        code = re.split(r"[(;]", raw, maxsplit=1)[0].upper()
        words = dict((k, float(v)) for k, v in re.findall(r"([A-Z])\s*([-+]?[\d.]+)", code))
        gs = [float(v) for v in re.findall(r"G\s*([\d.]+)", code)]
        if "T" in words:
            tool = int(words["T"])
        if 53.0 in gs:
            continue  # machine coordinates: only the start move goes up
        for g in gs:
            if g in (0.0, 1.0, 2.0, 3.0):
                mode = g
        if not any(k in words for k in "XYZ"):
            continue
        start = dict(pos)
        for k in "XYZ":
            if k in words:
                pos[k] = words[k]
        sideways = (pos["X"], pos["Y"]) != (start["X"], start["Y"])
        if mode == 0 and sideways and (pos["Z"] is None or pos["Z"] < ZSAFE - 1e-9):
            problems.append("line {}: rapid sideways at Z{}".format(number, pos["Z"]))
        if mode in (1.0, 2.0, 3.0) and min(start["Z"], pos["Z"]) < 0:
            cuts.append((tool, mode, tuple(round(start[k], 4) for k in "XYZ"), tuple(round(pos[k], 4) for k in "XYZ"),
                         round(words.get("I", 0.0), 4), round(words.get("J", 0.0), 4)))
    return cuts, problems


def shifted(cuts, dx, dy):
    return [(t, m, (a[0] + dx, a[1] + dy, a[2]), (b[0] + dx, b[1] + dy, b[2]), i, j) for t, m, a, b, i, j in cuts]


def rounded(cuts):
    return sorted((t, m, tuple(round(v, 4) for v in a), tuple(round(v, 4) for v in b), i, j)
                  for t, m, a, b, i, j in cuts)


SAMPLES = {
    "isolation, two tools": ngc_file([(0.154, [SQUARE, TRACE]), (0.4, [TRACE])]),
    "outline with tabs": ngc_file([(1.5, [OUTLINE])], cutter=True, bridges=(1,)),
    "drill, two bits": drill_file([[(1.0, 1.0), (2.54, 1.0)], [(5.0, 8.0)]]),
    "milled holes": milldrill_file([(3.0, 3.0), (7.0, 7.0)]),
}


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_every_copy_cuts_the_original_paths_shifted(name):
    original = SAMPLES[name]
    tiled = tile_gcode(original, LAYOUT, ZSAFE)
    cuts, problems = simulate(original)
    assert cuts and not problems
    tiled_cuts, tiled_problems = simulate(tiled)
    assert tiled_problems == []
    expected = []
    for tile in LAYOUT.tiles():
        expected += shifted(cuts, tile.dx, tile.dy)
    assert rounded(tiled_cuts) == rounded(expected)


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_tool_changes_and_program_end_stay_once_per_tool(name):
    original = SAMPLES[name]
    tiled = tile_gcode(original, LAYOUT, ZSAFE)

    def count(pattern, text):
        return len(re.findall(pattern, text, re.MULTILINE))

    for pattern in (r"^T\d+", r"^M0\b", r"^M3\b", r"^M5\b", r"^M2\b", r"^\(MSG"):
        assert count(pattern, tiled) == count(pattern, original), pattern
    assert tiled.splitlines()[0] == "( kicad-pcb2gcode tiles: 6 boards, 3 x 2, 15 x 15 mm apart )"
    assert tiled.splitlines()[1:4] == original.splitlines()[:3]
    assert tiled.endswith(original[original.rindex("M9"):])


def test_each_tool_mills_all_copies_before_the_next_tool():
    tiled = tile_gcode(SAMPLES["isolation, two tools"], LAYOUT, ZSAFE)
    cuts, _ = simulate(tiled)
    tools = [tool for tool, *_ in cuts]
    assert tools == sorted(tools)  # all of tool 1, then all of tool 2
    notes = re.findall(r"tile (\d)/6", tiled)
    assert notes == [str(n) for n in range(1, 7)] * 2


def test_copies_are_milled_row_by_row_every_other_row_backwards():
    tiles = LAYOUT.tiles()
    assert [(t.column, t.row) for t in tiles] == [(0, 0), (1, 0), (2, 0), (2, 1), (1, 1), (0, 1)]
    assert [(t.dx, t.dy) for t in tiles][:4] == [(0, 0), (15, 0), (30, 0), (30, 15)]
    assert (LAYOUT.width, LAYOUT.height, LAYOUT.count) == (40, 25, 6)


def test_the_tool_goes_up_before_moving_to_the_next_copy():
    tiled = tile_gcode(SAMPLES["isolation, two tools"], LAYOUT, ZSAFE)
    lines = tiled.splitlines()
    for i, line in enumerate(lines):
        if re.search(r"\(tile [2-6]/6", line):
            assert line.startswith("G00 Z5 ")
            assert lines[i + 1].startswith("G00 X")  # straight on to the start of the first path
        elif "(tile 1/6" in line:
            assert line.startswith("(")  # the first copy needs no move up


def test_the_extents_grow_by_the_copies():
    cuts, _ = simulate(tile_gcode(SAMPLES["outline with tabs"], LAYOUT, ZSAFE))
    xs = [p[0] for _, _, a, b, _, _ in cuts for p in (a, b)]
    ys = [p[1] for _, _, a, b, _, _ in cuts for p in (a, b)]
    assert (min(xs), max(xs)) == (-0.75, 40.75)
    assert (min(ys), max(ys)) == (-0.75, 25.75)


def test_a_single_tile_only_marks_the_file():
    one = Layout(1, 1, 10.0, 10.0, 5.0)
    original = SAMPLES["drill, two bits"]
    tiled = tile_gcode(original, one, ZSAFE)
    assert simulate(tiled)[0] == simulate(original)[0]


def test_shift_lines_keeps_comments_arc_centres_and_precision():
    lines = ["G00 X1.00000 Y-2.50000 ( rapid move to begin. X9 )\n", "G2 X1.5 Y2 Z-1 I-0.5 J0\n", "G1 Z-0.25\n",
             "X-10.00000 Y0.00000\n", "(MSG, Change tool bit to drill size 0.8mm)\n", "G04 P0\n"]
    assert shift_lines(lines, 10.0, 2.5) == [
        "G00 X11.00000 Y0.00000 ( rapid move to begin. X9 )\n", "G2 X11.50000 Y4.5 Z-1 I-0.5 J0\n", "G1 Z-0.25\n",
        "X0.00000 Y2.50000\n", "(MSG, Change tool bit to drill size 0.8mm)\n", "G04 P0\n"]


def test_sections_leave_tool_change_and_retract_outside():
    lines = SAMPLES["drill, two bits"].splitlines(keepends=True)
    found = sections(lines)
    assert len(found) == 2
    first = lines[found[0].start:found[0].end]
    assert first[0].startswith("G0 X1.00000") and first[-1].startswith("G1 Z5")  # last hole drilled, back up
    assert not any(line.startswith(("T", "M", "G00 Z10", "G04")) for line in first)


def test_moves_a_shift_would_get_wrong_are_refused():
    base = ngc_file([(0.154, [TRACE])])
    for bad in ("G91", "G92 X0 Y0", "M98 P100", "G53 G0 X0 Y0"):
        text = base.replace("G01 X8.00000 Y2.00000", "G01 X8.00000 Y2.00000\n" + bad + "\nG01 X8.00000 Y3.00000")
        with pytest.raises(TileError):
            tile_gcode(text, LAYOUT, ZSAFE)
    with pytest.raises(TileError):
        tile_gcode("G21\nG90\nM2\n", LAYOUT, ZSAFE)


def test_tile_file_works_once(tmp_path):
    path = tmp_path / "b_front.ngc"
    path.write_text(SAMPLES["isolation, two tools"])
    assert tiling.tile_file(str(path), LAYOUT, ZSAFE) is True
    text = path.read_text()
    assert tiling.tile_file(str(path), LAYOUT, ZSAFE) is False
    assert path.read_text() == text


def test_crlf_files_stay_crlf(tmp_path):
    path = tmp_path / "b_drill.ngc"
    path.write_bytes(SAMPLES["drill, two bits"].replace("\n", "\r\n").encode())
    tiling.tile_file(str(path), LAYOUT, ZSAFE)
    data = path.read_bytes()
    assert b"\r\n" in data and data.count(b"\n") == data.count(b"\r\n")


def test_validate():
    assert tiling.validate(1, 1, 5.0, False, False, 1.5) == []  # off: nothing needed
    assert tiling.validate(3, 2, 5.0, True, True, 1.5) == []
    assert tiling.validate(0, 2, 5.0, True, True, 1.5) == ["tiles_range"]
    assert tiling.validate(3, 2, -1.0, True, True, 1.5) == ["tiles_gap_range"]
    assert tiling.validate(3, 2, 5.0, False, False, 1.5) == ["tiles_need_outline"]
    assert tiling.validate(3, 2, 1.0, True, True, 1.5) == ["tiles_gap_small"]
    assert tiling.validate(3, 2, 1.0, True, False, 1.5) == []  # outline not cut


def test_preview_image():
    svg = tiling.render_svg(LAYOUT, 1.5)
    assert svg.startswith("<svg ") and svg.count('fill="#2e8b57"') == 6
    assert svg.count('rx="0.75"') == 6  # the groove of the outline cutter around every copy
    assert 'rx=' not in tiling.render_svg(LAYOUT)
    width = float(re.search(r'viewBox="[^"]*"', svg).group(0).split()[2])
    assert math.isclose(width, 40 + 2 * 4)  # 4 mm around the panel


def test_drilling_cycle_g81():
    """Without nog81: G81 with the first hole on the same line, the other
    holes as bare X/Y lines, G80 at the end of each bit."""
    text = drill_file([[(1.0, 1.0)]]).replace(
        "G1 F300.00000\nG0 X1.00000 Y1.00000\nG1 Z-2.50000\nG1 Z5.00000\n",
        "G81 R5.00000 Z-2.50000 F300.00000 X1.00000 Y1.00000\nX2.54000 Y1.00000\nG80\n")
    tiled = tile_gcode(text, Layout(2, 1, 10.0, 10.0, 5.0), ZSAFE)
    body = tiled[tiled.index("(tile 1/2"):tiled.index("G00 Z10.00000 ( All done")]
    assert body.splitlines() == [
        "(tile 1/2: column 1, row 1, X+0 Y+0)",
        "G81 R5.00000 Z-2.50000 F300.00000 X1.00000 Y1.00000", "X2.54000 Y1.00000", "G80",
        "G00 Z5 (tile 2/2: column 2, row 1, X+15 Y+0)",
        "G81 R5.00000 Z-2.50000 F300.00000 X16.00000 Y1.00000", "X17.54000 Y1.00000", "G80", ""]
