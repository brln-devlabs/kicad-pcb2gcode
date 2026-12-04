"""One settings window per board.

KiCad starts the plugin as a new process each time the toolbar button is
pressed. The first process for a board takes a lock file and listens on a
local socket. A later process finds the lock taken, asks the first one to
bring its window to the front and exits without opening a second window.

The lock is released when the window closes, or by the operating system when
the process ends, so a crash never leaves a stale lock behind. When anything
here fails, the window simply opens: two windows are better than none.
"""

from __future__ import annotations

import hashlib
import os
import socket
import tempfile
import threading
import time
from typing import Callable, Optional, Tuple

REQUEST = b"kicad-pcb2gcode: raise\n"
REPLY = b"kicad-pcb2gcode: ok\n"

# Windows locks byte ranges and blocks reading them, so the lock sits far
# beyond the few bytes of port and process id that the waiting process reads.
_LOCK_OFFSET = 1 << 30


def _runtime_dir() -> str:
    path = os.environ.get("XDG_RUNTIME_DIR", "")
    if path and os.path.isdir(path) and os.access(path, os.W_OK):
        return path
    return tempfile.gettempdir()


def lock_path(board_path: str) -> str:
    """Lock file for a board; the same board always gets the same file."""
    key = os.path.normcase(os.path.realpath(os.path.abspath(board_path)))
    digest = hashlib.sha1(key.encode("utf-8", "surrogateescape")).hexdigest()[:16]
    return os.path.join(_runtime_dir(), "kicad-pcb2gcode-{}.lock".format(digest))


def _try_lock(fd: int) -> bool:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(fd: int) -> None:
    try:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, _LOCK_OFFSET, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(fd, fcntl.LOCK_UN)
    except Exception:
        pass  # closing the file drops the lock as well


def _read_owner(path: str) -> Optional[Tuple[int, int]]:
    """Port and process id written by the process holding the lock."""
    try:
        with open(path, "rb") as fh:
            fields = fh.read(64).split()
        port, pid = int(fields[0]), int(fields[1])
    except (OSError, ValueError, IndexError):
        return None
    if not 0 < port < 65536:
        return None
    return port, pid


def _allow_foreground(pid: int) -> None:
    """Windows only lets the process the user just started take the
    foreground; hand that right on to the process that owns the window."""
    if os.name != "nt":
        return
    try:
        import ctypes

        ctypes.windll.user32.AllowSetForegroundWindow(pid)  # type: ignore[attr-defined]
    except Exception:
        pass


def _ask_to_raise(port: int, timeout: float = 1.0) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout) as conn:
            conn.sendall(REQUEST)
            reply = b""
            while len(reply) < len(REPLY):
                chunk = conn.recv(len(REPLY) - len(reply))
                if not chunk:
                    break
                reply += chunk
    except OSError:
        return False
    return reply == REPLY


class WindowLock:
    """Held by the process whose window is open for the board.

    ``on_raise`` is called (in a background thread) whenever another launch
    asks for the window; set it once the window exists.
    """

    def __init__(self, fd: Optional[int] = None, path: str = "", server: Optional[socket.socket] = None):
        self.path = path
        self.on_raise: Optional[Callable[[], None]] = None
        self._fd = fd
        self._server = server
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        if server is not None:
            self._thread = threading.Thread(target=self._serve, name="pcb2gcode-window-lock", daemon=True)
            self._thread.start()

    @property
    def held(self) -> bool:
        """False when locking was not possible and the window opened unguarded."""
        return self._fd is not None

    def _serve(self) -> None:
        server = self._server
        assert server is not None
        while not self._stop.is_set():
            try:
                conn, _ = server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(1.0)
                    data = b""
                    while len(data) < len(REQUEST) and REQUEST.startswith(data):
                        chunk = conn.recv(len(REQUEST) - len(data))
                        if not chunk:
                            break
                        data += chunk
                    if data != REQUEST:
                        continue
                    conn.sendall(REPLY)
                except OSError:
                    continue
            callback = self.on_raise
            if callback is not None:
                try:
                    callback()
                except Exception:
                    pass

    def release(self) -> None:
        self._stop.set()
        if self._server is not None:
            try:
                self._server.close()
            except OSError:
                pass
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
        if self._fd is not None:
            _unlock(self._fd)
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    def __enter__(self) -> "WindowLock":
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def acquire(board_path: str, wait: float = 3.0) -> Optional[WindowLock]:
    """Claim the window for ``board_path``.

    Returns a :class:`WindowLock` if this process should open the window, or
    None if another process already has it open and was asked to bring it to
    the front. If that process does not answer within ``wait`` seconds, the
    window opens here after all (with an unheld lock).
    """
    path = lock_path(board_path)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
    except OSError:
        return WindowLock()

    try:
        locked = _try_lock(fd)
    except Exception:
        os.close(fd)
        return WindowLock()

    if locked:
        server = None
        try:
            os.ftruncate(fd, 0)  # drop the port of an earlier run
            server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            server.bind(("127.0.0.1", 0))
            server.listen(4)
            server.settimeout(0.2)
            info = "{} {}\n".format(server.getsockname()[1], os.getpid()).encode("ascii")
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, info)
        except OSError:
            if server is not None:
                server.close()
            # No port to call: a later launch waits ``wait`` seconds for an
            # answer and then opens its own window.
            return WindowLock(fd, path)
        return WindowLock(fd, path, server)

    os.close(fd)
    # Someone holds the lock. Its port may not be written yet (it just
    # started), so keep asking for a moment.
    deadline = time.monotonic() + wait
    while True:
        owner = _read_owner(path)
        if owner is not None:
            port, pid = owner
            _allow_foreground(pid)
            if _ask_to_raise(port):
                return None
        if time.monotonic() >= deadline:
            return WindowLock()
        time.sleep(0.1)
