"""The ``claude-code`` backend: run each model call through the user's Claude Code CLI.

Each call starts ``claude -p`` as a subprocess in the review worktree (the PR head commit) and
reads its ``stream-json`` output line by line:

* assistant text and thinking become the call's narration (``CallResult.text`` / ``thinking``);
* every Read, Grep and Glob call is written to the shared ``ToolLog`` once its result comes back
  without an error. A Read is logged with the line range Claude Code actually returned (the
  numbered lines in the tool result, or ``offset`` and ``limit`` when they can't be read), relative
  to the worktree. A path outside the worktree is never counted; it is logged as refused;
* the final ``result`` event gives the structured result (``structured_output``, from
  ``--json-schema``), tokens, cache reads, ``total_cost_usd`` and ``duration_ms``. The cost is
  Claude Code's own estimate: on a Claude plan it is not billed, it draws on usage limits.

Isolation, built from individual flags because ``--bare`` can't use a signed-in plan (in bare
mode Anthropic auth is strictly ``ANTHROPIC_API_KEY`` or ``apiKeyHelper``):

* ``--tools Read,Grep,Glob`` keeps only those built-in tools; ``--disallowedTools`` also denies
  Bash, Edit, Write, NotebookEdit, WebFetch, WebSearch, Task, Agent and Skill by name;
* ``--permission-mode dontAsk`` (and ``--permission-prompts none`` where supported) denies
  anything that would need approval, such as a read outside the worktree, without waiting;
* ``--setting-sources ""`` loads no user, project or local settings, so the reviewed repo's
  ``.claude/settings.json`` hooks, permissions and env, its CLAUDE.md, CLAUDE.local.md,
  ``.claude/rules``, skills, commands and subagents are not loaded;
* ``--strict-mcp-config`` with no ``--mcp-config`` connects no MCP server, so the repo's
  ``.mcp.json`` is ignored; ``ENABLE_CLAUDEAI_MCP_SERVERS=false`` keeps claude.ai connectors off;
* ``--system-prompt`` replaces Claude Code's default prompt with prtrail's phase prompt;
* ``--no-session-persistence``, ``--disable-slash-commands``, ``--restricted`` (where supported),
  ``--settings`` with ``disableAllHooks`` and ``blockReadsOutsideWorkingDirectories``, and
  ``CLAUDE_CODE_DISABLE_AUTO_MEMORY=1``.

Not isolated, because no flag reaches it: managed (organization policy) settings and the hooks
of managed plugins, server-managed settings, and ``~/.claude.json``. Before every call the
``system/init`` event is checked: if Claude Code offers any tool prtrail did not allow (Bash,
Edit, an MCP tool, ...), the process is stopped before the model can use it.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import threading
import time
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Callable, Optional

from ..gitutil import CodeSource
from ..llm import RATE_MSG, CallResult, CostTracker, LLMError, ToolLog, _validate
from ..pricing import resolve_model
from ...procutil import TEXT, direct_argv

ENV_BIN = "PRTRAIL_CLAUDE_BIN"
ENV_TIMEOUT = "PRTRAIL_CLAUDE_TIMEOUT"
DEFAULT_TIMEOUT = 900.0
COST_SOURCE = "estimated, from Claude Code"

ALLOWED_TOOLS = ("Read", "Grep", "Glob")
STRUCTURED_TOOL = "StructuredOutput"
DENIED_TOOLS = ("Bash", "PowerShell", "Edit", "MultiEdit", "Write", "NotebookEdit", "WebFetch", "WebSearch",
                "Task", "Agent", "Skill", "SlashCommand")
TOOL_LOG_NAMES = {"Read": "read_file", "Grep": "grep", "Glob": "list_files"}

# Flags prtrail can't run Claude Code safely without.
REQUIRED_FLAGS = ("--print", "--output-format", "--verbose", "--model", "--system-prompt", "--permission-mode",
                  "--setting-sources", "--strict-mcp-config")
# Used when this Claude Code has them; each one is extra protection or a better result.
OPTIONAL_FLAGS = ("--json-schema", "--effort", "--no-session-persistence", "--permission-prompts",
                  "--disable-slash-commands", "--restricted", "--settings", "--max-budget-usd", "--bare")
EFFORT_ORDER = ("low", "medium", "high", "xhigh", "max")

SAFETY_SETTINGS = {"disableAllHooks": True, "autoMemoryEnabled": False,
                   "permissions": {"blockReadsOutsideWorkingDirectories": True}}
SAFETY_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}


# --------------------------------------------------------------------------
# Finding the CLI and what it supports
# --------------------------------------------------------------------------

@dataclass
class ClaudeCodeInfo:
    path: Optional[str]
    version: str = ""
    flags: frozenset = frozenset()
    efforts: tuple = ()
    has_auth_status: bool = False
    error: str = ""

    @property
    def found(self) -> bool:
        return bool(self.path) and not self.error

    def supports(self, flag: str) -> bool:
        return flag in self.flags

    def missing_required(self) -> list[str]:
        missing = [f for f in REQUIRED_FLAGS if f not in self.flags]
        if "--tools" not in self.flags and "--disallowedTools" not in self.flags:
            missing.append("--tools")
        return missing


_PROBE_CACHE: dict[str, ClaudeCodeInfo] = {}


def find_binary(env: Optional[dict] = None) -> Optional[str]:
    """``$PRTRAIL_CLAUDE_BIN`` when set (a path, or a name on PATH), else ``claude`` on PATH."""
    env = os.environ if env is None else env
    want = env.get(ENV_BIN, "").strip()
    if want:
        if os.sep in want or (os.altsep and os.altsep in want):
            return want if os.path.isfile(want) and os.access(want, os.X_OK) else None
        return shutil.which(want, path=env.get("PATH"))
    return shutil.which("claude", path=env.get("PATH"))


def parse_help(text: str) -> tuple[frozenset, tuple]:
    """Long flags named in ``claude --help`` and the choices of ``--effort`` (empty if not listed)."""
    flags = frozenset(re.findall(r"(?<![\w-])(--[a-zA-Z][a-zA-Z0-9-]*)", text))
    efforts: tuple = ()
    m = re.search(r"--effort\b[^\n]*(?:\n(?!\s*-)[^\n]*)*", text)
    if m:
        inner = re.search(r"\(([^)]*)\)", m.group(0))
        if inner:
            efforts = tuple(e for e in re.findall(r"[a-z]+", inner.group(1)) if e in EFFORT_ORDER)
    return flags, efforts


def _run_quiet(argv: list[str], timeout: float = 20.0, env: Optional[dict] = None) -> tuple[int, str, str]:
    try:
        res = subprocess.run(direct_argv(argv), capture_output=True, timeout=timeout, env=env, **TEXT,
                             stdin=subprocess.DEVNULL)
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} did not answer within {int(timeout)} s"
    except OSError as e:
        return 127, "", str(e)


def probe_cli(binary: Optional[str] = None, *, refresh: bool = False) -> ClaudeCodeInfo:
    """Find ``claude``, read its version and ``--help`` once (cached per path). Never calls a model."""
    path = binary or find_binary()
    if not path:
        return ClaudeCodeInfo(path=None, error="not found")
    if not refresh and path in _PROBE_CACHE:
        return _PROBE_CACHE[path]
    code, out, err = _run_quiet([path, "--version"])
    version = (out or err).strip().splitlines()[0].strip() if (out or err).strip() else ""
    version = re.sub(r"\s*\(Claude Code\)\s*$", "", version)
    hcode, hout, herr = _run_quiet([path, "--help"])
    help_text = hout or herr
    if hcode != 0 and not help_text.strip():
        info = ClaudeCodeInfo(path=path, version=version, error=f"`claude --help` failed: {herr.strip()[:200]}")
    else:
        flags, efforts = parse_help(help_text)
        # "-p, --print" is listed as "-p"; make sure --print is known when -p is
        if re.search(r"(?<![\w-])-p, --print", help_text) or "--print" in flags:
            flags = flags | {"--print"}
        has_auth = bool(re.search(r"^\s+auth\b", help_text, re.M))
        info = ClaudeCodeInfo(path=path, version=version, flags=flags, efforts=efforts, has_auth_status=has_auth)
    _PROBE_CACHE[path] = info
    return info


@dataclass
class AuthStatus:
    logged_in: Optional[bool]          # None: could not tell
    method: str = ""
    detail: str = ""


def auth_status(info: ClaudeCodeInfo, env: Optional[dict] = None) -> AuthStatus:
    """``claude auth status --json``: a local check, no model call."""
    if not info.found:
        return AuthStatus(False, detail="Claude Code CLI not found")
    if not info.has_auth_status:
        return AuthStatus(None, detail="this Claude Code has no `claude auth status`; sign-in can't be checked")
    code, out, err = _run_quiet([info.path, "auth", "status", "--json"], env=env)  # type: ignore[list-item]
    try:
        data = json.loads(out.strip() or "{}")
    except ValueError:
        data = None
    if not isinstance(data, dict) or "loggedIn" not in data:
        return AuthStatus(None, detail=f"`claude auth status` gave no answer prtrail can read (exit {code})")
    method = str(data.get("authMethod") or data.get("apiKeySource") or "")
    provider = str(data.get("apiProvider") or "")
    if provider and provider != "firstParty":
        method = f"{method}, {provider}" if method else provider
    return AuthStatus(bool(data.get("loggedIn")), method=method if method and method != "none" else "",
                      detail="signed in" if data.get("loggedIn") else "not signed in")


def map_effort(effort: Optional[str], supported: tuple) -> Optional[str]:
    """prtrail effort names are Claude Code's. If this CLI lists fewer, use the nearest one below."""
    if not effort:
        return None
    if not supported or effort in supported:
        return effort
    if effort in EFFORT_ORDER:
        below = [e for e in EFFORT_ORDER[:EFFORT_ORDER.index(effort)] if e in supported]
        if below:
            return below[-1]
    return supported[0]


