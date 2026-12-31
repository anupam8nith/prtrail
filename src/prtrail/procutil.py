"""Child processes and console text that behave the same on Windows, macOS and Linux.

Three things go wrong on Windows if Python's defaults are used:

* ``subprocess`` decodes with the locale's code page (often cp1252), but git, gh, claude and codex write UTF-8.
  So every call that reads text from them passes ``encoding="utf-8"`` (see ``TEXT``).
* ``os.kill(pid, 0)`` is not a liveness check there: signal 0 is ``CTRL_C_EVENT``, so it can interrupt the
  process it was meant to look at. ``pid_alive`` asks the system instead.
* ``claude`` and ``codex`` installed with npm are ``.cmd`` shims. Running one goes through cmd.exe, which cuts an
  argument at its first newline (prtrail's system prompt has many) and treats ``%``, ``^`` and ``&`` specially.
  ``direct_argv`` runs the program behind the shim instead.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
from typing import Any, Callable, Optional

# Keyword arguments for subprocess calls that read or write text.
TEXT: dict = {"text": True, "encoding": "utf-8", "errors": "replace"}

_SHIM_TARGET = re.compile(r'"%(?:~dp0|dp0%)\\?([^"%]+\.(?:exe|js|cjs|mjs))"', re.I)


def pid_alive(pid: Any) -> bool:
    """Is a process with this id running? Never sends it anything."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # it exists and belongs to someone else
    except OSError:
        return False
    return True


def _pid_alive_windows(pid: int) -> bool:  # pragma: no cover - exercised on Windows CI only
    import ctypes
    from ctypes import wintypes

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = wintypes.HANDLE
    k.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    k.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    k.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it exists, and it is not ours
    try:
        code = wintypes.DWORD()
        ok = k.GetExitCodeProcess(handle, ctypes.byref(code))
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    finally:
        k.CloseHandle(handle)


def resolve_shim(path: str, which: Callable[[str], Optional[str]] = shutil.which) -> Optional[list[str]]:
    """``[program]`` or ``[node, script]`` behind an npm ``.cmd`` shim; None when ``path`` is not one."""
    if not str(path).lower().endswith((".cmd", ".bat")):
        return None
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            text = fh.read(20_000)
    except OSError:
        return None
    here = os.path.dirname(os.path.abspath(path))
    for rel in _SHIM_TARGET.findall(text):
        if os.path.basename(rel).lower() == "node.exe":
            continue
        target = os.path.normpath(os.path.join(here, *re.split(r"[\\/]+", rel)))
        if not os.path.isfile(target):
            continue
        if target.lower().endswith(".exe"):
            return [target]
        local_node = os.path.join(here, "node.exe")
        node = local_node if os.path.isfile(local_node) else which("node")
        return [node, target] if node else None
    return None


def direct_argv(argv: list[str], *, platform: Optional[str] = None) -> list[str]:
    """``argv`` with an npm ``.cmd`` shim in front replaced by the program it starts (Windows only)."""
    if (platform or sys.platform) != "win32" or not argv:
        return list(argv)
    real = resolve_shim(str(argv[0]))
    return [*real, *argv[1:]] if real else list(argv)


def safe_console() -> None:
    """Print characters the console's code page lacks as ``?`` instead of crashing (Windows, piped output)."""
    for stream in (sys.stdout, sys.stderr):
        enc = (getattr(stream, "encoding", None) or "").lower().replace("-", "")
        if enc and enc != "utf8" and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except (ValueError, OSError):
                pass
