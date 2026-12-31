"""The ``codex`` backend: run each model call through the user's OpenAI Codex CLI (``codex exec``).

Each call starts ``codex exec --json`` as a subprocess in the review worktree (the PR head commit),
sends the prompt on stdin (``-``) and reads the JSON Lines events from stdout:

* ``item.completed`` of type ``reasoning`` and ``agent_message`` become the narration
  (``CallResult.thinking`` / ``text``); the last ``agent_message`` is the answer;
* ``item.completed`` of type ``command_execution`` is a shell command Codex ran. Codex reads code
  with commands (``sed -n 'a,bp' file``, ``nl -ba file``, ``cat``, ``head``, ``rg``), so each read-only
  command is parsed and the line ranges it printed are written to the shared ``ToolLog``. A command
  prtrail can't map to lines is logged but adds no coverage. A path outside the worktree is never
  counted, and a command that names an existing path outside the worktree stops the call when it
  starts (``item.started``), before its output can reach the model;
* ``turn.completed`` carries ``usage`` (``input_tokens``, ``cached_input_tokens``, ``output_tokens``,
  ``reasoning_output_tokens``). Cost is those tokens at OpenAI's API prices (``pricing.py``). On a
  ChatGPT plan nothing is billed per token: it draws on the plan's Codex usage limits;
* ``turn.failed`` and ``error`` carry the error message (usage limit, sign-in, network).

Structured output: ``--output-schema <file>`` with a strict version of the output tool's JSON schema
(every object closed, every property required, optional ones nullable; the nulls are removed again
before validation). ``--output-last-message <file>`` also writes the final message to a file.

Isolation, from flags and config keys the Codex docs name:

* ``--sandbox read-only`` and ``-c approval_policy="never"``: commands can't write files, and
  nothing waits for an approval. Network for commands is off in the sandbox;
* ``-c web_search="disabled"``, ``-c mcp_servers={}``, ``-c features.multi_agent=false``,
  ``-c features.hooks=false``, skills off, ``--ignore-rules``: no web search, MCP servers, sub-agents,
  hooks, skills or execpolicy rules;
* the reviewed repo's ``AGENTS.md``: ``-c project_doc_max_bytes=0``,
  ``-c project_doc_fallback_filenames=[]`` and ``-c project_root_markers=[]`` (no AGENTS.md from parent
  folders). prtrail passes the base commit's AGENTS.md itself as plain context, so the PR can't change
  its own review's instructions. The docs document the byte cap but not the value 0, so this is the
  step to check first on a real run (see docs/USAGE.md);
* ``CODEX_HOME``: with an API key (``CODEX_API_KEY``) every call runs with an empty ``CODEX_HOME`` that
  prtrail makes, so no user config, AGENTS.md, skills or hooks load. With a ChatGPT sign-in the login
  lives in the user's ``CODEX_HOME``, so prtrail keeps it and passes ``--ignore-user-config`` (the docs:
  "Do not load ``$CODEX_HOME/config.toml``. Authentication still uses ``CODEX_HOME``"). Copying the
  login elsewhere could sign the user out when its token is refreshed, so prtrail never does;
* ``--ephemeral`` and ``-c history.persistence="none"``: no session files or history written;
* ``-c shell_environment_policy.inherit="core"``: commands see only core environment variables.

Not isolated: the read-only sandbox may let a command read files outside the worktree (the docs do not
say), which is why prtrail watches the commands as they start. Codex never reports which model
answered, so the requested one is recorded.

Effort maps one to one to ``model_reasoning_effort`` (Codex accepts low, medium, high, xhigh, max).
"""

from __future__ import annotations

import atexit
import datetime as _dt
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Callable, Optional

from ..gitutil import CodeSource
from ..llm import RATE_MSG, CallResult, CostTracker, LLMError, ToolLog, _validate
from ..pricing import CODEX_DEFAULT_MODEL, resolve_model
from ...procutil import TEXT, direct_argv
from .claude_code import parse_fenced_json

ENV_BIN = "PRTRAIL_CODEX_BIN"
ENV_TIMEOUT = "PRTRAIL_CODEX_TIMEOUT"
DEFAULT_TIMEOUT = 900.0
COST_SOURCE_PLAN = "estimated at OpenAI API prices; on a ChatGPT plan it draws on plan limits"
COST_SOURCE_KEY = "from Codex token counts at OpenAI API prices"
KEY_VARS = ("CODEX_API_KEY", "OPENAI_API_KEY")

# Flags prtrail can't run Codex safely without.
REQUIRED_FLAGS = ("--json", "--sandbox", "--model", "--config")
# Used when this Codex has them; each one is extra protection or a better result.
OPTIONAL_FLAGS = ("--output-schema", "--output-last-message", "--ephemeral", "--ignore-user-config",
                  "--ignore-rules", "--color", "--cd", "--skip-git-repo-check")
EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Config overrides passed with -c on every call. Every key is in the Codex configuration reference.
SAFETY_CONFIG: tuple[tuple[str, str], ...] = (
    ("approval_policy", '"never"'),
    ("sandbox_mode", '"read-only"'),
    ("web_search", '"disabled"'),
    ("mcp_servers", "{}"),
    ("features.multi_agent", "false"),
    ("features.hooks", "false"),
    ("skills.bundled.enabled", "false"),
    ("skills.include_instructions", "false"),
    ("project_doc_max_bytes", "0"),
    ("project_doc_fallback_filenames", "[]"),
    ("project_root_markers", "[]"),
    ("history.persistence", '"none"'),
    ("check_for_update_on_startup", "false"),
    ("shell_environment_policy.inherit", '"core"'),
    ("hide_agent_reasoning", "false"),
    ("model_reasoning_summary", '"auto"'),
)
# Item types that mean Codex used something prtrail did not allow.
FORBIDDEN_ITEMS = ("mcp_tool_call", "web_search", "collab_tool_call")


# --------------------------------------------------------------------------
# Finding the CLI and what it supports
# --------------------------------------------------------------------------

