"""Check tiled G-code from real pcb2gcode runs against untiled runs of the
same board: python3 check_tiles.py TILED SINGLE [only-these-jobs ...].

Every tiled file must start at the same corner as the untiled one and reach
further by (columns - 1) and (rows - 1) times the pitch named in its first
line; the pitch must be the board size (outline extent minus the cutter)
plus the gap. Files not listed after the folders must be untiled and
identical in extent."""
import glob
import os
import re
import sys

from extents import extents

tiled_dir, single_dir, only = sys.argv[1], sys.argv[2], set(sys.argv[3:])
HEADER = re.compile(r"\( kicad-pcb2gcode tiles: (\d+) boards, (\d+) x (\d+), ([\d.]+) x ([\d.]+) mm apart \)")
ok = True


def job(name):
    stem = os.path.splitext(name)[0][3:]  # without the 01_ prefix
    for kind in ("mask_front", "mask_back", "npth_drill", "npth_milldrill"):
        if stem.endswith("_" + kind):
            return kind
    return stem.rsplit("_", 1)[-1]


single = {job(os.path.basename(p)): p for p in glob.glob(os.path.join(single_dir, "*.ngc"))}
for path in sorted(glob.glob(os.path.join(tiled_dir, "*.ngc"))):
    name, kind = os.path.basename(path), job(os.path.basename(path))
    m = HEADER.match(open(path).readline())
    want_tiled = not only or kind in only
    if bool(m) != want_tiled:
        print("{}: {}".format(name, "not tiled" if want_tiled else "tiled, should be one board"))
        ok = False
        continue
    if kind not in single:
        print("{}: no untiled file to compare with".format(name))
        continue
    a, b = extents(single[kind]), extents(path)
    dx = dy = 0.0
    if m:
        columns, rows, px, py = int(m.group(2)), int(m.group(3)), float(m.group(4)), float(m.group(5))
        dx, dy = (columns - 1) * px, (rows - 1) * py
    expected = (a[0], a[1] + dx, a[2], a[3] + dy)
    good = all(abs(u - v) < 0.002 for u, v in zip(b, expected))
    print("{:<28} {} {}".format(name, "ok  " if good else "BAD ",
                                " ".join("{:8.3f}".format(v) for v in b)))
    if not good:
        print("  expected " + " ".join("{:8.3f}".format(v) for v in expected))
        ok = False
    if m and kind == "outline":
        # outline cut around the board with the default 1.5 mm cutter; the
        # tolerance allows for the width of the Edge.Cuts line
        width = a[1] - a[0] - 1.5
        if abs(px - (width + 5.0)) > 0.15:
            print("  pitch {} is not board width {:.3f} + gap 5".format(px, width))
            ok = False
sys.exit(0 if ok else 1)
