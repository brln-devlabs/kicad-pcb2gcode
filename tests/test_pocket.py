"""Pocket in the spoilboard: geometry, G-code and preview image."""

import math
import xml.etree.ElementTree as ET

import pytest

from kicad_pcb2gcode import pocket
from kicad_pcb2gcode.settings import Settings


def settings(**values):
    s = Settings()
    s.pocket.enabled = True
    for key, value in values.items():
        setattr(s.pocket, key, value)
    return s


def distance_to_path(px, py, path):
    """Shortest distance from a point to the polyline (or the single point)."""
    if len(path) == 1:
        return math.hypot(px - path[0][0], py - path[0][1])
    best = float("inf")
    for (ax, ay), (bx, by) in zip(path, path[1:]):
        dx, dy = bx - ax, by - ay
        length2 = dx * dx + dy * dy
        t = 0.0 if length2 == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length2))
        best = min(best, math.hypot(px - (ax + t * dx), py - (ay + t * dy)))
    return best


def test_pocket_rect_grows_to_the_right_and_top_only():
    rect = pocket.pocket_rect(40.0, 30.0, 0.1)
    assert (rect.x0, rect.y0) == (0.0, 0.0)  # the board is pushed into this corner: X0/Y0
    assert rect.width == pytest.approx(40.1) and rect.height == pytest.approx(30.1)


def test_stepover():
    assert pocket.stepover(settings(cutter_diameter=3.0, overlap="40%")) == pytest.approx(1.8)
    assert pocket.stepover(settings(cutter_diameter=3.0, overlap="1mm")) == pytest.approx(2.0)
    assert pocket.stepover(settings(cutter_diameter=3.0, overlap="0,5 mm")) == pytest.approx(2.5)
    assert pocket.stepover(settings(cutter_diameter=3.175, overlap="0.025in")) == pytest.approx(2.54)
    for bad in ("3mm", "100%", "abc", ""):
        with pytest.raises(ValueError):
            pocket.stepover(settings(cutter_diameter=3.0, overlap=bad))


def test_depths_are_equal_and_never_deeper_than_the_infeed():
    assert pocket.depths(-1.0, 1.0) == [-1.0]
    assert pocket.depths(-1.0, 2.0) == [-1.0]
    assert pocket.depths(-1.0, 0.25) == pytest.approx([-0.25, -0.5, -0.75, -1.0])
    passes = pocket.depths(-2.2, 1.0)
    assert len(passes) == 3 and passes[-1] == pytest.approx(-2.2)
    steps = [a - b for a, b in zip([0.0] + passes, passes)]
    assert all(step <= 1.0 + 1e-9 for step in steps) and max(steps) - min(steps) < 1e-9


@pytest.mark.parametrize("size", [(40.0, 30.0), (12.0, 50.0), (3.5, 3.5), (25.0, 25.0)])
def test_whole_pocket_is_cleared_and_nothing_beyond_the_corner_reliefs(size):
    diameter, step = 3.0, 1.8
    rect = pocket.pocket_rect(size[0], size[1], 0.1)
    path = pocket.tool_path(rect, diameter, step, corner_relief=True)
    r = diameter / 2
    e = pocket.corner_relief_reach(diameter)
    # the tool centre never leaves the pocket by more than the reliefs need
    for x, y in path:
        assert rect.x0 + r - e - 1e-9 <= x <= rect.x1 - r + e + 1e-9
        assert rect.y0 + r - e - 1e-9 <= y <= rect.y1 - r + e + 1e-9
    # every point of the pocket, corners included, is within reach of the tool
    n = 60
    for i in range(n + 1):
        for j in range(n + 1):
            px = rect.x0 + rect.width * i / n
            py = rect.y0 + rect.height * j / n
            assert distance_to_path(px, py, path) <= r + 1e-6, (px, py)


def test_corner_reliefs_reach_exactly_into_the_corners():
    rect = pocket.pocket_rect(40.0, 30.0, 0.1)
    path = pocket.tool_path(rect, 3.0, 1.8, corner_relief=True)
    for cx, cy in ((rect.x0, rect.y0), (rect.x1, rect.y0), (rect.x1, rect.y1), (rect.x0, rect.y1)):
        nearest = min(math.hypot(cx - x, cy - y) for x, y in path)
        assert nearest == pytest.approx(1.5)  # the tool's edge touches the corner point
    plain = pocket.tool_path(rect, 3.0, 1.8, corner_relief=False)
    nearest = min(math.hypot(x - rect.x0, y - rect.y0) for x, y in plain)
    assert nearest == pytest.approx(1.5 * math.sqrt(2))  # round corner: a square board would not fit