# --------------------------------------------------------------------------
# Command and environment
# --------------------------------------------------------------------------

def subprocess_env(auth: str, base: Optional[dict] = None) -> tuple[dict, list[str]]:
    """The environment for ``claude``: inherited, plus the isolation switches.

    ``subscription`` removes ``ANTHROPIC_API_KEY`` and ``ANTHROPIC_AUTH_TOKEN`` for the subprocess
    only, because in ``-p`` mode Claude Code always uses a key that is present over the signed-in
    plan. ``auto`` leaves them alone. Nothing secret is ever put in the arguments.
    """
    env = dict(os.environ if base is None else base)
    env.update(SAFETY_ENV)
    notes: list[str] = []
    if auth == "subscription":
        dropped = [k for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN") if env.pop(k, None)]
        if dropped:
            notes.append(f"{' and '.join(dropped)} removed for Claude Code only, so it uses your signed-in Claude plan.")
    elif auth == "api-key":
        if not env.get("ANTHROPIC_API_KEY"):
            raise LLMError("--auth api-key needs ANTHROPIC_API_KEY; fix: run `export ANTHROPIC_API_KEY=sk-ant-...` "
                           "or use --auth subscription.")
    elif env.get("ANTHROPIC_API_KEY"):
        notes.append("ANTHROPIC_API_KEY is set, so Claude Code bills that key, not your Claude plan "
                     "(pass --auth subscription to use the plan).")
    return env, notes


def build_command(info: ClaudeCodeInfo, *, model: str, effort: Optional[str], system_prompt: str,
                  schema: Optional[dict], auth: str = "auto", bare: bool = False,
                  max_budget_usd: Optional[float] = None) -> tuple[list[str], list[str]]:
    """The ``claude`` argv for one call (the prompt goes to stdin) and the flags it skipped."""
    skipped: list[str] = []

    def opt(flag: str) -> bool:
        if info.supports(flag):
            return True
        skipped.append(flag)
        return False

    argv = [info.path or "claude", "-p", "--output-format", "stream-json", "--verbose", "--model", model,
            "--system-prompt", system_prompt]
    if bare:
        if auth != "api-key":
            raise LLMError("--bare can't use a signed-in Claude plan (in bare mode Claude Code reads only "
                           "ANTHROPIC_API_KEY); fix: add --auth api-key, or drop --bare.")
        if opt("--bare"):
            argv.append("--bare")
    if info.supports("--tools"):
        argv += ["--tools", ",".join(ALLOWED_TOOLS)]
    else:
        skipped.append("--tools")
    argv += ["--allowedTools", ",".join(ALLOWED_TOOLS + (STRUCTURED_TOOL,))]
    argv += ["--disallowedTools", ",".join(DENIED_TOOLS)]
    argv += ["--permission-mode", "dontAsk"]
    if opt("--permission-prompts"):
        argv += ["--permission-prompts", "none"]
    argv += ["--setting-sources", ""]
    argv += ["--strict-mcp-config"]
    if opt("--no-session-persistence"):
        argv.append("--no-session-persistence")
    if opt("--disable-slash-commands"):
        argv.append("--disable-slash-commands")
    if opt("--restricted"):
        argv.append("--restricted")
    if opt("--settings"):
        argv += ["--settings", json.dumps(SAFETY_SETTINGS, separators=(",", ":"))]
    mapped = map_effort(effort, info.efforts)
    if mapped and opt("--effort"):
        argv += ["--effort", mapped]
    if schema is not None and opt("--json-schema"):
        argv += ["--json-schema", json.dumps(schema, separators=(",", ":"))]
    if max_budget_usd is not None and max_budget_usd > 0 and opt("--max-budget-usd"):
        argv += ["--max-budget-usd", f"{max_budget_usd:.2f}"]
    return argv, skipped


def backend_note(output_tool: dict, *, structured: bool, read_tools: bool) -> str:
    """Appended to the phase system prompt: how tools and the final answer work in Claude Code."""
    name = output_tool.get("name", "the report tool")
    tools = ("Your tools here are Read, Grep and Glob, rooted at the current directory, which is the repository at "
             "the PR head commit. Use them wherever these instructions mention read_file, grep, list_files or "
             "find_symbol (to find a definition, Grep for `def name`, `class Name` or `function name`). Use paths "
             "relative to the current directory and read line ranges, not whole large files. You cannot run "
             "commands, change files or reach the network.") if read_tools else \
        "Answer from the material given; you have no tools for this task."
    if structured:
        out = (f"Where these instructions say to call {name}, return those same fields as your structured output "
               f"instead. That structured output is your only answer.")
    else:
        out = (f"Where these instructions say to call {name}, end your reply with one fenced ```json block holding "
               f"an object with that tool's fields, matching this JSON schema, and nothing after it: "
               f"{json.dumps(output_tool.get('input_schema', {}), separators=(',', ':'))}")
    return f"How this session works:\n- {tools}\n- {out}"


# --------------------------------------------------------------------------
# stream-json parsing
# --------------------------------------------------------------------------

_NUMBERED = re.compile(r"^\s*(\d+)(?:\u2192|\t)")


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(c.get("text", "")) for c in content if isinstance(c, dict))
    return ""


