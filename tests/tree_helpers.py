"""Helpers for the tests that prove a timeout stops a whole process tree, not only the program that was started.

The program under test is a parent that starts a grandchild; the grandchild writes a counter to a file again and again.
After the call returns, the counter must stand still. (On Windows a venv's python.exe is a launcher whose real
interpreter is a child, so a kill of the direct child alone leaves the real program running.) The grandchild gives up
by itself after 40 seconds, so a failing run leaves nothing behind."""
import contextlib
import subprocess
import sys
import time
from pathlib import Path

GRANDCHILD_SRC = (
    "import sys, time\n"
    "end = time.time() + 40\n"
    "n = 0\n"
    "while time.time() < end:\n"
    "    n += 1\n"
    "    open(sys.argv[1], 'w').write(str(n))\n"
    "    time.sleep(0.05)\n"
)
PARENT_SRC = (
    "import subprocess, sys, time\n"
    "subprocess.Popen([sys.executable, '-I', '-c', sys.argv[1], sys.argv[2]])\n"
    "time.sleep(40)\n"
)


def tree_argv(beat: Path) -> list[str]:
    return [sys.executable, "-I", "-c", PARENT_SRC, GRANDCHILD_SRC, str(beat)]


def _text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def wait_for_the_grandchild(monkeypatch, beat: Path, seconds: float = 60) -> None:
    """The first wait on a program that was started with this beat file blocks until the grandchild has written to it, so
    the timeout only starts counting once the whole tree runs, however slow the machine is."""
    real = subprocess.Popen

    class Handshake(real):
        _ready = False

        def _await(self):
            if self._ready or str(beat) not in [str(a) for a in self.args]:
                return
            end = time.monotonic() + seconds
            while time.monotonic() < end and not _text(beat) and self.poll() is None:
                time.sleep(0.05)
            self._ready = True

        def communicate(self, *a, **k):
            self._await()
            return super().communicate(*a, **k)

        def wait(self, *a, **k):
            self._await()
            return super().wait(*a, **k)

    monkeypatch.setattr(subprocess, "Popen", Handshake)


@contextlib.contextmanager
def returns_promptly(seconds: float = 20):
    """A timeout of one second must end the call within seconds, not wait for the grandchild's own 40 seconds: a program
    that holds the output pipes open keeps a naive wait blocked until it ends by itself."""
    start = time.monotonic()
    yield
    assert time.monotonic() - start < seconds, "the call waited for the grandchild instead of stopping it"


def assert_the_grandchild_is_gone(beat: Path) -> None:
    first = _text(beat)
    assert first, "the grandchild never started, so nothing was proved"
    time.sleep(0.6)
    assert _text(beat) == first, "the grandchild is still running after the timeout"