@dataclass
class CodexInfo:
    path: Optional[str]
    version: str = ""
    flags: frozenset = frozenset()
    error: str = ""

    @property
    def found(self) -> bool:
        return bool(self.path) and not self.error

    def supports(self, flag: str) -> bool:
        return flag in self.flags

    def missing_required(self) -> list[str]:
        return [f for f in REQUIRED_FLAGS if f not in self.flags]


_PROBE_CACHE: dict[str, CodexInfo] = {}


def find_binary(env: Optional[dict] = None) -> Optional[str]:
    """``$PRTRAIL_CODEX_BIN`` when set (a path, or a name on PATH), else ``codex`` on PATH."""
    env = os.environ if env is None else env
    want = env.get(ENV_BIN, "").strip()
    if want:
        if os.sep in want or (os.altsep and os.altsep in want):
            return want if os.path.isfile(want) and os.access(want, os.X_OK) else None
        return shutil.which(want, path=env.get("PATH"))
    return shutil.which("codex", path=env.get("PATH"))


def parse_help(text: str) -> frozenset:
    """Long flags named in ``codex exec --help``."""
    return frozenset(re.findall(r"(?<![\w-])(--[a-zA-Z][a-zA-Z0-9-]*)", text))


def _run_quiet(argv: list[str], timeout: float = 20.0, env: Optional[dict] = None) -> tuple[int, str, str]:
    try:
        res = subprocess.run(direct_argv(argv), capture_output=True, timeout=timeout, env=env, **TEXT,
                             stdin=subprocess.DEVNULL)
        return res.returncode, res.stdout, res.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]} did not answer within {int(timeout)} s"
    except OSError as e:
        return 127, "", str(e)


def probe_cli(binary: Optional[str] = None, *, refresh: bool = False) -> CodexInfo:
    """Find ``codex``, read its version and ``codex exec --help`` once (cached per path). Never calls a model."""
    path = binary or find_binary()
    if not path:
        return CodexInfo(path=None, error="not found")
    if not refresh and path in _PROBE_CACHE:
        return _PROBE_CACHE[path]
    code, out, err = _run_quiet([path, "--version"])
    version = (out or err).strip().splitlines()[0].strip() if (out or err).strip() else ""
    version = re.sub(r"^codex(-cli)?\s+", "", version, flags=re.I)
    hcode, hout, herr = _run_quiet([path, "exec", "--help"])
    help_text = hout or herr
    if hcode != 0 and not help_text.strip():
        info = CodexInfo(path=path, version=version, error=f"`codex exec --help` failed: {herr.strip()[:200]}")
    else:
        flags = parse_help(help_text)
        if re.search(r"(?<![\w-])-c, --config", help_text):
            flags = flags | {"--config"}
        info = CodexInfo(path=path, version=version, flags=flags)
    _PROBE_CACHE[path] = info
    return info


@dataclass
class AuthStatus:
    logged_in: Optional[bool]          # None: could not tell
    method: str = ""                   # "ChatGPT", "API key", ... never the key itself
    detail: str = ""


def login_status(info: CodexInfo, env: Optional[dict] = None) -> AuthStatus:
    """``codex login status``: a local check, no model call. Its output can hold a masked key, so only the
    kind of sign-in is kept, never the text."""
    if not info.found:
        return AuthStatus(False, detail="Codex CLI not found")
    code, out, err = _run_quiet([info.path, "login", "status"], env=env)  # type: ignore[list-item]
    text = (out + "\n" + err).strip()
    low = text.lower()
    if "not logged in" in low:
        return AuthStatus(False, detail="not signed in")
    if code == 0:
        if "chatgpt" in low:
            method = "ChatGPT"
        elif "api key" in low:
            method = "API key"
        elif "access token" in low:
            method = "access token"
        else:
            method = ""
        return AuthStatus(True, method=method, detail="signed in")
    if "unrecognized subcommand" in low or "unexpected argument" in low:
        return AuthStatus(None, detail="this Codex has no `codex login status`; sign-in can't be checked")
    return AuthStatus(None, detail=f"`codex login status` gave no answer prtrail can read (exit {code})")


def map_effort(effort: Optional[str]) -> Optional[str]:
    """prtrail effort names are Codex's ``model_reasoning_effort`` values."""
    if not effort:
        return None
    return effort if effort in EFFORTS else "medium"


# --------------------------------------------------------------------------
# Auth, environment and command
# --------------------------------------------------------------------------

_HOMES: list[str] = []


def _cleanup_homes() -> None:
    for h in _HOMES:
        shutil.rmtree(h, ignore_errors=True)


atexit.register(_cleanup_homes)


def private_home() -> str:
    """An empty ``CODEX_HOME`` for one review, removed when prtrail exits."""
    h = tempfile.mkdtemp(prefix="prtrail-codex-home-")
    _HOMES.append(h)
    return h


def uses_api_key(auth: str, env: Optional[dict] = None) -> bool:
    env = os.environ if env is None else env
    if auth == "api-key":
        return True
    if auth == "subscription":
        return False
    return bool(env.get("CODEX_API_KEY"))


def subprocess_env(auth: str, base: Optional[dict] = None, home: Optional[str] = None) -> tuple[dict, list[str]]:
    """The environment for ``codex``: inherited, plus the auth choice.

    ``subscription`` removes ``CODEX_API_KEY`` and ``OPENAI_API_KEY`` for Codex only, so it uses the
    signed-in login. ``api-key`` passes ``CODEX_API_KEY`` (or ``OPENAI_API_KEY`` as ``CODEX_API_KEY``) and
    points ``CODEX_HOME`` at ``home``, an empty folder. ``auto`` is ``api-key`` when ``CODEX_API_KEY`` is
    set, else the signed-in login. Nothing secret is ever put in the arguments.
    """
    env = dict(os.environ if base is None else base)
    notes: list[str] = []
    if uses_api_key(auth, env):
        key = env.get("CODEX_API_KEY") or env.get("OPENAI_API_KEY")
        if not key:
            raise LLMError("--auth api-key needs CODEX_API_KEY or OPENAI_API_KEY; fix: run "
                           "`export CODEX_API_KEY=sk-...` or use --auth subscription.")
        env.pop("OPENAI_API_KEY", None)
        env["CODEX_API_KEY"] = key
        if home:
            env["CODEX_HOME"] = home
        notes.append("Codex uses your OpenAI API key, billed to that key, with an empty CODEX_HOME made for this "
                     "review, so none of your Codex config, AGENTS.md, skills or hooks load.")
    else:
        dropped = [k for k in KEY_VARS if env.pop(k, None)]
        if dropped:
            notes.append(f"{' and '.join(dropped)} removed for Codex only, so it uses your signed-in Codex login.")
    return env, notes


