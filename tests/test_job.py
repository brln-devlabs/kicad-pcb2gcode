"""End-to-end pipeline test with fake kicad-cli and pcb2gcode executables."""

import os
import stat
import sys

import pytest

from kicad_pcb2gcode.app import BoardContext, generate
from kicad_pcb2gcode.job import JobError, JobRequest, basename_for, run_job, single_setup_order
from kicad_pcb2gcode.settings import AppConfig, Settings, board_settings_path

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="fake tools are POSIX scripts")

FAKES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fakes")


def fake(name):
    path = os.path.join(FAKES, name)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@pytest.fixture
def board(tmp_path):
    path = tmp_path / "proj" / "my board.kicad_pcb"
    path.parent.mkdir()
    path.write_text("(kicad_pcb)")
    return str(path)


def request(board, settings=None):
    return JobRequest(
        board_file=board,
        board_name="my board",
        output_dir=os.path.join(os.path.dirname(board), "gcode"),
        kicad_cli=fake("kicad-cli"),
        pcb2gcode=fake("pcb2gcode"),
        settings=settings or Settings(),
    )


def test_auto_sides_mill_the_side_with_traces(board):
    log = []
    result = run_job(request(board), log.append)
    assert result.sides == "back"
    assert result.inputs.back == "cam/back.gbr"
    assert result.inputs.front is None
    # numbered in the order of work: copper, solder mask, holes after the mask, outline last
    assert [os.path.basename(f) for f in result.files] == [
        "01_my_board_back.ngc", "02_my_board_mask_back.ngc", "03_my_board_mask_front.ngc",
        "04_my_board_drill.ngc", "05_my_board_outline.ngc"]
    millproject = open(result.millproject_path).read()
    assert "back=cam/back.gbr" in millproject
    assert "drill=cam/drill.drl" in millproject
    assert any("Processing back" in line for line in log)


def test_explicit_both_sides(board):
    s = Settings()
    s.general.sides = "both"
    result = run_job(request(board, s), lambda line: None)
    assert result.inputs.front and result.inputs.back


def test_skip_drill_and_outline(board):
    s = Settings()
    s.general.export_drill = False
    s.general.export_outline = False
    result = run_job(request(board, s), lambda line: None)
    assert [os.path.basename(f) for f in result.files] == [
        "01_my_board_back.ngc", "02_my_board_mask_back.ngc", "03_my_board_mask_front.ngc"]


def test_stale_gcode_is_removed(board):
    out = os.path.join(os.path.dirname(board), "gcode")
    os.makedirs(out)
    open(os.path.join(out, "old_front.ngc"), "w").close()
    result = run_job(request(board), lambda line: None)
    assert "old_front.ngc" not in [os.path.basename(f) for f in result.files]


def test_a_second_run_numbers_the_files_once(board):
    first = [os.path.basename(f) for f in run_job(request(board), lambda line: None).files]
    s = Settings()
    s.general.file_extension = "nc"
    second = run_job(request(board, s), lambda line: None)
    assert [os.path.basename(f) for f in second.files] == [name[:-4] + ".nc" for name in first]
    assert sorted(os.listdir(second.output_dir)) == sorted(
        [os.path.basename(f) for f in second.files] + ["cam", "millproject", "millproject_mask", "preview"])


def test_order_without_double_sided_machining():
    # copper, solder mask (the side milled last first), holes after the mask, outline last
    assert single_setup_order({"front", "back", "mask_front", "mask_back", "drill", "npth_drill", "outline"}) == [
        "front", "back", "mask_back", "mask_front", "drill", "npth_drill", "outline"]
    assert single_setup_order({"front", "mask_front", "mask_back", "drill", "outline"}) == [
        "front", "mask_front", "mask_back", "drill", "outline"]
    assert single_setup_order({"back", "drill", "milldrill", "outline"}) == ["back", "drill", "milldrill", "outline"]


def test_gerbers_fallback(board, monkeypatch):
    monkeypatch.setenv("FAKE_NO_SINGLE_GERBER", "1")
    result = run_job(request(board), lambda line: None)
    assert result.sides == "back"
    assert os.path.isfile(os.path.join(result.output_dir, "cam", "back.gbr"))


def test_exports_use_the_drill_origin_by_default(board, tmp_path, monkeypatch):
    calls = tmp_path / "calls.txt"
    monkeypatch.setenv("FAKE_CLI_LOG", str(calls))
    run_job(request(board), lambda line: None)
    lines = calls.read_text().splitlines()
    gerbers = [line for line in lines if line.startswith("pcb export gerber ")]
    assert gerbers and all("--use-drill-file-origin" in line for line in gerbers)
    assert any("--drill-origin plot" in line for line in lines)


def test_drill_origin_can_be_switched_off(board, tmp_path, monkeypatch):
    calls = tmp_path / "calls.txt"
    monkeypatch.setenv("FAKE_CLI_LOG", str(calls))
    s = Settings()
    s.general.use_aux_origin = False
    run_job(request(board, s), lambda line: None)
    text = calls.read_text()
    assert "--use-drill-file-origin" not in text
    assert "--drill-origin absolute" in text


