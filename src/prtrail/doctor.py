"""``prtrail doctor``: check that everything a review needs is in place."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .config import fixtures_dir, prtrail_home, web_dir
from .procutil import TEXT


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    fix: str = ""
    required: bool = True
    # "required": prtrail can't run without it. "review": needed for real reviews only (demo works without).
    # "optional": nice to have. "info": shown for context, never a problem.
    level: str = ""
    section: str = ""

    def __post_init__(self) -> None:
        if not self.level:
            self.level = "required" if self.required else "optional"
        self.required = self.level == "required"


def _run(cmd: list[str]) -> tuple[int, str]:
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=20, **TEXT)
        return res.returncode, (res.stdout + res.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, str(exc)


def check_python() -> Check:
    v = sys.version_info
    ok = v >= (3, 10)
    return Check("Python 3.10 or newer", ok, f"Python {v.major}.{v.minor}.{v.micro}",
                 "Install Python 3.10+ and reinstall prtrail with it.")


def check_git() -> Check:
    path = shutil.which("git")
    if not path:
        return Check("git installed", False, "git not found on PATH", "Install git: https://git-scm.com/downloads")
    _, out = _run(["git", "--version"])
    return Check("git installed", True, out or path)


def check_gh() -> list[Check]:
    path = shutil.which("gh")
    if not path:
        return [Check("GitHub CLI (gh) installed", False, "gh not found on PATH (needed to review PR links)",
                      "Install gh: https://cli.github.com, then run `gh auth login`. "
                      "`prtrail review --local base..head` works without it.", level="review")]
    _, ver = _run(["gh", "--version"])
    checks = [Check("GitHub CLI (gh) installed", True, ver.splitlines()[0] if ver else path, level="review")]
    code, out = _run(["gh", "auth", "status"])
    if code == 0:
        account = ""
        for line in out.splitlines():
            if "account" in line.lower() or "logged in" in line.lower():
                account = line.strip().lstrip("✓- ").strip()
                break
        checks.append(Check("gh signed in", True, account or "signed in", level="review"))
    else:
        checks.append(Check("gh signed in", False, "gh is not signed in (needed to review PR links)",
                            "Run `gh auth login`, then `gh auth setup-git`.", level="review"))
    return checks


def check_api_key(other_ready: bool = False) -> Check:
    key = os.environ.get("ANTHROPIC_API_KEY", "")
    name = "ANTHROPIC_API_KEY set (API backend)"
    if key:
        detail = f"set, ending in ...{key[-4:]}" if len(key) >= 8 else "set"
        return Check(name, True, detail + "; the API backend is ready", level="review", section=BACKENDS)
    if other_ready:
        return Check(name, True, "not set; not needed while another backend is ready", level="info",
                     section=BACKENDS)
    return Check(name, False, "not set (needed for real reviews on the API backend, not for `prtrail demo`)",
                 "Add `export ANTHROPIC_API_KEY=sk-ant-...` to your shell profile (~/.zshrc on a Mac), "
                 "never to a file in a repo, then open a new terminal. Or use the Claude Code backend below.",
                 level="review", section=BACKENDS)


BACKENDS = "Backends (one is enough for real reviews)"


def check_claude_code_backend(api_ready: bool = False) -> tuple[list[Check], bool]:
    """CLI found, signed in (``claude auth status``, a local check) and flags supported. Never calls a model."""
    try:
        from .engine.backends.claude_code import OPTIONAL_FLAGS, auth_status, probe_cli
    except Exception as exc:  # pragma: no cover
        return [Check("Claude Code backend", False, f"could not load: {exc}", level="info", section=BACKENDS)], False
    info = probe_cli()
    soft = "info" if api_ready else "review"
    if not info.path:
        return [Check("Claude Code CLI found", api_ready, "not found on PATH"
                      + ("; not needed while another backend is ready" if api_ready else ""),
                      "Install Claude Code (https://code.claude.com), then run `claude auth login`. Set "
                      "PRTRAIL_CLAUDE_BIN if `claude` lives outside PATH.", level=soft, section=BACKENDS)], False
    if info.error:
        return [Check("Claude Code CLI found", False, f"{info.path}: {info.error}",
                      "Run `claude --help` in a terminal to see what is wrong, or reinstall Claude Code.",
                      level=soft, section=BACKENDS)], False
    checks = [Check("Claude Code CLI found", True, f"{info.path} (version {info.version or 'unknown'})",
                    level="review", section=BACKENDS)]
    st = auth_status(info)
    key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    if st.logged_in:
        detail = f"signed in ({st.method})" if st.method else "signed in"
        if key:
            detail += "; ANTHROPIC_API_KEY is set, so Claude Code bills the key unless you pass --auth subscription"
        checks.append(Check("Claude Code signed in", True, detail, level="review", section=BACKENDS))
    elif st.logged_in is None:
        checks.append(Check("Claude Code signed in", True, f"could not check: {st.detail}", level="info",
                            section=BACKENDS))
    else:
        ok = key or api_ready
        checks.append(Check("Claude Code signed in", ok, "not signed in"
                            + ("; with --auth api-key it uses ANTHROPIC_API_KEY instead" if key else ""),
                            "Run `claude auth login` in a terminal.", level="info" if ok else "review",
                            section=BACKENDS))
    missing = info.missing_required()
    unsupported = [f for f in OPTIONAL_FLAGS if not info.supports(f)]
    if missing:
        checks.append(Check("Claude Code flags prtrail needs", False, "missing " + ", ".join(missing),
                            "Run `claude update`.", level=soft, section=BACKENDS))
    else:
        detail = "all present"
        if unsupported:
            detail += "; this version lacks " + ", ".join(unsupported) + " (prtrail works around them)"
        checks.append(Check("Claude Code flags prtrail needs", True, detail, level="review", section=BACKENDS))
    ready = not missing and (st.logged_in is not False or key)
    return checks, ready


def check_codex_backend(other_ready: bool = False) -> tuple[list[Check], bool]:
    """Codex CLI found, signed in (``codex login status``, a local check) and flags supported. Never calls a
    model and never prints the masked key that ``codex login status`` shows."""
    try:
        from .engine.backends.codex import OPTIONAL_FLAGS, login_status, probe_cli
    except Exception as exc:  # pragma: no cover
        return [Check("Codex backend", False, f"could not load: {exc}", level="info", section=BACKENDS)], False
    info = probe_cli()
    if not info.path:
        return [Check("Codex CLI found", True, "not found on PATH; optional, for reviews and second opinions on "
                      "OpenAI models (install: `npm install -g @openai/codex`, then `codex login`)",
                      level="info", section=BACKENDS)], False
    soft = "info" if other_ready else "review"
    if info.error:
        return [Check("Codex CLI found", False, f"{info.path}: {info.error}",
                      "Run `codex exec --help` in a terminal to see what is wrong, or reinstall Codex.",
                      level=soft, section=BACKENDS)], False
    checks = [Check("Codex CLI found", True, f"{info.path} (version {info.version or 'unknown'})",
                    level="review" if not other_ready else "info", section=BACKENDS)]
    key = bool(os.environ.get("CODEX_API_KEY"))
    st = login_status(info)
    if key:
        checks.append(Check("Codex signed in", True, "CODEX_API_KEY is set, so Codex reviews are billed to that key"
                            + (f"; Codex is also signed in ({st.method})" if st.logged_in and st.method else ""),
                            level="review" if not other_ready else "info", section=BACKENDS))
    elif st.logged_in:
        detail = f"signed in ({st.method})" if st.method else "signed in"
        if st.method == "ChatGPT":
            detail += "; reviews draw on your ChatGPT plan's Codex usage limits"
        checks.append(Check("Codex signed in", True, detail, level="review" if not other_ready else "info",
                            section=BACKENDS))
    elif st.logged_in is None:
        checks.append(Check("Codex signed in", True, f"could not check: {st.detail}", level="info", section=BACKENDS))
    else:
        checks.append(Check("Codex signed in", other_ready, "not signed in", "Run `codex login` in a terminal.",
                            level=soft, section=BACKENDS))
    missing = info.missing_required()
    if not key and not info.supports("--ignore-user-config"):
        missing.append("--ignore-user-config")
    unsupported = [f for f in OPTIONAL_FLAGS if not info.supports(f) and f not in missing]
    if missing:
        checks.append(Check("Codex flags prtrail needs", False, "missing " + ", ".join(missing),
                            "Update Codex: `npm install -g @openai/codex@latest`.", level=soft, section=BACKENDS))
    else:
        detail = "all present"
        if unsupported:
            detail += "; this version lacks " + ", ".join(unsupported) + " (prtrail works around them)"
        checks.append(Check("Codex flags prtrail needs", True, detail, level="review" if not other_ready else "info",
                            section=BACKENDS))
    ready = not missing and (st.logged_in is not False or key)
    return checks, ready


def check_backends() -> list[Check]:
    api_ready = bool(os.environ.get("ANTHROPIC_API_KEY"))
    cx, cx_ready = check_codex_backend(api_ready)
    cc, cc_ready = check_claude_code_backend(api_ready or cx_ready)
    if cc_ready and not api_ready:
        cx, cx_ready = check_codex_backend(True)
    return [check_api_key(other_ready=cc_ready or cx_ready)] + cc + cx


def check_fake_llm() -> Optional[Check]:
    if os.environ.get("PRTRAIL_FAKE_LLM", "").strip().lower() in ("1", "true", "yes", "on"):
        return Check("PRTRAIL_FAKE_LLM", True, "set: reviews use a scripted stand-in, not a model (tests and demos only)",
                     level="info")
    return None


def check_ant_profile() -> Check:
    path = shutil.which("ant")
    cfg = [Path.home() / ".config" / "anthropic", Path.home() / ".anthropic"]
    found = [str(p) for p in cfg if p.exists()]
    if path or found:
        return Check("Anthropic CLI (ant) profile", True,
                     f"found ({path or found[0]}); not used by prtrail, which uses ANTHROPIC_API_KEY or your Claude Code sign-in",
                     level="info")
    return Check("Anthropic CLI (ant) profile", True, "not found; not needed", level="info")


def check_home() -> Check:
    home = prtrail_home()
    try:
        home.mkdir(parents=True, exist_ok=True)
        probe = home / ".write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return Check("Can write PRTRAIL_HOME", True, str(home))
    except OSError as exc:
        return Check("Can write PRTRAIL_HOME", False, f"{home}: {exc}",
                     "Set PRTRAIL_HOME to a folder you can write, for example `export PRTRAIL_HOME=~/.prtrail`.")


def check_web() -> Check:
    index = web_dir() / "index.html"
    if index.is_file():
        return Check("Web UI assets present", True, str(index.parent))
    return Check("Web UI assets present", False, f"no index.html in {index.parent}",
                 "Reinstall prtrail, or build the frontend (`cd frontend && npm install && npm run build`). "
                 "The server still runs with a plain page.", required=False)


def check_fixtures() -> Check:
    files = sorted(p.name for p in fixtures_dir().glob("*.json")) if fixtures_dir().is_dir() else []
    if files:
        return Check("Demo fixtures present", True, ", ".join(files))
    return Check("Demo fixtures present", False, f"none in {fixtures_dir()}",
                 "Reinstall prtrail; `prtrail demo` needs the bundled fixture.", required=False)


def check_engine() -> Check:
    try:
        import prtrail.engine.pipeline  # noqa: F401
        return Check("Review engine importable", True, "prtrail.engine.pipeline")
    except Exception as exc:
        return Check("Review engine importable", False, f"{type(exc).__name__}: {exc}",
                     "Reinstall prtrail. `prtrail demo` works without it.")


def check_ts_parser() -> Check:
    try:
        from .engine.tsgraph import tree_sitter_status
        ok, why = tree_sitter_status()
    except Exception as exc:  # noqa: BLE001
        ok, why = False, f"{type(exc).__name__}: {exc}"
    if ok:
        return Check("TypeScript parser (tree-sitter)", True, "loaded", required=False)
    fix = ("Unset PRTRAIL_TS_PARSER to use tree-sitter." if "PRTRAIL_TS_PARSER" in why else
           "Reinstall prtrail the way you installed it (for example `pipx reinstall prtrail`), or run "
           "`pip install tree-sitter tree-sitter-typescript tree-sitter-javascript` in its environment.")
    return Check("TypeScript parser (tree-sitter)", False,
                 f"not loaded ({why}); TypeScript reviews use simpler pattern rules that miss more", fix,
                 required=False)


def run_checks() -> list[Check]:
    checks: list[Check] = [check_python(), check_git(), check_home(), check_engine(), check_ts_parser(), check_web(),
                           check_fixtures()]
    checks += check_gh()
    fake = check_fake_llm()
    if fake:
        checks.append(fake)
    checks.append(check_ant_profile())
    checks += check_backends()
    return checks


def render(checks: list[Check]) -> str:
    lines = ["prtrail doctor", ""]
    width = max(len(c.name) for c in checks)
    section = ""
    for c in checks:
        if c.section != section:
            section = c.section
            lines.append("")
            lines.append(f"  {section or 'Other'}")
        if c.level == "info":
            mark = "info"
        elif c.ok:
            mark = "ok  "
        else:
            mark = {"required": "FAIL", "review": "need"}.get(c.level, "warn")
        lines.append(f"  [{mark}] {c.name.ljust(width)}  {c.detail}")
        if not c.ok and c.fix:
            lines.append(f"         {'':{width}}  Fix: {c.fix}")
    failed = [c for c in checks if not c.ok and c.level == "required"]
    review = [c for c in checks if not c.ok and c.level == "review"]
    lines.append("")
    if failed:
        lines.append(f"{len(failed)} required check{'s' if len(failed) != 1 else ''} failed, so prtrail can't run yet.")
    elif review:
        lines.append("prtrail is installed and `prtrail demo` works. For real reviews, fix: "
                     + ", ".join(c.name for c in review) + "."
                     + (" One backend is enough: the API key, a signed-in Claude Code or a signed-in Codex."
                        if any(c.section == BACKENDS for c in review) else ""))
    else:
        lines.append("All checks passed. You can run `prtrail review <PR link>`.")
    return "\n".join(lines)


def main(out: Optional[Callable[[str], None]] = None) -> int:
    out = out or print
    checks = run_checks()
    out(render(checks))
    return 1 if any(not c.ok and c.level == "required" for c in checks) else 0