def build_command(info: CodexInfo, *, model: str, effort: Optional[str], root: str,
                  schema_path: Optional[str], out_path: Optional[str], user_home: bool) -> tuple[list[str], list[str]]:
    """The ``codex exec`` argv for one call (the prompt goes to stdin) and the optional flags it skipped."""
    skipped: list[str] = []

    def opt(flag: str) -> bool:
        if info.supports(flag):
            return True
        skipped.append(flag)
        return False

    argv = [info.path or "codex", "exec", "--json", "--sandbox", "read-only", "--model", model]
    if opt("--ephemeral"):
        argv.append("--ephemeral")
    if opt("--ignore-user-config"):
        argv.append("--ignore-user-config")  # CodexLLM refuses to run on the user's CODEX_HOME without it
    if opt("--ignore-rules"):
        argv.append("--ignore-rules")
    if opt("--color"):
        argv += ["--color", "never"]
    if opt("--cd"):
        argv += ["--cd", root]
    if not os.path.exists(os.path.join(root, ".git")) and opt("--skip-git-repo-check"):
        argv.append("--skip-git-repo-check")
    for k, v in SAFETY_CONFIG:
        argv += ["-c", f"{k}={v}"]
    mapped = map_effort(effort)
    if mapped:
        argv += ["-c", f'model_reasoning_effort="{mapped}"']
    if schema_path and opt("--output-schema"):
        argv += ["--output-schema", schema_path]
    if out_path and opt("--output-last-message"):
        argv += ["--output-last-message", out_path]
    argv.append("-")
    return argv, skipped


def backend_note(output_tool: dict, *, structured: bool, read_tools: bool) -> str:
    """Appended to the phase instructions: how reading code and the final answer work in Codex."""
    name = output_tool.get("name", "the report tool")
    tools = ("Your current directory is the repository at the PR head commit. Read code only with shell commands "
             "that read: `sed -n 'START,ENDp' path` for a line range (preferred, at most 400 lines at a time), "
             "`nl -ba path | sed -n 'START,ENDp'`, `rg -n PATTERN path` to search, `rg --files` to list files. Use "
             "these wherever these instructions mention read_file, grep, list_files or find_symbol (to find a "
             "definition, search for `def name`, `class Name` or `function name`). Use paths relative to the "
             "current directory and never read outside it. You cannot change files or reach the network.") \
        if read_tools else "Answer from the material given; do not run commands for this task."
    if structured:
        out = (f"Where these instructions say to call {name}, give those same fields as your final message: one "
               f"JSON object that matches the output schema. That final message is your only answer.")
    else:
        out = (f"Where these instructions say to call {name}, end your final message with one fenced ```json block "
               f"holding an object with that tool's fields, matching this JSON schema, and nothing after it: "
               f"{json.dumps(output_tool.get('input_schema', {}), separators=(',', ':'))}")
    return f"How this session works:\n- {tools}\n- {out}"


# --------------------------------------------------------------------------
# Strict output schema
# --------------------------------------------------------------------------

def strict_schema(schema: Any) -> Any:
    """The schema in the strict form OpenAI structured outputs need: every object has
    ``additionalProperties: false`` and lists every property as required; a property that was optional
    becomes nullable, so the model can still leave it out by answering null."""
    if not isinstance(schema, dict):
        return schema
    out: dict = {}
    for k, v in schema.items():
        if k in ("default", "examples"):
            continue
        if k == "properties" and isinstance(v, dict):
            out[k] = {name: strict_schema(sub) for name, sub in v.items()}
        elif k in ("items", "additionalProperties", "not") and isinstance(v, dict):
            out[k] = strict_schema(v)
        elif k in ("anyOf", "oneOf", "allOf", "prefixItems") and isinstance(v, list):
            out[k] = [strict_schema(x) for x in v]
        else:
            out[k] = v
    t = out.get("type")
    if t == "object" or (isinstance(t, list) and "object" in t) or isinstance(out.get("properties"), dict):
        props = out.get("properties") or {}
        required = set(schema.get("required") or [])
        out["properties"] = {k: (v if k in required else _nullable(v)) for k, v in props.items()}
        out["required"] = list(props)
        out["additionalProperties"] = False
    return out


def _nullable(s: Any) -> Any:
    if not isinstance(s, dict):
        return s
    s = dict(s)
    t = s.get("type")
    if isinstance(t, str) and t != "null":
        s["type"] = [t, "null"]
    elif isinstance(t, list) and "null" not in t:
        s["type"] = t + ["null"]
    if "enum" in s and None not in s["enum"]:
        s["enum"] = list(s["enum"]) + [None]
    return s


def strip_nulls(data: Any, schema: Any) -> Any:
    """Remove the nulls ``strict_schema`` made the model write for properties it was free to leave out."""
    if isinstance(data, list):
        items = schema.get("items") if isinstance(schema, dict) else None
        return [strip_nulls(x, items) for x in data]
    if not isinstance(data, dict) or not isinstance(schema, dict):
        return data
    props = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    out = {}
    for k, v in data.items():
        if v is None and k not in required:
            continue
        out[k] = strip_nulls(v, props.get(k))
    return out


# --------------------------------------------------------------------------
# Reading shell commands for coverage
# --------------------------------------------------------------------------

_SHELLS = ("bash", "sh", "zsh", "dash")
_SEPARATORS = ("&&", "||", ";", "\n", "&")
_LISTERS = ("ls", "find", "tree", "fd", "fdfind")
_SEARCHERS = ("rg", "grep", "egrep", "fgrep", "ag", "git-grep")