def test_pcb2gcode_failure_is_reported(board, monkeypatch):
    monkeypatch.setenv("FAKE_PCB2GCODE_FAIL", "1")
    log = []
    with pytest.raises(JobError) as err:
        run_job(request(board), log.append)
    assert "exit code 3" in str(err.value)
    assert any("simulated failure" in line for line in log)


def test_invalid_settings_stop_before_pcb2gcode(board):
    s = Settings()
    s.isolation.zwork = 0.5
    with pytest.raises(JobError) as err:
        run_job(request(board, s), lambda line: None)
    assert "below zero" in str(err.value)
    assert not os.path.exists(os.path.join(os.path.dirname(board), "gcode", "millproject"))


def test_missing_programs(board):
    req = request(board)
    req.pcb2gcode = ""
    with pytest.raises(JobError, match="pcb2gcode not found"):
        run_job(req, lambda line: None)


FOUR_LAYERS = '(kicad_pcb (layers (0 "F.Cu" signal) (4 "In1.Cu" signal) (6 "In2.Cu" signal) (2 "B.Cu" signal)) (setup)'


def test_inner_layers_with_copper_stop_the_job(board):
    with open(board, "w") as fh:
        fh.write(FOUR_LAYERS + " INNER_TRACES)")
    with pytest.raises(JobError) as err:
        run_job(request(board), lambda line: None)
    assert "4 copper layers" in str(err.value)
    assert "In1.Cu, In2.Cu" in str(err.value)
    assert "Mill outer layers only" in str(err.value)


def test_inner_layers_can_be_ignored_on_purpose(board):
    with open(board, "w") as fh:
        fh.write(FOUR_LAYERS + " INNER_TRACES)")
    s = Settings()
    s.general.outer_layers_only = True
    log = []
    result = run_job(request(board, s), log.append)
    assert result.files
    assert any("ignoring copper on In1.Cu, In2.Cu" in line for line in log)


def test_empty_inner_layers_only_give_a_note(board):
    with open(board, "w") as fh:
        fh.write(FOUR_LAYERS + ")")
    log = []
    assert run_job(request(board), log.append).files
    assert any("inner layers are empty" in line for line in log)


def test_blind_vias_stop_the_job(board):
    with open(board, "w") as fh:
        fh.write(FOUR_LAYERS + ' (via blind (at 0 0) (layers "F.Cu" "In1.Cu")))')
    s = Settings()
    s.general.outer_layers_only = True  # the override does not cover vias
    with pytest.raises(JobError, match="blind/buried vias"):
        run_job(request(board, s), lambda line: None)


def test_layer_pair_drill_files_stop_the_job(board):
    with open(board, "w") as fh:
        fh.write("(kicad_pcb LAYERPAIR_DRILL)")
    with pytest.raises(JobError) as err:
        run_job(request(board), lambda line: None)
    assert "my board-F_Cu-In1_Cu.drl" in str(err.value)


def test_basename_is_filesystem_safe(board):
    s = Settings()
    s.general.basename = "a/b c?"
    assert basename_for(request(board, s)) == "a_b_c"
    assert basename_for(request(board)) == "my_board"


def test_generate_saves_board_settings(board):
    ctx = BoardContext(board_path=board, kicad_cli=fake("kicad-cli"))
    cfg = AppConfig(pcb2gcode_path=fake("pcb2gcode"))
    s = Settings()
    s.isolation.zwork = -0.1
    result = generate(ctx, s, cfg, lambda line: None)
    assert result.files
    assert os.path.isfile(board_settings_path(board))


class FakeSession:
    def __init__(self, ok):
        self.ok = ok
        self.targets = []

    def save_copy(self, target):
        self.targets.append(target)
        if self.ok:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "w") as fh:
                fh.write("(kicad_pcb)")
        return self.ok


def test_open_board_copy_is_exported(board):
    session = FakeSession(ok=True)
    ctx = BoardContext(board_path=board, kicad_cli=fake("kicad-cli"), session=session)
    log = []
    target = ctx.board_to_export(Settings(), log.append)
    assert target == session.targets[0]
    assert target.endswith(os.path.join("gcode", "cam", "my board.kicad_pcb"))


def test_falls_back_to_saved_board(board):
    ctx = BoardContext(board_path=board, kicad_cli=fake("kicad-cli"), session=FakeSession(ok=False))
    log = []
    assert ctx.board_to_export(Settings(), log.append) == board
    assert any("Save first" in line for line in log)


def test_unsaved_changes_can_be_switched_off(board):
    session = FakeSession(ok=True)
    s = Settings()
    s.general.include_unsaved = False
    ctx = BoardContext(board_path=board, session=session)
    assert ctx.board_to_export(s, lambda line: None) == board
    assert session.targets == []


def frame_order(result):
    """The lines of STEPS.txt after the heading: numbered files and, marked
    with "- ", what to do in between."""
    steps = open(os.path.join(result.output_dir, "STEPS.txt")).read().splitlines()
    assert all(line.startswith("  ") for line in steps[1:])
    return [line[2:] for line in steps[1:]]


