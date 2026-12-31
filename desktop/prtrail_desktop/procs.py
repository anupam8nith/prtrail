"""Child processes in a windowed app: no console flashes on Windows, none left behind on quit.

prtrail runs git, gh, claude and codex with ``subprocess``. ``install()`` puts a subclass of ``Popen`` in place,
so those calls stay as they are and the desktop app still gets:

* Windows: ``CREATE_NO_WINDOW``, or every git call would flash a console window.
* Both: a list of running children, so quitting can stop them.

What Windows needs beyond that (UTF-8 output, npm shims, a liveness check) is in ``prtrail.procutil``.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import weakref
from typing import Any

CREATE_NO_WINDOW = 0x08000000
_RealPopen = subprocess.Popen
_children: "weakref.WeakSet[subprocess.Popen]" = weakref.WeakSet()
_lock = threading.Lock()
_stopping = threading.Event()


class Popen(_RealPopen):
    def __init__(self, args: Any, *rest: Any, **kw: Any) -> None:
        if _stopping.is_set():
            raise OSError("prtrail is quitting")
        if sys.platform == "win32":
            kw["creationflags"] = kw.get("creationflags", 0) | CREATE_NO_WINDOW
        super().__init__(args, *rest, **kw)
        with _lock:
            _children.add(self)


def install() -> None:
    subprocess.Popen = Popen  # type: ignore[misc]


def running() -> list[subprocess.Popen]:
    with _lock:
        return [p for p in _children if p.returncode is None and p.poll() is None]


def stop_children(timeout: float = 3.0) -> int:
    """Refuse new children and stop the running ones with everything they started. Returns how many ran."""
    _stopping.set()
    procs = running()
    for p in procs:
        _stop_tree(p)
    for p in procs:
        try:
            p.wait(timeout=timeout)
        except (subprocess.TimeoutExpired, OSError):
            try:
                p.kill()
            except OSError:
                pass
    return len(procs)


def _stop_tree(p: subprocess.Popen) -> None:
    try:
        if sys.platform == "win32":
            _RealPopen(["taskkill", "/T", "/F", "/PID", str(p.pid)], creationflags=CREATE_NO_WINDOW,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait(timeout=5)
        elif os.getpgid(p.pid) == p.pid:  # the model CLIs lead their own group
            os.killpg(p.pid, signal.SIGTERM)
        else:
            p.terminate()
    except (OSError, subprocess.TimeoutExpired):
        try:
            p.terminate()
        except OSError:
            pass