def unwrap_shell(command: Any) -> str:
    """The script inside ``bash -lc '...'`` (Codex reports commands that way), else the command itself."""
    if isinstance(command, list):
        parts = [str(x) for x in command]
    else:
        try:
            parts = shlex.split(str(command))
        except ValueError:
            return str(command)
    if len(parts) >= 3 and os.path.basename(parts[0]) in _SHELLS and parts[1] in ("-lc", "-c", "-l", "-ic"):
        idx = 2 if parts[1] != "-l" else 3
        return parts[idx] if idx < len(parts) else ""
    return " ".join(shlex.quote(p) for p in parts)


def split_script(script: str) -> list[list[list[str]]]:
    """``a | b && c`` as ``[[a, b], [c]]``: command lists separated by ``&&``, ``;``, ``||``, each a pipeline."""
    lex = shlex.shlex(script, posix=True, punctuation_chars=";&|")
    lex.whitespace_split = True
    lex.commenters = ""
    out: list[list[list[str]]] = [[[]]]
    try:
        for tok in lex:
            if tok in _SEPARATORS or tok in ("&&", "||", ";;"):
                out.append([[]])
            elif tok == "|":
                out[-1].append([])
            elif tok in ("|&",):
                out[-1].append([])
            else:
                out[-1][-1].append(tok)
    except ValueError:
        return []
    return [[c for c in (_drop_redirects(x) for x in pipe) if c] for pipe in out if any(pipe)]


_REDIRECT = re.compile(r"^(\d*|&)(>>?|<<?|>&|<&)(.*)$")


def _drop_redirects(argv: list[str]) -> list[str]:
    """``rg x 2>/dev/null`` as ``rg x``: redirections are not arguments."""
    out = []
    skip = False
    for a in argv:
        if skip:
            skip = False
            continue
        m = _REDIRECT.match(a)
        if m:
            skip = not m.group(3)
            continue
        out.append(a)
    return out


def _positional(argv: list[str], with_value: tuple = ()) -> list[str]:
    """Arguments that are not options. Options in ``with_value`` take the next argument."""
    out = []
    skip = False
    for a in argv[1:]:
        if skip:
            skip = False
            continue
        if a == "--":
            continue
        if a.startswith("-") and len(a) > 1:
            if a in with_value:
                skip = True
            continue
        out.append(a)
    return out


_SED_RANGE = re.compile(r"^\s*(\d+)\s*(?:,\s*(\d+|\$)\s*)?p\s*;?\s*(?:\d*\s*q)?\s*$")


def _sed_range(script: str) -> Optional[tuple[int, Optional[int]]]:
    m = _SED_RANGE.match(script or "")
    if not m:
        return None
    a = int(m.group(1))
    b = m.group(2)
    return a, (None if b == "$" else int(b) if b else a)


def _count(argv: list[str], default: int) -> int:
    for i, a in enumerate(argv[1:], 1):
        if a in ("-n", "--lines") and i + 1 < len(argv):
            v = argv[i + 1].lstrip("+")
            return int(v) if v.isdigit() else default
        if a.startswith("--lines="):
            v = a.split("=", 1)[1].lstrip("+")
            return int(v) if v.isdigit() else default
        if re.fullmatch(r"-n\d+", a):
            return int(a[2:])
        if re.fullmatch(r"-\d+", a):
            return int(a[1:])
    return default


@dataclass
class Read:
    path: str              # as written in the command, relative to ``cwd``
    cwd: str
    start: int
    end: Optional[int]     # None: to the end of the file
    from_tail: int = 0     # tail -n N: the last N lines


@dataclass
class ParsedCommand:
    reads: list[Read]
    greps: list[tuple[str, str]]       # (pattern, where)
    lists: list[str]
    other: list[str]                   # command names prtrail can't map to lines
    paths: list[tuple[str, str]]       # every path-like argument, with the cwd it is relative to


def parse_command(command: Any, cwd: str) -> ParsedCommand:
    """What a shell command read, as far as prtrail can tell without running it."""
    pc = ParsedCommand([], [], [], [], [])
    script = unwrap_shell(command)
    for pipe in split_script(script):
        src: Optional[list[Read]] = None
        for argv in pipe:
            while argv and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*", argv[0]):
                argv = argv[1:]  # VAR=value prefix
            if not argv:
                continue
            name = os.path.basename(argv[0])
            if name == "cd":
                target = argv[1] if len(argv) > 1 else "~"
                pc.paths.append((target, cwd))
                cwd = os.path.normpath(os.path.join(cwd, os.path.expanduser(target)))
                src = None
                continue
            if name in ("cat", "nl", "bat", "less", "more"):
                files = _positional(argv, ("-s", "-v", "-w", "-b", "-n", "--style", "--language", "-l"))
                pc.paths += [(f, cwd) for f in files]
                src = [Read(f, cwd, 1, None) for f in files] if files else src
            elif name == "sed":
                args = argv[1:]
                if "-n" not in args and not any(a.startswith("-n") for a in args):
                    pc.other.append(name)
                    src = None
                    continue
                script_arg = None
                files = []
                i = 0
                while i < len(args):
                    a = args[i]
                    if a in ("-e", "--expression") and i + 1 < len(args):
                        script_arg = args[i + 1]
                        i += 2
                        continue
                    if a.startswith("-"):
                        i += 1
                        continue
                    if script_arg is None:
                        script_arg = a
                    else:
                        files.append(a)
                    i += 1
                rng = _sed_range(script_arg or "")
                pc.paths += [(f, cwd) for f in files]
                if rng is None:
                    pc.other.append(name)
                    src = None
                elif files:
                    src = [Read(f, cwd, rng[0], rng[1]) for f in files] if len(files) == 1 else None
                else:
                    src = _restrict(src, rng[0], rng[1])
            elif name == "head":
                n = _count(argv, 10)
                files = _positional(argv, ("-n", "-c", "--lines", "--bytes"))
                files = [f for f in files if not f.isdigit()]
                pc.paths += [(f, cwd) for f in files]
                if files:
                    src = [Read(files[0], cwd, 1, n)] if len(files) == 1 else None
                else:
                    src = _restrict(src, 1, n)
            elif name == "tail":
                n = _count(argv, 10)
                files = _positional(argv, ("-n", "-c", "--lines", "--bytes"))
                files = [f for f in files if not f.lstrip("+").isdigit()]
                pc.paths += [(f, cwd) for f in files]
                if len(files) == 1 and src is None:
                    src = [Read(files[0], cwd, 1, None, from_tail=n)]
                else:
                    src = None
            elif name in _SEARCHERS or (name == "git" and len(argv) > 1 and argv[1] == "grep"):
                a = argv[1:] if name != "git" else argv[2:]
                if name == "rg" and "--files" in a:
                    where = [x for x in _positional(["rg"] + a, ("-g", "--glob", "-t", "--type")) if x]
                    pc.paths += [(w, cwd) for w in where]
                    pc.lists.append(" ".join(where) or ".")
                else:
                    pos = _positional([name] + a, ("-e", "-g", "--glob", "-t", "--type", "-A", "-B", "-C", "-m",
                                                   "--max-count", "--include", "--exclude", "-f"))
                    pattern = ""
                    if "-e" in a and a.index("-e") + 1 < len(a):
                        pattern = a[a.index("-e") + 1]
                        where = pos
                    else:
                        pattern = pos[0] if pos else ""
                        where = pos[1:]
                    pc.paths += [(w, cwd) for w in where]
                    pc.greps.append((pattern, " ".join(where) or "."))
                src = None
            elif name in _LISTERS:
                where = _positional(argv, ("-name", "-type", "-maxdepth", "-path", "-iname", "-L", "-I"))
                where = [w for w in where if not w.startswith(("*", "("))]
                pc.paths += [(w, cwd) for w in where]
                pc.lists.append(" ".join(where) or ".")
                src = None
            elif name in ("wc", "sort", "uniq", "cut", "awk", "tr", "xargs", "jq", "python", "python3", "node"):
                pc.other.append(name)
                pc.paths += [(f, cwd) for f in _positional(argv) if "/" in f or f.startswith(("~", "."))]
                src = None
            elif name in ("echo", "printf", "true", "pwd", "git"):
                if name == "git":
                    pc.other.append("git " + (argv[1] if len(argv) > 1 else ""))
                src = None
            else:
                pc.other.append(name)
                pc.paths += [(f, cwd) for f in _positional(argv) if "/" in f or f.startswith(("~", "."))]
                src = None
        if src:
            pc.reads.extend(src)
    return pc