def test_walls_are_milled_counter_clockwise_last():
    rect = pocket.pocket_rect(40.0, 30.0, 0.0)
    path = pocket.tool_path(rect, 3.0, 1.8, corner_relief=False)
    assert path[-5:] == [(1.5, 1.5), (38.5, 1.5), (38.5, 28.5), (1.5, 28.5), (1.5, 1.5)]
    # starts in the middle, not at a wall
    x, y = path[0]
    assert 1.5 + 1.8 < x < 38.5 - 1.8 and 1.5 + 1.8 < y < 28.5 - 1.8
    assert all(a != b for a, b in zip(path, path[1:]))  # no zero-length moves


def test_tool_wider_than_the_pocket():
    with pytest.raises(ValueError):
        pocket.tool_path(pocket.pocket_rect(2.0, 10.0, 0.0), 3.0, 1.8)


def test_gcode():
    s = settings()
    s.general.zsafe, s.general.zchange = 5.0, 10.0
    text = pocket.render_gcode(s, 40.0, 30.0)
    code = [line.split("(")[0].strip() for line in text.splitlines()]
    code = [line for line in code if line]
    assert "Z0 = SURFACE OF THE SPOILBOARD" in text
    assert code[:3] == ["G94", "G21", "G90"]
    assert "M0" in code and "M3 S24000" in code and code[-2:] == ["M5", "M2"]
    assert "M6" not in code and "G61" not in code  # GRBL defaults: no M6, no path modes
    assert code.count("G1 Z-1 F200") == 1
    assert any(line.endswith("F1000") for line in code)
    xs = [float(t[1:]) for line in code for t in line.split() if t.startswith("X")]
    ys = [float(t[1:]) for line in code for t in line.split() if t.startswith("Y")]
    e = pocket.corner_relief_reach(3.0)
    assert min(xs) == pytest.approx(1.5 - e, abs=1e-4) and max(xs) == pytest.approx(40.1 - 1.5 + e, abs=1e-4)
    assert min(ys) == pytest.approx(1.5 - e, abs=1e-4) and max(ys) == pytest.approx(30.1 - 1.5 + e, abs=1e-4)
    zs = [float(t[1:]) for line in code for t in line.split() if t.startswith("Z")]
    assert min(zs) == -1.0


def test_gcode_depth_passes_and_controller_options():
    s = settings(zcut=-1.5, infeed=0.5)
    s.machine.nom6 = False
    s.machine.nog64 = False
    text = pocket.render_gcode(s, 40.0, 30.0)
    code = [line.split("(")[0].strip() for line in text.splitlines()]
    plunges = [line for line in code if line.startswith("G1 Z")]
    assert plunges == ["G1 Z-0.5 F200", "G1 Z-1 F200", "G1 Z-1.5 F200"]
    assert "M6" in code and "G61" in code


def test_validate():
    assert pocket.validate(settings(), 40.0, 30.0) == []
    assert pocket.validate(settings(cutter_diameter=0.0), 40.0, 30.0) == ["pocket_cutter_positive"]
    assert pocket.validate(settings(zcut=0.5), 40.0, 30.0) == ["pocket_zcut_negative"]
    assert pocket.validate(settings(infeed=0.0), 40.0, 30.0) == ["infeed_positive"]
    assert pocket.validate(settings(vertfeed=0.0), 40.0, 30.0) == ["feed_positive"]
    assert pocket.validate(settings(clearance=-0.1), 40.0, 30.0) == ["pocket_clearance_range"]
    assert pocket.validate(settings(overlap="4mm"), 40.0, 30.0) == ["pocket_overlap_invalid"]
    assert pocket.validate(settings(cutter_diameter=6.0), 5.0, 30.0) == ["pocket_too_small"]


def test_svg_preview():
    text = pocket.render_svg(settings(), 40.0, 30.0)
    root = ET.fromstring(text)
    assert root.tag.endswith("svg") and len(root.get("viewBox").split()) == 4
    assert len(list(root)) >= 4
