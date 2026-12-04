# kicad-pcb2gcode

A KiCad 9/10 plugin that turns the board open in the PCB editor into CNC
G-code with [pcb2gcode](https://github.com/pcb2gcode/pcb2gcode): isolation
milling, drilling and board outline, with defaults for GRBL machines.

*Deutsche Anleitung: [README.de.md](README.de.md)*

One click on the toolbar button opens a settings window (one per board: pressing
the button again brings the open window to the front). **Generate G-code**
then

1. exports the copper layers, `Edge.Cuts` and the drill file with `kicad-cli`
   (from a copy of the board as it is open in KiCad, so unsaved edits are
   included and your file is not touched),
2. works out which copper sides actually carry traces,
3. writes a `millproject` file and runs pcb2gcode,
4. leaves the G-code in a `gcode/` folder next to the board.

<p>
  <img src="docs/images/dialog-general-en.png" width="49%" alt="Settings window, General tab">
  <img src="docs/images/dialog-isolation-en.png" width="49%" alt="Settings window, Isolation tab">
</p>

<sub>Previews drawn from the dialog's own field definitions with
<code>scripts/render_previews.py</code>. The real window follows your
operating system's look.</sub>

## Requirements

| | |
|---|---|
| KiCad | 9.0 or newer, with the API server enabled (see below) |
| pcb2gcode | 2.5 or newer (3.x recommended) – [releases](https://github.com/pcb2gcode/pcb2gcode/releases), `apt install pcb2gcode`, `brew install pcb2gcode` |
| Linux only | wxPython from the system for the settings window, e.g. `sudo apt install python3-wxgtk4.0` (KiCad packages usually pull it in) |

The plugin itself is pure Python. KiCad creates its Python environment and
installs `kicad-python` automatically.

## Installation

1. Download `kicad-pcb2gcode-<version>.zip` from the
   [releases](https://github.com/brln-devlabs/kicad-pcb2gcode/releases) and
   unzip it into KiCad's plugin folder:

   | OS | Folder |
   |---|---|
   | Windows | `Documents\KiCad\<version>\plugins\` |
   | macOS | `~/Documents/KiCad/<version>/plugins/` |
   | Linux | `~/.local/share/kicad/<version>/plugins/` |

   You should end up with `…/plugins/kicad-pcb2gcode/plugin.json`.
   Alternatively clone this repository and run `python scripts/install.py`.
2. In KiCad: **Preferences → Preferences → Plugins → Enable KiCad API**.
3. Restart KiCad. The first start takes a moment while KiCad sets up the
   plugin's Python environment. The **pcb2gcode** button then appears in the
   PCB editor toolbar.

## Usage

Open a board, press the toolbar button, check the settings, press
**Generate G-code**. The tabs:

* **General** – which copper sides to mill (automatic, top, bottom, both),
  drilling and outline on/off, output folder, origin, safe and tool-change
  heights, path to pcb2gcode.
* **Tiling** – several copies of the board on one blank, see below.
* **Double-sided** – double-sided machining, direction of turning over and
  pocket in the spoilboard, see below.
* **Isolation** – available mill diameters (the width your tool cuts at the
  milling depth, one or several), depth, feeds, isolation width, overlap
  (percent or length), Voronoi mode – the same fields as in pcb2gcodeGUI.
* **Drilling** – depth, feed, available drill sizes, milling large holes;
  plated (PTH) and non-plated (NPTH) holes together in one file (default),
  in two files (`<board>_drill.ngc` and `<board>_npth_drill.ngc`), or only
  one kind.
* **Outline** – cutter, depth per pass, holding tabs.
* **Solder mask** – mills the openings of `F.Mask`/`B.Mask` free (on by default),
  see below.
* **Machine** – G-code dialect switches and extra pcb2gcode options.

Next to the tabs a **preview** shows the images pcb2gcode draws, as
pcb2gcodeGUI does: copper with tool paths per side, drill holes, outline,
solder mask – and, listed first, spots where the clearance could not be kept.
It fills after **Generate G-code** and shows the last run's images when the
window opens. Zoom smoothly with the mouse wheel (around the pointer), drag with the
left or middle button to move the view, double-click or **⤢** to fit. Every
frame is drawn from the vector paths, also while zooming and moving, so the image
stays sharp at any zoom. Large images are simplified to what the screen can show
(below half a pixel) and kept in tiles rendered at exactly the current zoom. The
images are kept in `gcode/preview/`; **↗** opens the selected
one in the web browser (needed with wxPython older than 4.1, which cannot draw
SVG).

Gerber and drill files are exported relative to KiCad's drill/place file
origin (**Use drill/place file origin**, on by default – the same as the
option in KiCad's plot dialog). If that origin is still at 0/0, a small note under the
file name says so (hover it for details) and the log repeats it. With
**Board corner at X0/Y0** the G-code does not depend on that origin; it only
matters with **Use drill/place file origin** on and the board corner off.

The defaults come from a proven pcb2gcodeGUI setup on a GRBL machine with a
24 000 rpm spindle: an engraving bit cutting 0.154 mm wide at 0.25 mm depth
(0.1 mm extra offset), one drill size, a 1.5 mm end mill
for the outline cut in a single 2.5 mm pass with two 0.5 mm tabs. One
difference: the isolation width is 1 mm instead of that setup's 2 mm, which
with copper pours mills hardly more and makes pcb2gcode much slower.
**Always check the numbers against your tools and air-cut new settings
first.**

### Output

```
my-board/
  my-board.kicad_pcb
  my-board.pcb2gcode.json   settings of this board (commit it with the design)
  gcode/
    01_my-board_back.ngc       isolation milling, bottom side
    02_my-board_mask_back.ngc  solder mask openings, bottom side
    03_my-board_mask_front.ngc solder mask openings, top side
    04_my-board_drill.ngc      drilling
    05_my-board_outline.ngc    board outline
    millproject                the exact pcb2gcode configuration used
    millproject_mask           … and the one of the solder-mask run
    millproject_npth           … and of the NPTH run (holes separately)
    cam/                       exported Gerber and drill files
```

The numbers in front of the file names are the order of work: copper, solder
mask openings, holes – after the mask, so no lacquer runs into them – and the
outline last. With **Double-sided machining** they follow its order of work
(see below), the pocket in the spoilboard (`<board>_pocket.ngc`) included.

The extension is selectable in the **General** tab (`.ngc`, `.nc`, `.gcode`,
`.tap`, `.cnc`, `.txt`); pcb2gcode writes `.ngc` and the plugin renames the
files afterwards.

Run the files in your G-code sender (Candle, UGS, bCNC, CNCjs …) in the order
of their numbers and change tools in between. pcb2gcode's own autoleveller does not support GRBL; use the
height-map feature of your sender instead.

### GRBL notes

The defaults switch off what GRBL does not understand: `G64` (path blending),
`G81` (drilling cycle) and `M6` (tool change). With grblHAL and a tool
changer you can turn `M6` back on in the **Machine** tab. GRBL does
understand `G91.1`; *No G91.1* is there for controllers that do not.

pcb2gcode writes a tool-change block before every tool, the first one of each
file included: retract to the tool-change height, spindle off, a message with
the tool size, a pause (`M0`, resume with cycle start), spindle on. With
**Skip the pause at the start of each file** (tab **Machine**, off by default)
the first pause of each file is removed; pauses for tool changes inside a file
stay.

Before that block, every file first moves Z to machine height −60 mm (`G53 G0
Z-60`, 60 mm below the Z limit switch) and then over X0/Y0, so the spindle only
goes down to the work once it is above the origin (**Start at X0/Y0, raised to
machine Z**, tab **Machine**, on by default; the height is adjustable). `G53` uses
machine coordinates and therefore needs homing (`$22=1`). Plain G-code cannot
ask where Z is, so "only go up if it is below the travel height" is not
possible; going all the way up is the safe way to get the same result.

### Origin and double-sided boards

With **Board corner at X0/Y0** (default) the lower-left corner of the board
outline (`Edge.Cuts`, line centres) is exactly X0/Y0 in every file. The
bottom side is mirrored about the board's own centre line – left/right or
top/bottom, tab **Double-sided** – so it covers the same rectangle as the
top. pcb2gcode's built-in `zero-start` is not used for this: it adds a margin
of one cutter diameter and mirrors the bottom into negative X.

#### Double-sided machining

![Double-sided machining: mill the top side and cut the outline out of the blank, turn the board over left/right into the frame or pocket, mill the bottom](docs/images/flip-frame-en.svg)

For double-sided boards without alignment pins. With **Double-sided
machining** (at the top of the tab **Double-sided**; command line
`--double-sided`) the plugin

* mills the top side, the holes and the outline from the top, on a blank
  larger than the board, with the board's lower-left corner at X0/Y0. The
  outline is cut in the same setup as the top side, so the board's edges
  match the top copper exactly;
* then has the cut-out board turned over into a frame of exactly its size or
  into a pocket it mills into the spoilboard (see below). Their lower-left
  corner is X0/Y0 – it may be set anew, the board's edges carry the
  alignment. The bottom side is mirrored about the board's centre line and
  fits the board pushed into that corner;
* with **Mill solder mask openings** puts the solder mask last, on both
  sides, and drills the holes at the very end, after the mask, so no lacquer
  runs into them;
* writes the order of work to the log and to `gcode/STEPS.txt`
  (`ABLAUF.txt` in German):

```
- blank larger than the board on the machine, X0/Y0 = lower-left corner of the board
01_board_front.ngc       top side
02_board_outline.ngc     cut the outline, top side up
- take off the board and the rest of the blank; from now on X0/Y0 = lower-left corner of the frame
- turn the board over left/right, into the frame, bottom side up; Z0 on the copper
03_board_back.ngc        bottom side
- apply and cure the solder mask, board back into the frame (bottom side up)
04_board_mask_back.ngc   solder mask bottom
- turn the board over – keep the origin
05_board_mask_front.ngc  solder mask top
06_board_drill.ngc       drill – after the solder mask
```

The files are numbered in this order; lines starting with "-" are what you do
in between. Without solder mask openings the holes are drilled right after
the top side, before the outline (`01_board_front`, `02_board_drill`,
`03_board_outline`, …). Untick
**Cut board outline** if the blank already has its final size: it then goes
into the frame (or pocket) right away and is milled on top there.

<img src="docs/images/dialog-double-sided-en.png" width="60%" alt="Double-sided tab with the order of work in the log">

For non-rectangular boards the frame has the size of the outline's bounding
rectangle. The alignment follows pcb2gcode's coordinate formulas, which
`tests/test_placement.py` reproduces; still verify on a scrap piece first.

#### Pocket in the spoilboard

Instead of a frame the plugin can mill a pocket into the spoilboard:
**Mill a pocket for the board into the spoilboard** (tab **Double-sided**,
together with **Double-sided machining** only; command line `--pocket`)
writes `<board>_pocket.ngc`.

* The pocket has the size of the board outline, its lower-left corner is
  X0/Y0. It is milled after the outline, once the board and the rest of the
  blank are off the machine; X0/Y0 may be set anew for it. The
  **clearance** (0.1 mm) is added on the right and at the top only: the
  board is pushed into the lower-left corner every time it goes in, so it
  sits exactly on the origin whichever way round it lies.
* **Z0 of this file is the surface of the spoilboard**, not the copper – the
  file header and the order of work say so too.
* The pocket is cleared from the middle outward, the walls last, climb
  milled, in several passes if needed. **Corner reliefs** (dog-bones) move
  the end mill diagonally into each corner until its edge reaches the corner
  point – otherwise round corners with the tool radius remain and a square
  board does not fit.
* Own values for the end mill (3 mm by default), depth (1 mm, less than the
  board thickness so the board comes out for turning over), depth per pass,
  overlap and feeds. The preview shows the pocket with the board in it.

The order of work with a pocket:

```
01_board_front.ngc       top side
02_board_outline.ngc     cut the outline, top side up
- take off the board and the rest of the blank, Z0 on the spoilboard; X0/Y0 may be set anew
03_board_pocket.ngc      mill the pocket
- turn the board over, into the pocket, pushed into the lower-left corner; Z0 on the copper
04_board_back.ngc        bottom side
…
```

Without **Cut board outline** (blank already at its final size) the order
starts with the pocket.

The outline goes as far into the spoilboard as its cut depth exceeds the
board thickness. With the defaults (−2.5 mm on a 1.6 mm board) that is
0.9 mm. If the pocket is milled at the same place (X0/Y0 kept), that groove
is right where its walls will be, and a 1 mm deep pocket keeps hardly any
wall. The log points this out (with the thickness from the board). Remedy:
set X0/Y0 for the pocket anew, beside the groove, cut the outline only just
through the board (e.g. −1.8 mm) or make the pocket deeper.

### Tiling

Several copies of the board on one blank: tab **Tiling**, **Columns** (side
by side, X) and **Rows** (one above the other, Y); command line
`--tiles 3x2`. One column and one row means no tiling.

* Copy 1 stays where the board is, its lower-left corner on X0/Y0 (tiling
  implies **Board corner at X0/Y0**). The others follow to the right and to
  the top, the outline rectangle plus the **Gap between the boards** apart
  (5 mm edge to edge by default; `--tile-gap`).
* **Which files:** without double-sided machining every file – copper,
  solder mask, holes and outline. A bottom side is mirrored about the centre
  line of the whole panel: turn the panel over, not each board. With
  **Double-sided machining** only what is milled on the blank: top side,
  outline and – without solder mask openings – the holes. After the outline
  the boards come off one by one; bottom side, solder mask, the holes drilled
  after the mask and the pocket are for one board and run once per board.
  The order of work says so. Without **Cut board outline** (a blank of the
  final size) double-sided machining does not tile.
* The plugin repeats the moves in the finished G-code itself. pcb2gcode's
  own `tile-x`/`tile-y` place the copies one bounding box apart, and that box
  differs between the copper, solder mask and NPTH runs; nor can the gap be
  chosen. All copies are milled with one tool before the next tool change,
  so a file has no more tool changes than before. The copies go row by row,
  every other row backwards; between two copies the tool goes up to the safe
  height. A tiled file starts with a line like
  `( kicad-pcb2gcode tiles: 6 boards, 3 x 2, 45 x 35 mm apart )`, and every
  copy with a comment.
* The gap must be at least the outline cutter diameter, otherwise the outline
  would cut into the neighbouring board and the job stops. Below twice the
  diameter the grooves of neighbouring boards run into each other and can cut
  through the holding tabs; the log points this out.
* The preview shows the copies on the blank (**Tiling**), with the groove of
  the outline cutter around each.

<img src="docs/images/dialog-tiles-en.png" width="60%" alt="Tiling tab with the double-sided order of work in the log">

Double-sided with tiling:

```
- Blank larger than the panel of 6 boards (3 x 2, 130.00 x 65.00 mm) on the machine, ...
01_board_front.ngc       top side - 6 boards
02_board_outline.ngc     cut the outline, top side up - 6 boards
- Take off the boards and the rest of the blank. From now on X0/Y0 = lower-left corner of the frame.
- From here on every file is for one board: run it for each of the 6 boards in turn.
03_board_back.ngc        bottom side
…
06_board_drill.ngc       drill - after the solder mask
```

### Solder mask

With **Mill solder mask openings** (default) the plugin also exports `F.Mask`
and `B.Mask` and runs pcb2gcode a second time with `invert-gerbers`: instead
of milling around the shapes it mills inside them – for a mask layer those are
exactly the openings over the pads. The workflow: mill the copper, apply and
cure a UV solder mask, put the board back on the machine, mill the
`*_mask_*.ngc` files to free the pads and drill the holes last, so no lacquer
runs into them.

<img src="docs/images/dialog-solder-mask-en.png" width="60%" alt="Solder mask tab">

The run has its own tool, depth and feeds (tab **Solder mask**); origin, flip
axis and G-code dialect are the same as for the copper. The defaults (0.1 mm
tool, 0.03 mm deep, cleared 2 mm inward from each edge) are only a starting
point – the depth must go through the lacquer but not through the copper, so
try it on a scrap piece. With double-sided machining the order of work
includes the mask steps.

### Boards with more than two copper layers

Isolation milling can only make the top and bottom side. Before exporting,
the plugin checks the layer stack:

* inner layers that carry tracks or zones stop the job with a message. Tick
  **Mill outer layers only** (General tab) to mill `F.Cu`/`B.Cu` anyway; the
  connections on the inner layers will then be missing;
* empty inner layers only give a note in the log;
* blind, buried and micro vias always stop the job, since they cannot be
  made by drilling.

## Settings files

* Per board: `<board>.pcb2gcode.json` next to the board, written on every run.
* Defaults for new boards and the pcb2gcode path: **Save as default** writes
  `config.json` in `%APPDATA%\kicad-pcb2gcode` (Windows),
  `~/Library/Application Support/kicad-pcb2gcode` (macOS) or
  `~/.config/kicad-pcb2gcode` (Linux).

## Command line

The same pipeline runs without KiCad on a saved board:

```
cd kicad-pcb2gcode/plugin
python -m kicad_pcb2gcode path/to/board.kicad_pcb [--sides back] [--no-outline] [--gui]
python -m kicad_pcb2gcode path/to/board.kicad_pcb --pocket   # double-sided machining with a pocket in the spoilboard
python -m kicad_pcb2gcode path/to/board.kicad_pcb --tiles 3x2 --tile-gap 5   # 6 copies on one blank
```

`python -m kicad_pcb2gcode --help` lists all options.

## Troubleshooting

* **No toolbar button** – check that the API is enabled and that
  `plugins/kicad-pcb2gcode/plugin.json` exists. On Linux, KiCad 9.0.x
  sometimes fails to create the plugin environment; try
  **Preferences → Plugins → Recreate Plugin Environment** and make sure
  `python3 -m venv` works on your system.
* **"pcb2gcode not found"** – the plugin also asks a login shell, so PATH
  additions from `~/.bashrc`/`~/.profile` count; otherwise set the program
  path in the **General** tab (`command -v pcb2gcode` shows it). With KiCad
  as a **Flatpak** the plugin runs in a sandbox and starts pcb2gcode on the
  host via `flatpak-spawn --host`, which needs one permission:
  `flatpak override --user --talk-name=org.freedesktop.Flatpak org.kicad.KiCad`
  (then restart KiCad).
* **Nothing happens / no window** – without wxPython the plugin runs with the
  saved settings and writes `gcode/kicad-pcb2gcode.log`. Install wxPython
  (Linux: `python3-wxgtk4.0`).
* **pcb2gcode takes long** – the log shows how long each run took. With
  copper pours, the isolation width is the main lever: every extra pass is a
  geometry operation on the whole pour, but the pour leaves gaps of only the
  zone clearance, so a wider isolation mills hardly more. With 1 mm zone
  clearance, 0.5–1 mm instead of 2 mm cut the copper run on a test board from
  53 s to 17–40 s with nearly the same milling; the log points this out. The
  solder mask run turns off pcb2gcode's path joining (`eulerian-paths`), which
  saves nothing for the rings there but took most of its time (87 s → 17 s on
  the same board).
* **pcb2gcode rejects an option** – your pcb2gcode is older than 2.5. Update
  it, or untick the option (e.g. *No M6*) in the **Machine** tab: switched-off
  options are not written at all.

## Development

```
python -m pip install pytest
python -m pytest            # unit tests and an end-to-end run with fake tools
python scripts/install.py --link   # symlink the working copy into KiCad
python scripts/package.py          # build the release zip
python scripts/render_previews.py  # redraw the dialog previews (needs Chrome and Pillow)
python scripts/flip_frame_svg.py   # redraw the double-sided sketch
```

The code lives in `plugin/kicad_pcb2gcode/`: `settings` (model and JSON),
`millproject` (pcb2gcode configuration), `export` (kicad-cli commands),
`job` (pipeline), `pocket` (pocket in the spoilboard), `tiling` (copies of the
board on one blank), `kicad_bridge` (IPC API),
`gui` (wxPython window), `single_instance` (one window per board),
`vector` (preview paths prepared for fast redrawing).

## License

GPL-3.0-or-later, see [LICENSE](LICENSE).
