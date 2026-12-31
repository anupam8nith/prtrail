"""The Setup card: what a real review needs, whether it is here, and what to do if not."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys

GIT_LINK = "https://git-scm.com/downloads"
GH_LINK = "https://cli.github.com"
CLAUDE_LINK = "https://code.claude.com/docs/en/setup"


def _row(key: str, name: str, state: str, detail: str, fix: str = "", link: str = "", command: str = "") -> dict:
    """``state``: ok, missing (a review can't run), or optional (only some reviews need it)."""
    return {"key": key, "name": name, "state": state, "detail": detail, "fix": fix, "link": link, "command": command}


def _run(cmd: list[str], timeout: float = 20) -> tuple[int, str]:
    from prtrail.procutil import TEXT

    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL, **TEXT)
        return r.returncode, (r.stdout + r.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def git_is_a_stub(path: str) -> bool:
    """macOS ships /usr/bin/git as a stand-in that opens an install dialog until the developer tools are there."""
    return sys.platform == "darwin" and path == "/usr/bin/git" and _run(["/usr/bin/xcode-select", "-p"])[0] != 0


def check_git() -> dict:
    path = shutil.which("git")
    if path and not git_is_a_stub(path):
        code, out = _run([path, "--version"])
        if code == 0:
            return _row("git", "Git", "ok", out.splitlines()[0] if out else path)
    if sys.platform == "darwin":
        return _row("git", "Git", "missing", "Git is not installed. Every real review needs it.",
                    "Run this in Terminal, then press Check again:", GIT_LINK, "xcode-select --install")
    return _row("git", "Git", "missing", "Git is not installed. Every real review needs it.",
                "Install Git, then press Check again.", GIT_LINK)


def check_gh() -> dict:
    path = shutil.which("gh")
    if not path:
        return _row("gh", "GitHub CLI", "optional", "Not installed. Reviews from a pull request link need it; local "
                    "branches work without it.", "Install it, sign in with this command, then press Check again:",
                    GH_LINK, "gh auth login")
    code, _ = _run([path, "auth", "status"])
    if code != 0:
        return _row("gh", "GitHub CLI", "optional", "Installed, but not signed in, so pull request links can't be read.",
                    "Run this in a terminal, then press Check again:", "", "gh auth login")
    return _row("gh", "GitHub CLI", "ok", "Installed and signed in")


def check_models() -> tuple[list[dict], list[str]]:
    from prtrail.cli import _fake_llm
    from prtrail.engine.backends import claude_code, codex

    rows, ready = [], []
    if _fake_llm():
        rows.append(_row("fake", "Scripted stand-in", "ok", "PRTRAIL_FAKE_LLM is set: reviews use canned answers, not "
                         "a model."))
        ready.append("fake")

    if os.environ.get("ANTHROPIC_API_KEY"):
        rows.append(_row("api", "Anthropic API key", "ok", "Found. Reviews are billed to this key."))
        ready.append("api")
    else:
        rows.append(_row("api", "Anthropic API key", "optional", "Not set."))

    claude_code._PROBE_CACHE.clear()
    info = claude_code.probe_cli()
    if not info.path:
        rows.append(_row("claude-code", "Claude Code", "optional", "Not found on this computer.",
                         "Install Claude Code, sign in with this command, then press Check again:", CLAUDE_LINK,
                         "claude auth login"))
    elif info.error or info.missing_required():
        rows.append(_row("claude-code", "Claude Code", "optional", f"Found at {info.path}, but this version is too old "
                         "or did not answer.", "Run this in a terminal, then press Check again:", "", "claude update"))
    else:
        st = claude_code.auth_status(info)
        if st.logged_in is False:
            rows.append(_row("claude-code", "Claude Code", "optional", f"Version {info.version} found, but not signed in.",
                             "Run this in a terminal, then press Check again:", "", "claude auth login"))
        else:
            rows.append(_row("claude-code", "Claude Code", "ok", f"Version {info.version}, signed in. Reviews draw on "
                             "your Claude plan's usage limits." if st.logged_in else f"Version {info.version} found."))
            ready.append("claude-code")

    getattr(codex, "_PROBE_CACHE", {}).clear()
    cx = codex.probe_cli()
    if cx.path and not cx.error:
        st = codex.login_status(cx)
        if st.logged_in or os.environ.get("CODEX_API_KEY"):
            rows.append(_row("codex", "Codex", "ok", f"Version {cx.version}, signed in."))
            ready.append("codex")
        else:
            rows.append(_row("codex", "Codex", "optional", f"Version {cx.version} found, but not signed in.",
                             "Run this in a terminal, then press Check again:", "", "codex login"))
    return rows, ready


def run() -> dict:
    git, gh = check_git(), check_gh()
    models, ready = check_models()
    problems = []
    if git["state"] != "ok":
        problems.append("Git is missing")
    if not ready:
        problems.append("no model is ready")
    if not problems:
        summary = ("Ready for local branches. Pull request links also need the GitHub CLI." if gh["state"] != "ok"
                   else "Everything a review needs is here.")
    else:
        text = " and ".join(problems)
        summary = text[0].upper() + text[1:] + ", so real reviews can't start yet. The demo works now."
    return {"ready": not problems, "links_ready": not problems and gh["state"] == "ok", "summary": summary,
            "tools": [git, gh], "models": models}