def test_double_sided(board):
    s = Settings()
    s.general.double_sided = True
    s.general.sides = "both"
    log = []
    result = run_job(request(board, s), log.append)
    # numbered in the order of work; with solder mask openings the holes come last
    assert [os.path.basename(f) for f in result.files] == [
        "01_my_board_front.ngc", "02_my_board_outline.ngc", "03_my_board_back.ngc",
        "04_my_board_mask_back.ngc", "05_my_board_mask_front.ngc", "06_my_board_drill.ngc"]
    millproject = open(result.millproject_path).read()
    assert "outline=cam/outline.gbr" in millproject
    assert "cut-side=front" in millproject  # cut out of the blank, top side up
    assert "drill-side=front" in millproject
    assert "x-offset=0" in millproject and "mirror-axis=5" in millproject  # fake outline 10 x 10 mm
    steps = open(os.path.join(result.output_dir, "STEPS.txt")).read().splitlines()
    assert steps[0] == "Double-sided - order of work:"
    order = frame_order(result)
    assert order[0].startswith("- Blank larger than the board (10.00 x 10.00 mm) on the machine, top side up")
    assert order[1] == "01_my_board_front.ngc  (top side)"
    assert order[2] == "02_my_board_outline.ngc  (cut the outline, top side up)"
    assert order[3].startswith("- Take off the board and the rest of the blank. From now on X0/Y0 = lower-left "
                               "corner of the frame")
    assert order[4].startswith("- Turn the board over left/right") and "into the frame, bottom side up" in order[4]
    assert "Set Z0 on the copper" in order[4]
    assert order[5] == "03_my_board_back.ngc  (bottom side)"
    assert order[6].startswith("- Apply and cure the solder mask") and "(bottom side up)" in order[6]
    assert order[7] == "04_my_board_mask_back.ngc  (solder mask bottom)"
    assert order[8].startswith("- Turn the board over left/right")
    assert order[9] == "05_my_board_mask_front.ngc  (solder mask top)"
    assert order[10] == "06_my_board_drill.ngc  (drill - after the solder mask)"
    assert len(order) == 11
    assert any("Board outline: 10.000 x 10.000 mm" in line for line in log)
    assert any("outline is cut from the top, out of the blank" in line for line in log)


def test_double_sided_without_solder_mask_drills_before_the_outline(board):
    s = Settings()
    s.general.double_sided = True
    s.general.sides = "both"
    s.mask.enabled = False
    result = run_job(request(board, s), lambda line: None)
    order = [line for line in frame_order(result) if not line.startswith("- ")]
    assert order == ["01_my_board_front.ngc  (top side)", "02_my_board_drill.ngc  (drill)",
                     "03_my_board_outline.ngc  (cut the outline, top side up)", "04_my_board_back.ngc  (bottom side)"]
    assert frame_order(result)[5].startswith("- Turn the board over left/right") and "into the frame" in \
        frame_order(result)[5]


def test_old_flip_frame_setting_is_read():
    s = Settings.from_dict({"general": {"frame_mode": True}})
    assert s.general.double_sided
    assert not Settings.from_dict({"general": {"frame_mode": True, "double_sided": False}}).general.double_sided


def test_double_sided_outline_is_cut_from_the_top(board):
    s = Settings()
    s.general.double_sided = True
    s.general.sides = "both"
    s.outline.cut_side = "back"  # ignored for double-sided machining
    s.mask.enabled = False
    result = run_job(request(board, s), lambda line: None)
    assert "cut-side=front" in open(result.millproject_path).read()


def test_double_sided_without_outline_cut(board):
    s = Settings()
    s.general.double_sided = True
    s.general.sides = "both"
    s.general.export_outline = False
    result = run_job(request(board, s), lambda line: None)
    millproject = open(result.millproject_path).read()
    assert "outline=" not in millproject and "x-offset=" in millproject
    assert not any(f.endswith("_outline.ngc") for f in result.files)
    order = frame_order(result)
    assert order[0] == "- Blank 10.00 x 10.00 mm in the frame, origin X0/Y0 = lower-left corner of the frame."
    assert order[1] == "01_my_board_front.ngc  (top side)" and order[2].startswith("- Turn the board over")
    assert order[3] == "02_my_board_back.ngc  (bottom side)"
    assert order[-1] == "05_my_board_drill.ngc  (drill - after the solder mask)"


def test_outline_defines_origin_even_when_not_cut(board):
    s = Settings()
    s.general.export_outline = False
    result = run_job(request(board, s), lambda line: None)
    millproject = open(result.millproject_path).read()
    assert "x-offset=" in millproject and "outline=" not in millproject


def read_options(path):
    opts = {}
    for line in open(path):
        line = line.strip()
        if line and not line.startswith("#"):
            key, value = line.split("=", 1)
            opts[key] = value
    return opts


def test_solder_mask_run(board):
    result = run_job(request(board), lambda line: None)
    copper = read_options(result.millproject_path)
    mask = read_options(os.path.join(result.output_dir, "millproject_mask"))
    assert mask["invert-gerbers"] == "true"
    assert mask["eulerian-paths"] == "false"  # no gain for the rings, but most of the run time
    assert mask["front"] == "cam/mask_front.gbr" and mask["back"] == "cam/mask_back.gbr"
    assert mask["basename"] == "my_board_mask"
    assert mask["zwork"] == "-0.03" and mask["mill-diameters"] == "0.1"
    assert "offset" not in mask and "voronoi" not in mask
    for key in ("drill", "outline", "zdrill", "zcut"):
        assert key not in mask
    for key in ("x-offset", "y-offset", "mirror-axis", "zsafe", "nog64", "nom6"):  # same placement and dialect
        assert mask[key] == copper[key], key
    assert "invert-gerbers" not in copper and "eulerian-paths" not in copper


