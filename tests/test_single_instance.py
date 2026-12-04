"""single_instance: one settings window per board, a second launch raises it."""

import os
import socket
import subprocess
import sys
import threading

import pytest

from kicad_pcb2gcode import single_instance as si

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def runtime_dir(tmp_path, monkeypatch):
    path = tmp_path / "run"
    path.mkdir()
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(path))
    return path


@pytest.fixture
def board(tmp_path):
    path = tmp_path / "demo.kicad_pcb"
    path.write_text("(kicad_pcb)\n")
    return str(path)


def test_lock_file_per_board(tmp_path, board, runtime_dir, monkeypatch):
    other = tmp_path / "other.kicad_pcb"
    assert si.lock_path(board) == si.lock_path(board)
    assert os.path.dirname(si.lock_path(board)) == str(runtime_dir)
    assert si.lock_path(board) != si.lock_path(str(other))
    monkeypatch.chdir(tmp_path)
    assert si.lock_path("demo.kicad_pcb") == si.lock_path(board)


def test_second_launch_raises_the_open_window(board):
    raised = threading.Event()
    with si.acquire(board) as first:
        assert first.held
        first.on_raise = raised.set
        assert si.acquire(board) is None
        assert raised.wait(2.0)


def test_window_closed_lock_free_again(board):
    first = si.acquire(board)
    first.release()
    second = si.acquire(board)
    try:
        assert second is not None and second.held
    finally:
        second.release()


def test_other_board_opens_its_own_window(tmp_path, board):
    other = str(tmp_path / "other.kicad_pcb")
    with si.acquire(board) as first, si.acquire(other) as second:
        assert first.held and second.held


def test_raise_before_window_exists_still_counts(board):
    # The second click comes while the first window is still being built.
    with si.acquire(board):
        assert si.acquire(board) is None


def test_stranger_on_the_port_does_not_raise(board):
    raised = threading.Event()
    with si.acquire(board) as first:
        first.on_raise = raised.set
        port, pid = si._read_owner(si.lock_path(board))
        assert pid == os.getpid()
        with socket.create_connection(("127.0.0.1", port), timeout=1) as conn:
            conn.sendall(b"GET / HTTP/1.0\r\n\r\n")
            assert conn.recv(64) == b""
        assert not raised.wait(0.3)


def test_owner_that_does_not_answer_opens_a_window_after_all(board):
    # Locked, but no port written: a hung or half-started first process.
    fd = os.open(si.lock_path(board), os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    try:
        assert si._try_lock(fd)
        lock = si.acquire(board, wait=0.3)
        assert lock is not None and not lock.held
    finally:
        os.close(fd)


def test_stale_port_from_a_crashed_run_is_ignored(board):
    with open(si.lock_path(board), "w") as fh:
        fh.write("1 999999\n")  # nobody holds the lock any more
    with si.acquire(board) as lock:
        assert lock.held
        port, pid = si._read_owner(si.lock_path(board))
        assert port != 1 and pid == os.getpid()


def test_no_lock_file_possible_window_opens(tmp_path, board, monkeypatch):
    monkeypatch.setattr(si, "lock_path", lambda path: str(tmp_path / "missing" / "x.lock"))
    lock = si.acquire(board)
    assert lock is not None and not lock.held
    lock.release()


def test_window_in_another_process(board, runtime_dir):
    """Like KiCad: every button press is a new process."""
    script = (
        "import sys, time\n"
        "sys.path.insert(0, {plugin!r})\n"
        "from kicad_pcb2gcode import single_instance as si\n"
        "lock = si.acquire({board!r})\n"
        "lock.on_raise = lambda: print('raised', flush=True)\n"
        "print('open' if lock.held else 'unheld', flush=True)\n"
        "sys.stdin.readline()\n"
        "lock.release()\n"
    ).format(plugin=os.path.join(ROOT, "plugin"), board=board)
    env = dict(os.environ, XDG_RUNTIME_DIR=str(runtime_dir))
    proc = subprocess.Popen([sys.executable, "-c", script], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            text=True, env=env)
    try:
        assert proc.stdout.readline().strip() == "open"
        assert si.acquire(board) is None
        assert proc.stdout.readline().strip() == "raised"
        proc.stdin.write("\n")
        proc.stdin.flush()
        assert proc.wait(10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()
    with si.acquire(board) as lock:
        assert lock.held