class StreamParser:
    """Reads Claude Code ``stream-json`` lines for one call and fills the tool log."""

    def __init__(self, *, root: str, log: ToolLog, phase: str, step_id: Optional[str],
                 nlines: Optional[Callable[[str], int]] = None,
                 on_retry: Optional[Callable[[dict], None]] = None) -> None:
        self.root = root
        self.real_root = os.path.realpath(root)
        self.log = log
        self.phase = phase
        self.step_id = step_id
        self.nlines = nlines
        self.on_retry = on_retry
        self.init: Optional[dict] = None
        self.result: Optional[dict] = None
        self.text = ""
        self.thinking: list[str] = []
        self.models: list[str] = []
        self.structured_from_tool: Optional[dict] = None
        self.pending: dict[str, tuple[str, dict]] = {}
        self.bad_lines = 0
        self.refused: list[str] = []
        self.unexpected_tools: list[str] = []
        self.retries: list[dict] = []

    # -- paths ----------------------------------------------------------------
    def rel_path(self, p: Any) -> Optional[str]:
        """Path relative to the worktree, or None when it is outside (symlinks resolved)."""
        if not isinstance(p, str) or not p.strip():
            return None
        p = os.path.expanduser(p.strip())
        full = p if os.path.isabs(p) else os.path.join(self.root, p)
        real = os.path.realpath(full)
        if real == self.real_root:
            return "."
        if real.startswith(self.real_root + os.sep):
            return os.path.relpath(real, self.real_root).replace(os.sep, "/")
        return None

    # -- events -----------------------------------------------------------------
    def feed(self, line: str) -> Optional[dict]:
        line = line.strip()
        if not line:
            return None
        try:
            ev = json.loads(line)
        except ValueError:
            self.bad_lines += 1
            return None
        if not isinstance(ev, dict):
            self.bad_lines += 1
            return None
        t = ev.get("type")
        if t == "system":
            sub = ev.get("subtype")
            if sub == "init":
                self.init = ev
                if ev.get("model"):
                    self.models.append(str(ev["model"]))
            elif sub == "api_retry":
                self.retries.append(ev)
                if self.on_retry:
                    self.on_retry(ev)
        elif t == "assistant":
            if ev.get("parent_tool_use_id"):
                return ev
            msg = ev.get("message") or {}
            if msg.get("model"):
                self.models.append(str(msg["model"]))
            for b in msg.get("content") or []:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text" and b.get("text"):
                    self.text += str(b["text"])
                elif bt == "thinking" and b.get("thinking"):
                    self.thinking.append(str(b["thinking"]))
                elif bt == "tool_use":
                    name = str(b.get("name", ""))
                    inp = b.get("input") if isinstance(b.get("input"), dict) else {}
                    if name == STRUCTURED_TOOL:
                        self.structured_from_tool = inp
                    elif b.get("id"):
                        self.pending[str(b["id"])] = (name, inp)
        elif t == "user":
            if ev.get("parent_tool_use_id"):
                return ev
            msg = ev.get("message") or {}
            content = msg.get("content")
            for b in content if isinstance(content, list) else []:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    use = self.pending.pop(str(b.get("tool_use_id", "")), None)
                    if use is not None:
                        self._log_tool(use[0], use[1], _result_text(b.get("content")), bool(b.get("is_error")))
        elif t == "result":
            self.result = ev
        return ev

    def forbidden_tools(self) -> list[str]:
        """Tools in the init event that prtrail did not allow (built-in writers, shells, MCP)."""
        tools = (self.init or {}).get("tools") or []
        bad = [str(x) for x in tools if str(x) in DENIED_TOOLS or str(x).startswith("mcp__")]
        return bad

    def _log_tool(self, name: str, inp: dict, out: str, is_error: bool) -> None:
        if is_error:
            self.log.add(phase=self.phase, step_id=self.step_id, tool="denied", detail=f"{name}: {out[:160]}")
            return
        if name == "Read":
            rel = self.rel_path(inp.get("file_path") or inp.get("path"))
            if rel is None or rel == ".":
                self._refuse(name, inp.get("file_path"))
                return
            nums = [int(m.group(1)) for m in (_NUMBERED.match(x) for x in out.splitlines()) if m]
            if nums:
                start, end = min(nums), max(nums)
            else:
                off = inp.get("offset")
                start = off if isinstance(off, int) and off >= 1 else 1
                lim = inp.get("limit")
                end = start + (lim if isinstance(lim, int) and lim > 0 else 2000) - 1
            if self.nlines is not None:
                n = self.nlines(rel)
                if n:
                    end = min(end, n)
            if end < start:
                return
            self.log.add(phase=self.phase, step_id=self.step_id, tool="read_file", path=rel, start=start, end=end)
        elif name in ("Grep", "Glob"):
            where = inp.get("path")
            if where and self.rel_path(where) is None:
                self._refuse(name, where)
                return
            pat = str(inp.get("pattern", ""))
            glob = inp.get("glob") or inp.get("type") or (self.rel_path(where) if where else "") or "**/*"
            hits = len([x for x in out.splitlines() if x.strip()])
            self.log.add(phase=self.phase, step_id=self.step_id, tool=TOOL_LOG_NAMES[name],
                         detail=f"{pat} in {glob}" if name == "Grep" else pat, end=hits)
        else:
            self.unexpected_tools.append(name)
            self.log.add(phase=self.phase, step_id=self.step_id, tool="unexpected", detail=name)

    def _refuse(self, name: str, path: Any) -> None:
        self.refused.append(str(path))
        self.log.add(phase=self.phase, step_id=self.step_id, tool="refused",
                     detail=f"{name} outside the review worktree: {str(path)[:200]}")