def test_solder_mask_can_be_switched_off(board):
    s = Settings()
    s.mask.enabled = False
    result = run_job(request(board, s), lambda line: None)
    assert not any("mask" in os.path.basename(f) for f in result.files)
    assert not os.path.exists(os.path.join(result.output_dir, "millproject_mask"))


def test_mask_without_openings_is_skipped(board):
    with open(board, "w") as fh:
        fh.write("(kicad_pcb NO_MASK_OPENINGS)")
    log = []
    result = run_job(request(board), log.append)
    assert result.mask_inputs is None
    assert any("F.Mask has no openings" in line for line in log)


def test_invalid_mask_settings_are_reported_as_such(board):
    s = Settings()
    s.mask.zwork = 0.1
    with pytest.raises(JobError, match="Solder mask: Milling depth must be below zero"):
        run_job(request(board, s), lambda line: None)


class OriginSession:
    def __init__(self, answer):
        self.answer = answer

    def drill_origin_set(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer

    def save_copy(self, target):
        return False


def test_drill_origin_from_kicad_or_board_file(board):
    ctx = BoardContext(board_path=board)
    assert ctx.drill_origin_set() is False  # board file without aux_axis_origin
    with open(board, "w") as fh:
        fh.write("(kicad_pcb (setup (aux_axis_origin 50 60)))")
    assert ctx.drill_origin_set() is True
    # the running KiCad wins over the saved file (unsaved changes) ...
    assert BoardContext(board_path=board, session=OriginSession(False)).drill_origin_set() is False
    # ... unless the API cannot answer
    assert BoardContext(board_path=board, session=OriginSession(None)).drill_origin_set() is True
    assert BoardContext(board_path=board, session=OriginSession(RuntimeError())).drill_origin_set() is True
    assert BoardContext(board_path=board + ".missing").drill_origin_set() is None


def test_unset_drill_origin_is_noted_in_the_log(board):
    ctx = BoardContext(board_path=board, kicad_cli=fake("kicad-cli"))
    cfg = AppConfig(pcb2gcode_path=fake("pcb2gcode"))
    log = []
    generate(ctx, Settings(), cfg, log.append)
    assert any("drill/place file origin is not set" in line for line in log)
    assert not any("sheet corner" in line for line in log)  # irrelevant with the board corner at X0/Y0
    s = Settings()
    s.general.use_aux_origin = True
    s.general.zero_start = False
    log = []
    generate(ctx, s, cfg, log.append)
    assert any("measured from the sheet corner" in line for line in log)


def run_with_holes(board, mode):
    s = Settings()
    s.drill.holes = mode
    s.mask.enabled = False
    return run_job(request(board, s), lambda line: None)


def test_holes_merged_is_the_default(board):
    result = run_with_holes(board, "merged")
    assert result.inputs.drill == "cam/drill.drl" and result.npth_inputs is None
    assert Settings().drill.holes == "merged"


def test_holes_separate(board):
    result = run_with_holes(board, "separate")
    assert [os.path.basename(f) for f in result.files] == [
        "01_my_board_back.ngc", "02_my_board_drill.ngc", "03_my_board_npth_drill.ngc", "04_my_board_outline.ngc"]
    main = read_options(result.millproject_path)
    npth = read_options(os.path.join(result.output_dir, "millproject_npth"))
    assert main["drill"] == "cam/drill_pth.drl"
    assert npth["drill"] == "cam/drill_npth.drl" and npth["basename"] == "my_board_npth"
    for key in ("front", "back", "outline"):
        assert key not in npth
    for key in ("x-offset", "y-offset", "mirror-axis", "zdrill", "drill-feed"):  # same placement and tool
        assert npth[key] == main[key], key


def test_holes_pth_or_npth_only(board):
    pth = run_with_holes(board, "pth")
    assert pth.inputs.drill == "cam/drill_pth.drl" and pth.npth_inputs is None
    npth = run_with_holes(board, "npth")
    assert npth.inputs.drill == "cam/drill_npth.drl"
    assert not os.path.exists(os.path.join(npth.output_dir, "millproject_npth"))


def test_separate_without_npth_holes(board):
    with open(board, "w") as fh:
        fh.write("(kicad_pcb NO_NPTH)")
    result = run_with_holes(board, "separate")
    assert result.npth_inputs is None
    assert not any("npth" in os.path.basename(f) for f in result.files)


def test_double_sided_with_separate_holes(board):
    s = Settings()
    s.general.double_sided = True
    s.general.sides = "both"
    s.drill.holes = "separate"
    s.mask.enabled = False
    result = run_job(request(board, s), lambda line: None)
    files = [line.split("  ")[0] for line in frame_order(result) if not line.startswith("- ")]
    assert files == ["01_my_board_front.ngc", "02_my_board_drill.ngc", "03_my_board_npth_drill.ngc",
                     "04_my_board_outline.ngc", "05_my_board_back.ngc"]
    steps = open(os.path.join(result.output_dir, "STEPS.txt")).read()
    assert "02_my_board_drill.ngc  (drill PTH)" in steps and "03_my_board_npth_drill.ngc  (drill NPTH)" in steps
    npth = read_options(os.path.join(result.output_dir, "millproject_npth"))
    assert npth["drill-side"] == "front"


def test_first_pause_is_kept_by_default(board):
    result = run_job(request(board), lambda line: None)
    text = open(result.files[0]).read()
    assert text.count("M0      (Temporary machine stop.)") == 2


def test_first_pause_can_be_removed(board):
    s = Settings()
    s.machine.skip_first_pause = True
    log = []
    result = run_job(request(board, s), log.append)
    for path in result.files:
        text = open(path).read()
        assert text.count("M0      (Temporary machine stop.)") == 1, path  # the later tool change keeps its pause
        assert "(M0 removed by kicad-pcb2gcode" in text
        assert text.index("(M0 removed") < text.index("T2")
        assert "M3 ( Spindle on clockwise. )" in text and "M5      (Spindle stop.)" in text
    assert any("Removed the pause at the start of {} file(s)".format(len(result.files)) in line for line in log)


def test_remove_first_pause_details(tmp_path):
    from kicad_pcb2gcode.job import remove_first_pause

    path = tmp_path / "a.ngc"
    path.write_bytes(b"(M0 in a comment does not count)\r\nM03 S1000\r\nM05\r\nM00 ; pause\r\nM0\r\n")
    assert remove_first_pause(str(path))
    lines = path.read_bytes().split(b"\r\n")
    assert lines[0] == b"(M0 in a comment does not count)"
    assert lines[1] == b"M03 S1000" and lines[2] == b"M05"
    assert lines[3].startswith(b"(M0 removed")
    assert lines[4] == b"M0"
    empty = tmp_path / "b.ngc"
    empty.write_text("G21\nM2\n")
    assert not remove_first_pause(str(empty))


def test_file_extension(board):
    s = Settings()
    s.general.file_extension = "nc"
    result = run_job(request(board, s), lambda line: None)
    assert result.files and all(f.endswith(".nc") for f in result.files)
    assert not [f for f in os.listdir(result.output_dir) if f.endswith(".ngc")]


def test_switching_extension_removes_old_files_of_this_board_only(board):
    out = os.path.join(os.path.dirname(board), "gcode")
    os.makedirs(out)
    for name in ("my_board_back.gcode", "my_board_drill.tap", "03_my_board_drill.nc", "notes.txt",
                 "other_board_back.nc", "01_other_board_back.nc"):
        open(os.path.join(out, name), "w").close()
    s = Settings()
    s.general.file_extension = "txt"
    result = run_job(request(board, s), lambda line: None)
    left = set(os.listdir(out))
    assert not {"my_board_back.gcode", "my_board_drill.tap", "03_my_board_drill.nc"} & left
    assert {"notes.txt", "other_board_back.nc", "01_other_board_back.nc"} <= left
    assert "01_my_board_back.txt" in left and os.path.join(out, "01_my_board_back.txt") in result.files


def test_double_sided_steps_use_the_chosen_extension(board):
    s = Settings()
    s.general.double_sided = True
    s.general.sides = "both"
    s.general.file_extension = "gcode"
    s.mask.enabled = False
    result = run_job(request(board, s), lambda line: None)
    steps = open(os.path.join(result.output_dir, "STEPS.txt")).read()
    assert "01_my_board_front.gcode  (top side)" in steps and "04_my_board_back.gcode  (bottom side)" in steps


def test_unknown_extension_falls_back():
    s = Settings.from_dict({"general": {"file_extension": ".EXE"}})
    assert s.general.file_extension == "ngc"
    assert Settings.from_dict({"general": {"file_extension": ".NC"}}).general.file_extension == "nc"


def test_previews_after_a_run(board, monkeypatch):
    from kicad_pcb2gcode.preview import list_previews

    monkeypatch.setenv("FAKE_CONTENTIONS", "1")
    result = run_job(request(board), lambda line: None)
    labels = [label for label, _ in list_previews(result.output_dir)]
    assert labels[0].startswith("⚠")  # clearance problem first
    assert "Bottom side (B.Cu)" in labels and "Drill" in labels and "Outline" in labels
    assert "Solder mask top" in labels and "Solder mask bottom" in labels
    assert not [f for f in os.listdir(result.output_dir) if f.endswith(".svg")]


def test_log_shows_how_long_pcb2gcode_took(board):
    log = []
    run_job(request(board), log.append)
    assert any(line.startswith("  (pcb2gcode took ") for line in log)


def test_isolation_hint_for_copper_pours(tmp_path):
    from kicad_pcb2gcode.job import isolation_hint

    board = tmp_path / "b.kicad_pcb"
    board.write_text('(kicad_pcb (zone (net 1) (net_name "GND") (layer "B.Cu") (connect_pads (clearance 1))\n'
                     '  (polygon (pts (xy 0 0) (xy 1 0) (xy 1 1)))))\n')
    s = Settings()
    s.isolation.isolation_width = 2.0
    req = request(str(board), s)
    log = []
    isolation_hint(req, "both", log.append)
    assert len(log) == 1 and "copper pours on B.Cu leave gaps of 1 mm" in log[0]
    assert "isolation width of 2 mm" in log[0] and "0.5 to 1 mm" in log[0]
    log.clear()
    isolation_hint(req, "front", log.append)  # no pour on the milled side
    s.isolation.isolation_width = 1.0
    isolation_hint(request(str(board), s), "both", log.append)  # narrow enough
    assert log == []


def test_start_move_goes_up_then_to_the_origin_first(board):
    result = run_job(request(board), lambda line: None)
    for path in result.files:
        lines = [l.split("(")[0].strip() for l in open(path) if l.split("(")[0].strip()]
        start = lines.index("G53 G0 Z-60")
        assert lines[start + 1] == "G0 X0 Y0"
        before = lines[:start]
        assert "G21" in before and "G90" in before  # units and absolute mode are set
        assert not any(l.startswith(("G0", "G1", "X", "Y", "Z")) for l in before)  # no move before it
        assert lines.count("G53 G0 Z-60") == 1


def test_start_move_can_be_switched_off(board):
    s = Settings()
    s.machine.start_at_origin = False
    result = run_job(request(board, s), lambda line: None)
    assert not any("G53" in open(path).read() for path in result.files)


def test_add_start_move_details(tmp_path):
    from kicad_pcb2gcode.job import add_start_move

    path = tmp_path / "a.ngc"
    path.write_text("( header )\r\nG21\r\nG90 (abs)\r\nG00 Z10\r\n", newline="")
    assert add_start_move(str(path), -2.5)
    text = path.read_bytes().decode()
    assert text.startswith("( header )\r\nG21\r\nG90 (abs)\r\nG53 G0 Z-2.5 (kicad-pcb2gcode start: up in machine coordinates)\r\n")
    assert "\r\nG0 X0 Y0 (to the origin)\r\nG00 Z10\r\n" in text
    assert not add_start_move(str(path), -2.5)  # only once
    other = tmp_path / "b.ngc"
    other.write_text("G00 Z10\nG90\n")
    assert add_start_move(str(other), -5)  # no G90 before the first move: in front of it
    assert other.read_text().splitlines()[:3] == ["G53 G0 Z-5 (kicad-pcb2gcode start: up in machine coordinates)",
                                                  "G0 X0 Y0 (to the origin)", "G00 Z10"]


def test_double_sided_with_pocket_in_the_spoilboard(board):
    s = Settings()
    s.general.double_sided = True
    s.general.sides = "both"
    s.pocket.enabled = True
    log = []
    result = run_job(request(board, s), log.append)
    assert [os.path.basename(f) for f in result.files] == [
        "01_my_board_front.ngc", "02_my_board_outline.ngc", "03_my_board_pocket.ngc", "04_my_board_back.ngc",
        "05_my_board_mask_back.ngc", "06_my_board_mask_front.ngc", "07_my_board_drill.ngc"]
    order = frame_order(result)
    assert order[0].startswith("- Blank larger than the board")
    assert order[1] == "01_my_board_front.ngc  (top side)"
    assert order[2] == "02_my_board_outline.ngc  (cut the outline, top side up)"
    assert order[3].startswith("- Take off the board") and "Z0 on the surface of the spoilboard" in order[3]
    assert "X0/Y0 may be set anew, at the lower-left corner of the pocket" in order[3]
    assert order[4] == "03_my_board_pocket.ngc  (mill the pocket into the spoilboard, 10.10 x 10.10 mm, 1 mm deep)"
    assert order[5].startswith("- Turn the board over left/right") and "into the pocket, bottom side up, pushed " \
        "into the lower-left corner. Set Z0 on the copper." in order[5]
    assert order[6] == "04_my_board_back.ngc  (bottom side)"
    assert order[7].startswith("- Apply and cure the solder mask, put the board back into the pocket (bottom side up)")
    assert order[8].startswith("05_my_board_mask_back.ngc")
    assert order[9].startswith("- Turn the board over left/right") and "push it into the lower-left corner again" in order[9]
    assert order[10].startswith("06_my_board_mask_front.ngc")
    assert order[11] == "07_my_board_drill.ngc  (drill - after the solder mask)"
    assert len(order) == 12
    assert any("Pocket in the spoilboard: 10.10 x 10.10 mm, 1 mm deep" in line for line in log)
    text = open(os.path.join(result.output_dir, "03_my_board_pocket.ngc")).read()
    assert "SURFACE OF THE SPOILBOARD" in text
    code = [line.split("(")[0].strip() for line in text.splitlines()]
    assert code[code.index("G90") + 1:code.index("G90") + 3] == ["G53 G0 Z-60", "G0 X0 Y0"]  # start move added
    from kicad_pcb2gcode.preview import list_previews
    assert "Pocket in the spoilboard" in [label for label, _ in list_previews(result.output_dir)]


def test_pocket_only_for_double_sided_machining(board):
    s = Settings()
    s.pocket.enabled = True
    result = run_job(request(board, s), lambda line: None)
    assert not any("pocket" in os.path.basename(f) for f in result.files)


def test_pocket_for_a_blank_of_the_final_size(board):
    s = Settings()
    s.general.double_sided = True
    s.general.export_outline = False
    s.mask.enabled = False
    s.pocket.enabled = True
    result = run_job(request(board, s), lambda line: None)
    order = frame_order(result)
    assert order[0].startswith("01_my_board_pocket.ngc  (mill the pocket into the spoilboard")
    assert "Z0 on the surface of the spoilboard, X0/Y0 = lower-left corner of the pocket" in order[0]
    assert order[1].startswith("- Put the blank (10.00 x 10.00 mm) into the pocket")
    assert order[2].startswith("02_my_board_drill.ngc") and order[4].startswith("03_my_board_back.ngc")
    assert len(order) == 5


def test_pocket_follows_extension_and_pause_settings(board):
    s = Settings()
    s.general.double_sided = True
    s.pocket.enabled = True
    s.general.file_extension = "nc"
    s.machine.skip_first_pause = True
    result = run_job(request(board, s), lambda line: None)
    path = os.path.join(result.output_dir, "02_my_board_pocket.nc")
    assert path in result.files
    code = [line.split("(")[0].strip() for line in open(path)]
    assert "M0" not in code
    assert "02_my_board_pocket.nc  (mill the pocket" in open(os.path.join(result.output_dir, "STEPS.txt")).read()


def test_invalid_pocket_settings_stop_before_pcb2gcode(board):
    s = Settings()
    s.general.double_sided = True
    s.pocket.enabled = True
    s.pocket.cutter_diameter = 0
    with pytest.raises(JobError) as err:
        run_job(request(board, s), lambda line: None)
    assert "Pocket: End mill diameter must be positive." in str(err.value)
    assert not os.path.isfile(os.path.join(os.path.dirname(board), "gcode", "millproject"))


def test_pocket_hints(board):
    with open(board, "w") as fh:
        fh.write("(kicad_pcb (general (thickness 1.6) (legacy_teardrops no)))")
    s = Settings()
    s.general.double_sided = True
    s.pocket.enabled = True
    log = []
    run_job(request(board, s), log.append)  # outline 2.5 mm deep: 0.9 mm into the spoilboard
    hint = [line for line in log if "goes 0.9 mm into the spoilboard" in line]
    assert hint and "keeps only 0.1 mm of wall" in hint[0] and "cut depth -1.8 mm" in hint[0]
    assert "Set X0/Y0 anew for the pocket" in hint[0]
    s.outline.zcut = -1.8
    log = []
    run_job(request(board, s), log.append)
    assert not any("mm of wall" in line for line in log)
    s.pocket.zcut = -1.6
    log = []
    run_job(request(board, s), log.append)
    assert any("as deep as the board (1.6 mm) or deeper" in line for line in log)


# -- tiling ------------------------------------------------------------------


def tiled_settings(columns=3, rows=2, **general):
    s = Settings()
    s.tiles.columns, s.tiles.rows = columns, rows
    for key, value in general.items():
        setattr(s.general, key, value)
    return s


def cut_points(path):
    """X/Y of the moves in a file written by the fake pcb2gcode ("G01 X1 Y1")."""
    points = []
    for line in open(path):
        code = line.split("(")[0]
        if code.startswith("G01 X"):
            x, y = code.split()[1:3]
            points.append((float(x[1:]), float(y[1:])))
    return points


def test_tiling_without_double_sided_machining_tiles_every_file(board):
    log = []
    result = run_job(request(board, tiled_settings()), log.append)
    names = [os.path.basename(f) for f in result.files]
    assert names == ["01_my_board_back.ngc", "02_my_board_mask_back.ngc", "03_my_board_mask_front.ngc",
                     "04_my_board_drill.ngc", "05_my_board_outline.ngc"]
    assert result.tiled == result.files
    # fake outline 10 x 10 mm, default gap 5 mm: copies 15 mm apart, row by row, every other row backwards
    assert cut_points(result.files[0])[:6] == [(1, 1), (16, 1), (31, 1), (31, 16), (16, 16), (1, 16)]
    assert any("Tiling: 6 boards (3 x 2), 5 mm apart - panel 40.00 x 25.00 mm." in line for line in log)
    assert "  01_my_board_back.ngc  (6 boards)" in log
    text = open(result.files[0]).read()
    assert text.startswith("( kicad-pcb2gcode tiles: 6 boards, 3 x 2, 15 x 15 mm apart )\n")
    assert "G53 G0 Z-60" in text  # the start move is still added
    assert not os.path.isfile(os.path.join(result.output_dir, "STEPS.txt"))


def test_double_sided_tiling_covers_only_the_blank(board):
    log = []
    result = run_job(request(board, tiled_settings(double_sided=True, sides="both")), log.append)
    names = [os.path.basename(f) for f in result.files]
    assert names == ["01_my_board_front.ngc", "02_my_board_outline.ngc", "03_my_board_back.ngc",
                     "04_my_board_mask_back.ngc", "05_my_board_mask_front.ngc", "06_my_board_drill.ngc"]
    # with solder mask openings the holes are drilled at the end, board by board
    assert [os.path.basename(f) for f in result.tiled] == ["01_my_board_front.ngc", "02_my_board_outline.ngc"]
    for path in result.files[2:]:
        assert len(cut_points(path)) == 2  # one board: both tools once
    order = frame_order(result)
    assert order[0] == ("- Blank larger than the panel of 6 boards (3 x 2, 40.00 x 25.00 mm) on the machine, top "
                        "side up; X0/Y0 = lower-left corner of the lower-left board, Z0 on the copper.")
    assert order[1] == "01_my_board_front.ngc  (top side - 6 boards)"
    assert order[2] == "02_my_board_outline.ngc  (cut the outline, top side up - 6 boards)"
    assert order[3] == ("- Take off the boards and the rest of the blank. From now on X0/Y0 = lower-left corner of "
                        "the frame.")
    assert order[4] == "- From here on every file is for one board: run it for each of the 6 boards in turn."
    assert order[5].startswith("- Turn the board over left/right")
    assert order[6] == "03_my_board_back.ngc  (bottom side)"
    assert order[-1] == "06_my_board_drill.ngc  (drill - after the solder mask)"
    assert any("the files milled on the blank have all copies" in line for line in log)


def test_double_sided_tiling_without_solder_mask_tiles_the_holes_too(board):
    s = tiled_settings(double_sided=True, sides="both")
    s.mask.enabled = False
    result = run_job(request(board, s), lambda line: None)
    assert [os.path.basename(f) for f in result.tiled] == [
        "01_my_board_front.ngc", "02_my_board_drill.ngc", "03_my_board_outline.ngc"]
    order = [line for line in frame_order(result) if not line.startswith("- ")]
    assert order == ["01_my_board_front.ngc  (top side - 6 boards)", "02_my_board_drill.ngc  (drill - 6 boards)",
                     "03_my_board_outline.ngc  (cut the outline, top side up - 6 boards)",
                     "04_my_board_back.ngc  (bottom side)"]


def test_double_sided_tiling_with_pocket(board):
    s = tiled_settings(double_sided=True, sides="both")
    s.pocket.enabled = True
    result = run_job(request(board, s), lambda line: None)
    order = frame_order(result)
    assert order[3].startswith("- Take off the boards and the rest of the blank. Set Z0 on the surface")
    assert order[4].startswith("03_my_board_pocket.ngc  (mill the pocket into the spoilboard, 10.10 x 10.10 mm")
    assert order[5].startswith("- From here on every file is for one board")
    assert "my_board_pocket" not in " ".join(result.tiled)


def test_double_sided_tiling_needs_the_outline_cut(board):
    s = tiled_settings(double_sided=True, sides="both", export_outline=False)
    log = []
    result = run_job(request(board, s), log.append)
    assert result.tiled == []
    assert any("Without 'Cut board outline' the blank already has the board's size - no tiling" in line
               for line in log)
    assert not os.path.isdir(os.path.join(result.output_dir, "preview", "tiles"))


def test_tiling_gap_smaller_than_the_outline_cutter_stops(board):
    s = tiled_settings()
    s.tiles.gap = 1.0  # cutter 1.5 mm
    with pytest.raises(JobError) as err:
        run_job(request(board, s), lambda line: None)
    assert "the outline would cut into the neighbouring board" in str(err.value)
    s.tiles.gap = 2.0
    log = []
    run_job(request(board, s), log.append)
    assert any("may cut through the holding tabs. 3 mm (twice the outline cutter)" in line for line in log)
    s.general.export_outline = False  # no outline cut: any gap goes
    s.tiles.gap = 0.0
    run_job(request(board, s), lambda line: None)


def test_tiling_puts_the_board_corner_on_the_origin(board):
    s = tiled_settings(zero_start=False)
    result = run_job(request(board, s), lambda line: None)
    millproject = open(result.millproject_path).read()
    assert "x-offset=0" in millproject and "mirror-axis=5" in millproject


def test_tiling_preview(board):
    from kicad_pcb2gcode.preview import list_previews

    result = run_job(request(board, tiled_settings()), lambda line: None)
    entries = dict(list_previews(result.output_dir))
    path = entries["Tiling (copies on the blank)"]
    assert open(path).read().count('fill="#2e8b57"') == 6
    labels = [label for label, _ in list_previews(result.output_dir)]
    assert labels[-1] == "Tiling (copies on the blank)"


def test_tiling_moves_up_to_the_safe_height_of_the_extra_options(board):
    s = tiled_settings()
    s.machine.extra_options = "zsafe=8"
    result = run_job(request(board, s), lambda line: None)
    assert "G00 Z8 (tile 2/6" in open(result.files[0]).read()


def test_tiles_are_read_from_the_settings_file():
    s = Settings.from_dict({"tiles": {"columns": "4", "rows": 2, "gap": 3}})
    assert (s.tiles.columns, s.tiles.rows, s.tiles.gap, s.tiles.count) == (4, 2, 3.0, 8)
    assert not Settings().tiles.enabled


def test_tiles_on_the_command_line():
    from kicad_pcb2gcode.__main__ import parse_args

    args = parse_args(["b.kicad_pcb", "--tiles", "3x2", "--tile-gap", "4"])
    assert args.tiles == (3, 2) and args.tile_gap == 4.0
    assert parse_args(["b.kicad_pcb", "--tiles", "4"]).tiles == (4, 1)
    with pytest.raises(SystemExit):
        parse_args(["b.kicad_pcb", "--tiles", "0x2"])