def _restrict(src: Optional[list[Read]], a: int, b: Optional[int]) -> Optional[list[Read]]:
    """Lines ``a..b`` of what flows through a pipe, when it is one file (``nl -ba f | sed -n '10,40p'``)."""
    if not src or len(src) != 1 or src[0].from_tail:
        return None
    r = src[0]
    start = r.start + a - 1
    end = None if b is None else r.start + b - 1
    if r.end is not None:
        end = r.end if end is None else min(end, r.end)
    return [Read(r.path, r.cwd, start, end)]


def outside_paths(command: Any, cwd: str, root: str) -> list[str]:
    """Paths a command names that exist on disk outside the worktree (``~/.ssh``, ``/etc``, ``../other``).
    A pattern like ``/api/users`` that is not a real path is not counted."""
    real_root = os.path.realpath(root)
    out = []
    for p, base in parse_command(command, cwd).paths:
        if not p or p.startswith("-"):
            continue
        if "$" in p:
            if re.search(r"\$\{?(HOME|USER|PWD|OLDPWD|TMPDIR)\b", p):
                out.append(p)
            continue
        full = os.path.expanduser(p)
        full = full if os.path.isabs(full) else os.path.join(base, full)
        real = os.path.realpath(full)
        inside = real == real_root or real.startswith(real_root + os.sep)
        if not inside and os.path.exists(real):
            out.append(p)
    return out


# --------------------------------------------------------------------------
# JSONL parsing
# --------------------------------------------------------------------------

