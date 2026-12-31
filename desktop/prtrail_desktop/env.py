"""Give the app the environment a terminal would have.

An app opened from Finder gets launchd's PATH (``/usr/bin:/bin:/usr/sbin:/sbin``), so ``gh``, ``claude``,
``codex`` and a Homebrew ``git`` are invisible to it. On a Mac the login shell is asked once for its PATH and
a short list of variables prtrail reads. On Windows the PATH is re-read from the registry, because Explorer
may hold the one from before a tool was installed. The usual install folders are added on both.

Set ``PRTRAIL_DESKTOP_PATH`` to use exactly that PATH and skip all of this.
"""

from __future__ import annotations

import glob
import os
import subprocess
import sys
from pathlib import Path
from typing import Iterable, Optional

OVERRIDE = "PRTRAIL_DESKTOP_PATH"

# Variables copied from the login shell when the app does not already have them. PATH is handled separately.
SHELL_VARS = ("ANTHROPIC_API_KEY", "ANTHROPIC_BASE_URL", "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_HOME",
              "CLAUDE_CONFIG_DIR", "GH_CONFIG_DIR", "GH_TOKEN", "GITHUB_TOKEN", "SSH_AUTH_SOCK", "PRTRAIL_HOME",
              "PRTRAIL_CLAUDE_BIN", "PRTRAIL_CODEX_BIN", "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy",
              "https_proxy", "no_proxy", "LANG")
_BEGIN, _END = "__PRTRAIL_ENV_BEGIN__", "__PRTRAIL_ENV_END__"


def parse_env0(text: str) -> dict[str, str]:
    """The NUL-separated ``env -0`` block between the markers; whatever the shell's rc files print is ignored."""
    if _BEGIN not in text or _END not in text:
        return {}
    block = text.split(_BEGIN, 1)[1].rsplit(_END, 1)[0]
    out = {}
    for item in block.split("\0"):
        key, eq, value = item.partition("=")
        key = key.strip("\r\n")
        if eq and key:
            out[key] = value
    return out


def login_shell_env(shell: Optional[str] = None, timeout: float = 8.0) -> dict[str, str]:
    """The user's login shell environment, or {} when the shell fails or takes too long."""
    shell = shell or os.environ.get("SHELL") or "/bin/zsh"
    if not os.path.isfile(shell):
        return {}
    script = f"printf %s {_BEGIN}; /usr/bin/env -0; printf %s {_END}"
    try:
        # -i as well as -l: many installers write to .zshrc, which only an interactive shell reads.
        # Its own session: an interactive shell must not touch a terminal the app may have been started from.
        res = subprocess.run([shell, "-l", "-i", "-c", script], stdin=subprocess.DEVNULL, capture_output=True,
                             timeout=timeout, start_new_session=True)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    return parse_env0(res.stdout.decode("utf-8", errors="replace"))


def usual_dirs(home: Optional[Path] = None, platform: str = sys.platform) -> list[str]:
    """Where git, gh, Claude Code, Codex and Node are usually installed."""
    home = home or Path.home()
    if platform == "win32":
        env = os.environ
        local = env.get("LOCALAPPDATA") or str(home / "AppData" / "Local")
        roaming = env.get("APPDATA") or str(home / "AppData" / "Roaming")
        program = env.get("ProgramFiles") or r"C:\Program Files"
        return [str(home / ".local" / "bin"), os.path.join(roaming, "npm"), os.path.join(program, "Git", "cmd"),
                os.path.join(local, "Programs", "Git", "cmd"), os.path.join(program, "GitHub CLI"),
                os.path.join(program, "nodejs"), os.path.join(local, "Microsoft", "WinGet", "Links")]
    nvm = sorted(glob.glob(str(home / ".nvm" / "versions" / "node" / "*" / "bin")), reverse=True)
    return [str(home / ".local" / "bin"), str(home / ".claude" / "local"), "/opt/homebrew/bin", "/usr/local/bin",
            "/opt/local/bin", str(home / ".npm-global" / "bin"), str(home / ".volta" / "bin"),
            str(home / ".bun" / "bin"), *nvm[:1]]


def registry_path() -> list[str]:
    """The machine and user PATH from the registry (Windows only)."""
    try:
        import winreg
    except ImportError:
        return []
    out: list[str] = []
    for root, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, key) as k:
                value, _ = winreg.QueryValueEx(k, "Path")
        except OSError:
            continue
        out += [os.path.expandvars(p) for p in str(value).split(os.pathsep) if p.strip()]
    return out


def merge_paths(*groups: Iterable[str]) -> str:
    """Join PATH entries in order, each once."""
    seen, out = set(), []
    for group in groups:
        for p in group:
            p = p.strip()
            key = os.path.normcase(p.rstrip("/\\") or p)
            if p and key not in seen:
                seen.add(key)
                out.append(p)
    return os.pathsep.join(out)


def prepare(env: Optional[dict] = None) -> None:
    """Set PATH (and the listed variables on a Mac) in this process, before anything looks for a tool."""
    env = os.environ if env is None else env  # type: ignore[assignment]
    forced = env.get(OVERRIDE)
    if forced is not None:
        env["PATH"] = forced
        return
    current = [p for p in env.get("PATH", "").split(os.pathsep) if p]
    if sys.platform == "win32":
        env["PATH"] = merge_paths(current, registry_path(), [d for d in usual_dirs() if os.path.isdir(d)])
        return
    shell = login_shell_env()
    for name in SHELL_VARS:
        if shell.get(name) and not env.get(name):
            env[name] = shell[name]
    from_shell = [p for p in shell.get("PATH", "").split(os.pathsep) if p]
    env["PATH"] = merge_paths(from_shell, [d for d in usual_dirs() if os.path.isdir(d)], current)