# --------------------------------------------------------------------------
# Results
# --------------------------------------------------------------------------

def parse_fenced_json(text: str) -> Optional[dict]:
    """The last fenced ```json block in ``text`` as an object, or the whole text if it is one."""
    blocks = re.findall(r"```(?:json)?\s*\n(.*?)\n?```", text or "", re.S)
    for raw in reversed(blocks):
        try:
            v = json.loads(raw)
        except ValueError:
            continue
        if isinstance(v, dict):
            return v
    try:
        v = json.loads((text or "").strip())
        return v if isinstance(v, dict) else None
    except ValueError:
        return None


_AUTH = re.compile(r"not logged in|please run /login|run `?claude auth login|invalid api key|authentication[_ ]failed|"
                   r"oauth token (has )?expired|login expired|login reached its time limit|invalid x-api-key|"
                   r"account_on_hold|billing_error|credit balance is too low", re.I)
_LIMIT = re.compile(r"usage limit|session limit|weekly limit|5-hour limit|rate[_ ]limit|too many requests|"
                    r"\b429\b|limit reached|hit your (session |weekly )?limit|out of extra usage", re.I)
_TRANSIENT = re.compile(r"overloaded|\b529\b|\b50[0234]\b|server_error|internal server error|api error|"
                        r"connection (error|reset|refused)|econnreset|etimedout|socket hang up|no response from api", re.I)