class EventParser:
    """Reads ``codex exec --json`` lines for one call and fills the tool log."""

    def __init__(self, *, root: str, log: ToolLog, phase: str, step_id: Optional[str],
                 nlines: Optional[Callable[[str], int]] = None) -> None:
        self.root = root
        self.real_root = os.path.realpath(root)
        self.log = log
        self.phase = phase
        self.step_id = step_id
        self.nlines = nlines
        self.thread_id = ""
        self.messages: list[str] = []
        self.thinking: list[str] = []
        self.usage: dict = {}
        self.turns = 0
        self.completed = False
        self.failed = ""
        self.errors: list[str] = []
        self.bad_lines = 0
        self.refused: list[str] = []
        self.forbidden: list[str] = []
        self.outside: list[str] = []
        self.commands = 0

    @property
    def text(self) -> str:
        return "\n\n".join(self.messages[:-1]) if len(self.messages) > 1 else ""

    @property
    def final_message(self) -> str:
        return self.messages[-1] if self.messages else ""

    def rel_path(self, p: str, cwd: Optional[str] = None) -> Optional[str]:
        """Path relative to the worktree, or None when it is outside (symlinks resolved)."""
        if not isinstance(p, str) or not p.strip():
            return None
        p = os.path.expanduser(p.strip())
        full = p if os.path.isabs(p) else os.path.join(cwd or self.root, p)
        real = os.path.realpath(full)
        if real == self.real_root:
            return "."
        if real.startswith(self.real_root + os.sep):
            return os.path.relpath(real, self.real_root).replace(os.sep, "/")
        return None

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
        if t == "thread.started":
            self.thread_id = str(ev.get("thread_id") or "")
        elif t == "turn.started":
            self.turns += 1
        elif t == "turn.completed":
            self.completed = True
            u = ev.get("usage")
            if isinstance(u, dict):
                for k, v in u.items():
                    if isinstance(v, (int, float)):
                        self.usage[k] = self.usage.get(k, 0) + int(v)
        elif t == "turn.failed":
            err = ev.get("error") or {}
            self.failed = str(err.get("message") if isinstance(err, dict) else err) or "turn failed"
        elif t == "error":
            self.errors.append(str(ev.get("message") or ""))
        elif t in ("item.started", "item.updated", "item.completed"):
            item = ev.get("item") if isinstance(ev.get("item"), dict) else {}
            it = str(item.get("type") or "")
            if it in FORBIDDEN_ITEMS and it not in self.forbidden:
                self.forbidden.append(it if it != "mcp_tool_call" else
                                      f"mcp_tool_call {item.get('server', '')}/{item.get('tool', '')}".strip())
            elif it == "command_execution" and t == "item.started":
                bad = outside_paths(item.get("command", ""), self.root, self.root)
                for b in bad:
                    if b not in self.outside:
                        self.outside.append(b)
            elif t == "item.completed":
                if it == "agent_message" and item.get("text"):
                    self.messages.append(str(item["text"]))
                elif it == "reasoning" and item.get("text"):
                    self.thinking.append(str(item["text"]))
                elif it == "command_execution":
                    self.commands += 1
                    self._log_command(item)
                elif it == "file_change":
                    self.log.add(phase=self.phase, step_id=self.step_id, tool="refused",
                                 detail="file change attempted in the read-only sandbox")
                elif it == "error" and item.get("message"):
                    self.errors.append(str(item["message"]))
        return ev

    def _log_command(self, item: dict) -> None:
        cmd = item.get("command", "")
        status = str(item.get("status") or "")
        code = item.get("exit_code")
        shown = _short(unwrap_shell(cmd), 160)
        if status in ("failed", "declined") or (isinstance(code, int) and code not in (0, 1)):
            self.log.add(phase=self.phase, step_id=self.step_id, tool="denied", detail=f"{shown} ({status or code})")
            return
        pc = parse_command(cmd, self.root)
        out = str(item.get("aggregated_output") or "")
        for r in pc.reads:
            if code not in (0, None):
                break
            rel = self.rel_path(r.path, r.cwd)
            if rel is None or rel == ".":
                self.refused.append(r.path)
                self.log.add(phase=self.phase, step_id=self.step_id, tool="refused",
                             detail=f"read outside the review worktree: {r.path[:200]}")
                continue
            n = self.nlines(rel) if self.nlines is not None else 0
            start, end = r.start, r.end
            if r.from_tail:
                if not n:
                    continue
                start, end = max(1, n - r.from_tail + 1), n
            if end is None:
                end = n or start + max(0, len(out.splitlines()) - 1)
            if n:
                end = min(end, n)
            if end < start:
                continue
            self.log.add(phase=self.phase, step_id=self.step_id, tool="read_file", path=rel, start=start, end=end)
        hits = len([x for x in out.splitlines() if x.strip()])
        for pat, where in pc.greps:
            self.log.add(phase=self.phase, step_id=self.step_id, tool="grep", detail=f"{pat} in {where}", end=hits)
        for where in pc.lists:
            self.log.add(phase=self.phase, step_id=self.step_id, tool="list_files", detail=where, end=hits)
        if not (pc.reads or pc.greps or pc.lists):
            self.log.add(phase=self.phase, step_id=self.step_id, tool="command", detail=shown)


# --------------------------------------------------------------------------
# Results and errors
# --------------------------------------------------------------------------

_AUTH = re.compile(r"not logged in|log ?in again|please (re-?)?log ?in|run `?codex login|unauthori[sz]ed|\b401\b|"
                   r"invalid api key|incorrect api key|invalid_api_key|refresh token|token (has )?expired|"
                   r"authentication (failed|required)", re.I)
_LIMIT = re.compile(r"usage limit|hit your (usage )?limit|rate[_ ]limit|too many requests|\b429\b|quota|"
                    r"limit reached|out of credits", re.I)
_TRANSIENT = re.compile(r"stream disconnected|reconnecting|overloaded|\b50[0234]\b|server[_ ]error|"
                        r"internal server error|timed? ?out|connection (error|reset|refused)|"
                        r"temporarily unavailable|service unavailable", re.I)
_UNKNOWN_OPT = re.compile(r"unexpected argument '(--?[\w-]+)'|unrecognized (?:option|argument) '(--?[\w-]+)'", re.I)