_UNKNOWN_OPT = re.compile(r"unknown option '?(--[\w-]+)'?", re.I)


def limit_reset_at(text: str) -> Optional[float]:
    """Unix time a usage limit resets, when the message carries one (``...|1735689600``)."""
    m = re.search(r"\|\s*(\d{10})\b", text or "")
    if m:
        return float(m.group(1))
    return None


@dataclass
class RunOutcome:
    parser: StreamParser
    returncode: Optional[int]
    stderr: str
    seconds: float
    timed_out: bool = False
    aborted: str = ""
    missing_cli: str = ""


@dataclass
class Classified:
    kind: str                    # ok | auth | limit | transient | timeout | unknown_option | aborted | failed
    message: str = ""
    flag: str = ""
    reset_at: Optional[float] = None


def classify(o: RunOutcome) -> Classified:
    if o.missing_cli:
        return Classified("missing", o.missing_cli)
    if o.aborted:
        return Classified("aborted", o.aborted)
    if o.timed_out:
        return Classified("timeout", f"Claude Code did not finish within {int(o.seconds)} s")
    r = o.parser.result
    text_parts = []
    if r is not None:
        text_parts.append(str(r.get("result") or ""))
        for e in r.get("errors") or []:
            text_parts.append(str(e))
    retry_errors = " ".join(str(x.get("error", "")) for x in o.parser.retries)
    text = " ".join(p for p in text_parts if p) + " " + o.stderr[-2000:] + " " + retry_errors
    if r is not None and not r.get("is_error") and r.get("subtype") in (None, "success"):
        return Classified("ok")
    if r is not None and str(r.get("subtype", "")).startswith("error_max_budget"):
        return Classified("budget", "Claude Code stopped at the --max-budget-usd cap")
    m = _UNKNOWN_OPT.search(o.stderr)
    if m and r is None:
        return Classified("unknown_option", m.group(0), flag=m.group(1))
    if _AUTH.search(text):
        return Classified("auth", text.strip())
    if _LIMIT.search(text):
        return Classified("limit", text.strip(), reset_at=limit_reset_at(text))
    if _TRANSIENT.search(text):
        return Classified("transient", text.strip())
    if r is None:
        tail = o.stderr.strip().splitlines()[-1] if o.stderr.strip() else ""
        bad = f" ({o.parser.bad_lines} lines were not JSON)" if o.parser.bad_lines else ""
        return Classified("failed", f"Claude Code exited with code {o.returncode} and no result{bad}"
                                    + (f": {tail[:300]}" if tail else ""))
    sub = r.get("subtype") or "error"
    return Classified("failed", f"Claude Code ended with {sub}" + (f": {str(r.get('result'))[:300]}" if r.get("result") else ""))


# --------------------------------------------------------------------------
# The backend
# --------------------------------------------------------------------------

class ClaudeCodeLLM:
    """Same ``call`` interface as ``engine.llm.LLM``, answered by ``claude -p``."""

    backend = "claude-code"

    def __init__(self, *, model: str, effort: str, source: CodeSource, tool_log: ToolLog, costs: CostTracker,
                 set_run_message: Optional[Callable[[str], None]] = None, sleep: Callable[[float], None] = time.sleep,
                 auth: str = "auto", bare: bool = False, binary: Optional[str] = None,
                 timeout: Optional[float] = None, max_attempts: int = 6, env: Optional[dict] = None) -> None:
        self.model = resolve_model(model)
        self.effort = effort
        self.source = source
        self.log = tool_log
        self.costs = costs
        self.set_run_message = set_run_message or (lambda m: None)
        self.sleep = sleep
        self.auth = auth or "auto"
        self.bare = bare
        self.binary = binary
        self.max_attempts = max_attempts
        self.base_env = env
        try:
            self.timeout = float(timeout if timeout is not None else os.environ.get(ENV_TIMEOUT, DEFAULT_TIMEOUT))
        except ValueError:
            self.timeout = DEFAULT_TIMEOUT
        self.calls = 0
        self.notes: list[str] = []
        self.skipped_flags: list[str] = []
        self._info: Optional[ClaudeCodeInfo] = None
        self._dropped: set[str] = set()
        self._fatal = ""
        self._retry_shown = False
        self.costs.cost.source = COST_SOURCE

    # -- setup --------------------------------------------------------------------
    def info(self) -> ClaudeCodeInfo:
        if self._info is None:
            info = probe_cli(self.binary)
            if not info.path:
                raise self._die("The Claude Code CLI (`claude`) was not found; fix: install Claude Code and sign in "
                                "with `claude auth login`, or use --backend api with ANTHROPIC_API_KEY.")
            if info.error:
                raise self._die(f"Claude Code at {info.path} could not be read ({info.error}); fix: run "
                                f"`claude --help` in a terminal to see what is wrong, or reinstall Claude Code.")
            missing = info.missing_required()
            if missing:
                raise self._die(f"Claude Code {info.version or ''} at {info.path} lacks {', '.join(missing)}, which "
                                f"prtrail needs to run it read-only; fix: run `claude update`.")
            self._info = info
        return self._info

    def _die(self, msg: str) -> LLMError:
        self._fatal = msg
        return LLMError(msg)

    def manifest(self) -> dict:
        """What this backend runs with, for ``run.manifest``. Never contains secrets."""
        try:
            info = self.info()
        except LLMError as e:
            return {"backend": self.backend, "error": str(e)}
        env, notes = self._env_safe()
        argv, skipped = build_command(info, model=self.model, effort=self.effort, system_prompt="<phase prompt>",
                                      schema={"type": "object"}, auth=self.auth, bare=self.bare)
        shown = []
        for i, a in enumerate(argv[1:], 1):
            prev = argv[i - 1]
            shown.append("<schema>" if prev == "--json-schema" else a)
        return {"backend": self.backend, "cli_path": info.path, "cli_version": info.version, "auth": self.auth,
                "bare": self.bare, "flags": shown, "flags_unsupported": skipped, "env_set": sorted(SAFETY_ENV),
                "env_notes": notes, "cost_source": COST_SOURCE, "timeout_s": self.timeout}

    def _env_safe(self) -> tuple[dict, list[str]]:
        try:
            return subprocess_env(self.auth, self.base_env)
        except LLMError as e:
            return {}, [str(e)]

    # -- one subprocess ---------------------------------------------------------------
    def _run_once(self, argv: list[str], prompt: str, env: dict, parser: StreamParser) -> RunOutcome:
        root = self.source.root
        t0 = time.monotonic()
        try:
            proc = subprocess.Popen(direct_argv(argv), cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                    bufsize=1, start_new_session=(os.name == "posix"))
        except FileNotFoundError:
            return RunOutcome(parser, None, "", 0.0, missing_cli="The Claude Code CLI disappeared from "
                              f"{argv[0]}; fix: reinstall Claude Code or pass --backend api.")
        err_chunks: list[str] = []
        timed_out = threading.Event()

        def pump_err() -> None:
            assert proc.stderr is not None
            for chunk in proc.stderr:
                if sum(len(c) for c in err_chunks) < 64_000:
                    err_chunks.append(chunk)

        def feed_in() -> None:
            try:
                assert proc.stdin is not None
                proc.stdin.write(prompt)
                proc.stdin.close()
            except (BrokenPipeError, OSError, ValueError):
                pass

        def watchdog() -> None:
            timed_out.set()
            _kill(proc)

        threads = [threading.Thread(target=pump_err, daemon=True), threading.Thread(target=feed_in, daemon=True)]
        for th in threads:
            th.start()
        timer = threading.Timer(self.timeout, watchdog)
        timer.daemon = True
        timer.start()
        aborted = ""
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                ev = parser.feed(line)
                if ev is not None and ev.get("type") == "system" and ev.get("subtype") == "init" and not aborted:
                    bad = parser.forbidden_tools()
                    if bad:
                        aborted = (f"Claude Code offered tools prtrail did not allow ({', '.join(bad[:6])}), so the "
                                   f"call was stopped before the model could use them; fix: run `claude update`, and "
                                   f"check your organization's managed settings for tools or MCP servers it forces on.")
                        _kill(proc)
                        break
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            _kill(proc)
        finally:
            timer.cancel()
            for th in threads:
                th.join(timeout=5)
        return RunOutcome(parser, proc.returncode, "".join(err_chunks), time.monotonic() - t0,
                          timed_out=timed_out.is_set(), aborted=aborted)

    def _on_retry(self, ev: dict) -> None:
        delay = ev.get("retry_delay_ms")
        if isinstance(delay, (int, float)) and delay >= 1000:
            self.set_run_message(RATE_MSG.format(n=int(round(delay / 1000))).replace("provider", "Claude Code"))
            self._retry_shown = True

    # -- accounting -------------------------------------------------------------------
    def _account(self, phase: str, parser: StreamParser, seconds: float, fallback_model: str) -> tuple[float, str]:
        r = parser.result or {}
        served = parser.models[-1] if parser.models else fallback_model
        mu = r.get("modelUsage") if isinstance(r.get("modelUsage"), dict) else {}
        secs = float(r.get("duration_ms") or 0) / 1000.0 or seconds
        total = 0.0
        if mu:
            rows = []
            for m, u in mu.items():
                if not isinstance(u, dict):
                    continue
                rows.append((m, u, int(u.get("outputTokens") or 0)))
            rows.sort(key=lambda x: -x[2])
            for i, (m, u, _) in enumerate(rows):
                usage = SimpleNamespace(input_tokens=int(u.get("inputTokens") or 0),
                                        output_tokens=int(u.get("outputTokens") or 0),
                                        cache_read_input_tokens=int(u.get("cacheReadInputTokens") or 0),
                                        cache_creation_input_tokens=int(u.get("cacheCreationInputTokens") or 0))
                cost = u.get("costUSD")
                total += self.costs.add(phase, str(m), usage, secs if i == 0 else 0.0,
                                        usd=float(cost) if isinstance(cost, (int, float)) else None)
            if rows:
                served = str(rows[0][0])
            return total, served
        u = r.get("usage") if isinstance(r.get("usage"), dict) else {}
        usage = SimpleNamespace(input_tokens=int(u.get("input_tokens") or 0),
                                output_tokens=int(u.get("output_tokens") or 0),
                                cache_read_input_tokens=int(u.get("cache_read_input_tokens") or 0),
                                cache_creation_input_tokens=int(u.get("cache_creation_input_tokens") or 0))
        cost = r.get("total_cost_usd")
        if r or seconds:
            total = self.costs.add(phase, served, usage, secs,
                                   usd=float(cost) if isinstance(cost, (int, float)) else None)
        return total, served

    # -- the call -------------------------------------------------------------------------
    def call(self, *, phase: str, system: str, user: str, output_tool: dict, shared_context: Optional[str] = None,
             step_id: Optional[str] = None, model: Optional[str] = None, effort: Optional[str] = None,
             read_tools: bool = True, max_turns: int = 10, max_tokens: int = 32000) -> CallResult:
        if self._fatal:
            raise LLMError(self._fatal)
        info = self.info()
        root = self.source.root
        if not root or not os.path.isdir(root):
            raise self._die(f"The review worktree {root or '(none)'} is missing, and Claude Code reads the code from "
                            f"it; fix: start the review again with `prtrail review`.")
        model = resolve_model(model) if model else self.model
        effort = effort or self.effort
        schema = output_tool.get("input_schema") or {"type": "object"}
        env, notes = subprocess_env(self.auth, self.base_env)
        for n in notes:
            if n not in self.notes:
                self.notes.append(n)
        result = CallResult(data=None, model=model)
        attempt = 0
        schema_retries = 0
        nudge = ""
        self._retry_shown = False
        while True:
            self.costs.check()
            structured = info.supports("--json-schema") and "--json-schema" not in self._dropped
            sys_prompt = system + "\n\n" + backend_note(output_tool, structured=structured, read_tools=read_tools)
            budget_left = None
            if env.get("ANTHROPIC_API_KEY") and self.costs.budget_usd is not None:
                budget_left = max(0.01, self.costs.budget_usd - self.costs.usd)
            view = _without(info, self._dropped)
            argv, skipped = build_command(view, model=model, effort=effort, system_prompt=sys_prompt,
                                          schema=schema if structured else None, auth=self.auth, bare=self.bare,
                                          max_budget_usd=budget_left)
            if not structured:
                skipped = skipped + ["--json-schema"]
            for s in skipped:
                if s not in self.skipped_flags:
                    self.skipped_flags.append(s)
            prompt = ((shared_context + "\n\n") if shared_context else "") + user + nudge
            parser = StreamParser(root=root, log=self.log, phase=phase, step_id=step_id,
                                  nlines=lambda rel: len(self.source.lines(rel)), on_retry=self._on_retry)
            outcome = self._run_once(argv, prompt, env, parser)
            self.calls += 1
            usd, served = self._account(phase, parser, outcome.seconds, model)
            result.usd += usd
            result.model = served
            result.text += parser.text
            result.thinking += parser.thinking
            result.turns += int((parser.result or {}).get("num_turns") or 0)
            result.stop_reason = str((parser.result or {}).get("subtype") or "")
            c = classify(outcome)
            if c.kind == "ok":
                if self._retry_shown:
                    self.set_run_message("")
                    self._retry_shown = False
                r = parser.result or {}
                data = r.get("structured_output")
                if not isinstance(data, dict):
                    data = parser.structured_from_tool
                if not isinstance(data, dict):
                    data = parse_fenced_json(str(r.get("result") or "") or parser.text)
                problems = _validate(schema, data) if isinstance(data, dict) else ["no structured result"]
                if not problems:
                    result.data = data
                    return result
                schema_retries += 1
                if schema_retries > 1:
                    result.error = "output never matched the schema: " + "; ".join(problems[:4])
                    return result
                nudge = ("\n\nYour previous answer to this task had no valid result (" + "; ".join(problems[:4]) +
                         "). Answer the task again and return the complete result.")
                continue
            if c.kind == "unknown_option" and c.flag in OPTIONAL_FLAGS and c.flag not in self._dropped:
                self._dropped.add(c.flag)
                continue
            if c.kind == "unknown_option":
                raise self._die(f"Claude Code {info.version} rejected {c.flag}, which prtrail needs; fix: run "
                                f"`claude update`.")
            if c.kind in ("missing", "aborted"):
                raise self._die(c.message)
            if c.kind == "auth":
                raise self._die("Claude Code is not signed in or its sign-in was refused ("
                                + _short(c.message, 160) + "); fix: run `claude auth login` in a terminal, then "
                                "reopen the review.")
            if c.kind == "budget":
                from ..llm import BudgetExceeded
                raise BudgetExceeded(f"Budget of ${self.costs.budget_usd:.2f} reached in Claude Code.")
            attempt += 1
            if c.kind == "limit":
                now = time.time()
                if (c.reset_at and c.reset_at - now > 900) or attempt >= self.max_attempts:
                    # pause the review instead of failing every remaining step; it can be resumed later
                    from ..llm import UsageLimitReached
                    if self._retry_shown:
                        self.set_run_message("")
                        self._retry_shown = False
                    raise UsageLimitReached("Claude Code usage limit reached",
                                            reset_at=c.reset_at if c.reset_at and c.reset_at > now else None)
                wait = (c.reset_at - now + 5) if c.reset_at and c.reset_at > now else min(120.0, 5.0 * (2 ** (attempt - 1)))
            elif c.kind in ("transient", "timeout"):
                if c.kind == "timeout" and attempt >= 2:
                    raise LLMError(f"{c.message}, twice; fix: set {ENV_TIMEOUT} to more seconds or lower --effort.")
                wait = min(120.0, 5.0 * (2 ** (attempt - 1)))
            else:
                raise LLMError(c.message)
            if attempt >= self.max_attempts:
                if self._retry_shown:
                    self.set_run_message("")
                raise LLMError(f"Claude Code still failing after {attempt} tries: {_short(c.message, 200)}")
            self.set_run_message(RATE_MSG.format(n=int(round(wait))).replace("provider", "Claude Code"))
            self._retry_shown = True
            self.sleep(wait)


def _without(info: ClaudeCodeInfo, dropped: set) -> ClaudeCodeInfo:
    if not dropped:
        return info
    return ClaudeCodeInfo(path=info.path, version=info.version, flags=frozenset(info.flags - dropped),
                          efforts=info.efforts, has_auth_status=info.has_auth_status, error=info.error)


def _short(s: str, n: int) -> str:
    s = " ".join(str(s).split())
    return s if len(s) <= n else s[: n - 3] + "..."


def _kill(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except OSError:
            pass