def limit_reset_at(text: str, now: Optional[float] = None) -> Optional[float]:
    """Unix time a Codex usage limit resets, when the message says (``try again at Mar 20th, 2027 3:36 PM``
    in local time, or ``try again in 2 hours 5 minutes``)."""
    now = time.time() if now is None else now
    text = text or ""
    m = re.search(r"try again in\s+((?:\d+\s*(?:days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)\b"
                  r"[\s,]*(?:and\s+)?)+)", text, re.I)
    if m:
        secs = 0
        for n, unit in re.findall(r"(\d+)\s*([a-z]+)", m.group(1), re.I):
            u = unit.lower()
            mult = 86400 if u.startswith("d") else 3600 if u.startswith("h") else 60 if u.startswith("m") else 1
            secs += int(n) * mult
        return now + secs if secs else None
    m = re.search(r"try again at\s+(.+?)(?:\.\s|\.$|$|\n)", text, re.I)
    if not m:
        return None
    raw = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", m.group(1).strip().rstrip("."))
    raw = re.sub(r"\s+", " ", raw)
    for fmt in ("%b %d, %Y %I:%M %p", "%B %d, %Y %I:%M %p", "%b %d %Y %I:%M %p", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            return _dt.datetime.strptime(raw, fmt).timestamp()
        except ValueError:
            continue
    for fmt in ("%I:%M %p", "%H:%M"):
        try:
            t = _dt.datetime.strptime(raw, fmt).time()
        except ValueError:
            continue
        today = _dt.datetime.fromtimestamp(now)
        at = today.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
        if at.timestamp() <= now:
            at += _dt.timedelta(days=1)
        return at.timestamp()
    return None


@dataclass
class RunOutcome:
    parser: EventParser
    returncode: Optional[int]
    stderr: str
    seconds: float
    timed_out: bool = False
    aborted: str = ""
    missing_cli: str = ""


@dataclass
class Classified:
    kind: str                    # ok | auth | limit | transient | timeout | unknown_option | aborted | missing | failed
    message: str = ""
    flag: str = ""
    reset_at: Optional[float] = None


def classify(o: RunOutcome) -> Classified:
    if o.missing_cli:
        return Classified("missing", o.missing_cli)
    if o.aborted:
        return Classified("aborted", o.aborted)
    if o.timed_out:
        return Classified("timeout", f"Codex did not finish within {int(o.seconds)} s")
    p = o.parser
    if p.completed and not p.failed:
        return Classified("ok")
    text = " ".join([p.failed] + p.errors[-5:] + [o.stderr[-2000:]]).strip()
    m = _UNKNOWN_OPT.search(o.stderr)
    if m and not p.turns:
        flag = m.group(1) or m.group(2)
        return Classified("unknown_option", m.group(0), flag=flag)
    if _AUTH.search(text):
        return Classified("auth", text)
    if _LIMIT.search(text):
        return Classified("limit", text, reset_at=limit_reset_at(text))
    if _TRANSIENT.search(text):
        return Classified("transient", text)
    if not p.turns and not p.failed:
        tail = o.stderr.strip().splitlines()[-1] if o.stderr.strip() else ""
        bad = f" ({p.bad_lines} lines were not JSON)" if p.bad_lines else ""
        return Classified("failed", f"Codex exited with code {o.returncode} and no result{bad}"
                                    + (f": {tail[:300]}" if tail else ""))
    return Classified("failed", "Codex ended the turn with an error" + (f": {_short(text, 300)}" if text else ""))


# --------------------------------------------------------------------------
# The backend
# --------------------------------------------------------------------------

class CodexLLM:
    """Same ``call`` interface as ``engine.llm.LLM``, answered by ``codex exec``."""

    backend = "codex"

    def __init__(self, *, model: str, effort: str, source: CodeSource, tool_log: ToolLog, costs: CostTracker,
                 set_run_message: Optional[Callable[[str], None]] = None, sleep: Callable[[float], None] = time.sleep,
                 auth: str = "auto", binary: Optional[str] = None, timeout: Optional[float] = None,
                 max_attempts: int = 6, env: Optional[dict] = None, **_: Any) -> None:
        self.model = resolve_model(model) if model else CODEX_DEFAULT_MODEL
        self.effort = effort
        self.source = source
        self.log = tool_log
        self.costs = costs
        self.set_run_message = set_run_message or (lambda m: None)
        self.sleep = sleep
        self.auth = auth or "auto"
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
        self._info: Optional[CodexInfo] = None
        self._dropped: set[str] = set()
        self._fatal = ""
        self._retry_shown = False
        self._home: Optional[str] = None
        self.api_key = uses_api_key(self.auth, self.base_env)
        self.costs.cost.source = COST_SOURCE_KEY if self.api_key else COST_SOURCE_PLAN

    # -- setup --------------------------------------------------------------------
    def info(self) -> CodexInfo:
        if self._info is None:
            info = probe_cli(self.binary)
            if not info.path:
                raise self._die("The Codex CLI (`codex`) was not found; fix: install Codex (`npm install -g "
                                "@openai/codex`) and sign in with `codex login`, or use another backend.")
            if info.error:
                raise self._die(f"Codex at {info.path} could not be read ({info.error}); fix: run `codex exec --help` "
                                f"in a terminal to see what is wrong, or reinstall Codex.")
            missing = info.missing_required()
            if not self.api_key and not info.supports("--ignore-user-config"):
                missing.append("--ignore-user-config")
            if missing:
                raise self._die(f"Codex {info.version or ''} at {info.path} lacks {', '.join(missing)}, which prtrail "
                                f"needs to run it read-only without your Codex config; fix: update Codex "
                                f"(`npm install -g @openai/codex@latest`).")
            self._info = info
        return self._info

    def _die(self, msg: str) -> LLMError:
        self._fatal = msg
        return LLMError(msg)

    def home(self) -> Optional[str]:
        """The private CODEX_HOME, with an API key only (a ChatGPT login lives in the user's own)."""
        if self.api_key and self._home is None:
            self._home = private_home()
        return self._home

    def _env(self) -> tuple[dict, list[str]]:
        return subprocess_env(self.auth, self.base_env, home=self.home())

    def manifest(self) -> dict:
        """What this backend runs with, for ``run.manifest``. Never contains secrets."""
        try:
            info = self.info()
        except LLMError as e:
            return {"backend": self.backend, "error": str(e)}
        try:
            _, notes = self._env()
        except LLMError as e:
            notes = [str(e)]
        argv, skipped = build_command(info, model=self.model, effort=self.effort, root="<worktree>",
                                      schema_path="<schema>", out_path="<answer>", user_home=not self.api_key)
        return {"backend": self.backend, "cli_path": info.path, "cli_version": info.version, "auth": self.auth,
                "uses_api_key": self.api_key,
                "codex_home": "empty, made for this review" if self.api_key else "yours, with --ignore-user-config",
                "flags": argv[1:], "flags_unsupported": skipped, "env_notes": notes,
                "cost_source": self.costs.cost.source, "timeout_s": self.timeout}

    # -- one subprocess ---------------------------------------------------------------
    def _run_once(self, argv: list[str], prompt: str, env: dict, parser: EventParser) -> RunOutcome:
        root = self.source.root
        t0 = time.monotonic()
        try:
            proc = subprocess.Popen(direct_argv(argv), cwd=root, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace",
                                    bufsize=1, start_new_session=(os.name == "posix"))
        except FileNotFoundError:
            return RunOutcome(parser, None, "", 0.0, missing_cli="The Codex CLI disappeared from "
                              f"{argv[0]}; fix: reinstall Codex or pick another backend.")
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
                parser.feed(line)
                if parser.forbidden and not aborted:
                    aborted = (f"Codex used something prtrail did not allow ({', '.join(parser.forbidden[:4])}), so "
                               f"the call was stopped; fix: update Codex, and check any managed Codex config your "
                               f"organization sets for MCP servers or web search it forces on.")
                elif parser.outside and not aborted:
                    aborted = (f"Codex started a command that reads outside the review worktree "
                               f"({', '.join(_short(x, 80) for x in parser.outside[:3])}), so the call was stopped "
                               f"before its output reached the model; fix: review again, or use another backend if "
                               f"this repeats.")
                if aborted:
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

    # -- accounting -------------------------------------------------------------------
    def _account(self, phase: str, parser: EventParser, seconds: float, model: str) -> float:
        u = parser.usage
        if not u and not seconds:
            return 0.0
        total_in = int(u.get("input_tokens") or 0)
        cached = int(u.get("cached_input_tokens") or 0)
        cache_write = int(u.get("cache_write_input_tokens") or 0)
        # OpenAI counts cached tokens inside input_tokens; output_tokens already includes reasoning tokens
        usage = SimpleNamespace(input_tokens=max(0, total_in - cached - cache_write),
                                output_tokens=int(u.get("output_tokens") or 0),
                                cache_read_input_tokens=cached, cache_creation_input_tokens=cache_write)
        return self.costs.add(phase, model, usage, seconds)

    # -- the call -------------------------------------------------------------------------
    def call(self, *, phase: str, system: str, user: str, output_tool: dict, shared_context: Optional[str] = None,
             step_id: Optional[str] = None, model: Optional[str] = None, effort: Optional[str] = None,
             read_tools: bool = True, max_turns: int = 10, max_tokens: int = 32000) -> CallResult:
        if self._fatal:
            raise LLMError(self._fatal)
        info = self.info()
        root = self.source.root
        if not root or not os.path.isdir(root):
            raise self._die(f"The review worktree {root or '(none)'} is missing, and Codex reads the code from it; "
                            f"fix: start the review again with `prtrail review`.")
        model = resolve_model(model) if model else self.model
        effort = effort or self.effort
        schema = output_tool.get("input_schema") or {"type": "object"}
        env, notes = self._env()
        for n in notes:
            if n not in self.notes:
                self.notes.append(n)
        result = CallResult(data=None, model=model)
        attempt = 0
        schema_retries = 0
        nudge = ""
        self._retry_shown = False
        work = tempfile.mkdtemp(prefix="prtrail-codex-call-")
        try:
            schema_path = os.path.join(work, "schema.json")
            with open(schema_path, "w", encoding="utf-8") as f:
                json.dump(strict_schema(schema), f)
            while True:
                self.costs.check()
                structured = info.supports("--output-schema") and "--output-schema" not in self._dropped
                out_path = os.path.join(work, f"answer-{attempt}-{schema_retries}.txt")
                view = _without(info, self._dropped)
                argv, skipped = build_command(view, model=model, effort=effort, root=root,
                                              schema_path=schema_path if structured else None, out_path=out_path,
                                              user_home=not self.api_key)
                if not structured and "--output-schema" not in skipped:
                    skipped = skipped + ["--output-schema"]
                for s in skipped:
                    if s not in self.skipped_flags:
                        self.skipped_flags.append(s)
                prompt = ("# Instructions\n\n" + system + "\n\n"
                          + backend_note(output_tool, structured=structured, read_tools=read_tools)
                          + "\n\n# Task\n\n" + ((shared_context + "\n\n") if shared_context else "") + user + nudge)
                parser = EventParser(root=root, log=self.log, phase=phase, step_id=step_id,
                                     nlines=lambda rel: len(self.source.lines(rel)))
                outcome = self._run_once(argv, prompt, env, parser)
                self.calls += 1
                result.usd += self._account(phase, parser, outcome.seconds, model)
                result.text += parser.text
                result.thinking += parser.thinking
                result.turns += max(1, parser.turns) if parser.completed else parser.turns
                c = classify(outcome)
                result.stop_reason = c.kind
                if c.kind == "ok":
                    if self._retry_shown:
                        self.set_run_message("")
                        self._retry_shown = False
                    answer = ""
                    if os.path.isfile(out_path):
                        try:
                            answer = open(out_path, encoding="utf-8").read()
                        except OSError:
                            answer = ""
                    answer = answer.strip() or parser.final_message
                    data = parse_fenced_json(answer)
                    if isinstance(data, dict):
                        data = strip_nulls(data, schema)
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
                    if c.flag == "--ignore-user-config" and not self.api_key:
                        raise self._die(f"Codex {info.version} rejected --ignore-user-config, which prtrail needs to "
                                        f"keep your Codex config out of the review; fix: update Codex.")
                    continue
                if c.kind == "unknown_option":
                    raise self._die(f"Codex {info.version} rejected {c.flag}, which prtrail needs; fix: update Codex "
                                    f"(`npm install -g @openai/codex@latest`).")
                if c.kind in ("missing", "aborted"):
                    raise self._die(c.message)
                if c.kind == "auth":
                    how = ("check CODEX_API_KEY" if self.api_key else "run `codex login` in a terminal")
                    raise self._die("Codex is not signed in or its sign-in was refused (" + _short(c.message, 160)
                                    + f"); fix: {how}, then reopen the review.")
                attempt += 1
                if c.kind == "limit":
                    now = time.time()
                    if (c.reset_at and c.reset_at - now > 900) or attempt >= self.max_attempts:
                        from ..llm import UsageLimitReached
                        if self._retry_shown:
                            self.set_run_message("")
                            self._retry_shown = False
                        raise UsageLimitReached("Codex usage limit reached",
                                                reset_at=c.reset_at if c.reset_at and c.reset_at > now else None)
                    wait = (c.reset_at - now + 5) if c.reset_at and c.reset_at > now else \
                        min(120.0, 5.0 * (2 ** (attempt - 1)))
                elif c.kind in ("transient", "timeout"):
                    if c.kind == "timeout" and attempt >= 2:
                        raise LLMError(f"{c.message}, twice; fix: set {ENV_TIMEOUT} to more seconds or lower --effort.")
                    wait = min(120.0, 5.0 * (2 ** (attempt - 1)))
                else:
                    raise LLMError(c.message)
                if attempt >= self.max_attempts:
                    if self._retry_shown:
                        self.set_run_message("")
                    raise LLMError(f"Codex still failing after {attempt} tries: {_short(c.message, 200)}")
                self.set_run_message(RATE_MSG.format(n=int(round(wait))).replace("provider", "Codex"))
                self._retry_shown = True
                self.sleep(wait)
        finally:
            shutil.rmtree(work, ignore_errors=True)


def _without(info: CodexInfo, dropped: set) -> CodexInfo:
    if not dropped:
        return info
    return CodexInfo(path=info.path, version=info.version, flags=frozenset(info.flags - dropped), error=info.error)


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
