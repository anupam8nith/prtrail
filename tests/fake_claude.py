"""A fake ``claude`` CLI for tests. It never calls a model.

Tests write a small executable named ``claude`` that imports this module (see ``conftest.py``).
It answers ``--version``, ``--help``, ``auth status --json`` and ``-p`` runs. A ``-p`` run prints
recorded-style ``stream-json``: a ``system/init`` event, assistant messages with thinking, Read or
Grep tool calls with real tool results read from the working directory, and a ``result`` event
with ``structured_output``. The answers come from prtrail's own scripted reviewer
(``engine/scripted.py``), so a review of the sample repo finds its real bugs.

Environment:
  FAKE_CLAUDE_LOG     append one JSON line per invocation (argv, cwd, chosen env keys, stdin size)
  FAKE_CLAUDE_MODE    review (default) | limit_once | limit_far | auth_fail | exit_error | garbage | bad_tools |
                      outside_read | no_structured | schema_bad_once | reject_restricted | hang
  FAKE_CLAUDE_STATE   a file used by the *_once modes to remember they already failed
  FAKE_CLAUDE_HELP    new (default) | old (no --json-schema, --restricted, --permission-prompts,
                      --disable-slash-commands; efforts low, medium, high) | ancient (no --setting-sources)
  FAKE_CLAUDE_LOGGED_IN  1 (default) or 0, for ``auth status``
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import time

VERSION = "2.1.357 (Claude Code)"

HELP_FLAGS = [
    ("--add-dir <directories...>", "More directories Claude can access"),
    ("--allowedTools, --allowed-tools <tools...>", "Comma or space-separated list of tool names to allow"),
    ("--append-system-prompt <prompt>", "Add text to the end of the default system prompt"),
    ("--bare", "Minimal mode"),
    ("--disable-slash-commands", "Disable all skills and commands"),
    ("--disallowedTools, --disallowed-tools <tools...>", "Comma or space-separated list of tool names to deny"),
    ("--effort <level>", "Effort level for the current session\n                                        (low, medium, high, xhigh, max)"),
    ("--include-partial-messages", "Include partial message chunks as they arrive"),
    ("--json-schema <schema>", "JSON Schema for structured output validation (only works with --print)."),
    ("--max-budget-usd <amount>", "Maximum dollar amount to spend on API calls (only works with --print)"),
    ("--model <model>", "Model for the current session."),
    ("--no-session-persistence", "Don't save sessions to disk"),
    ("--output-format <format>", "Output format (only works with --print)"),
    ("--permission-mode <mode>", "Permission mode to use for the session"),
    ("--permission-prompts <target>", "Who answers permission prompts with --print"),
    ("-p, --print", "Print response and exit (useful for pipes)."),
    ("--restricted", "Restricted mode"),
    ("--setting-sources <sources>", "Comma-separated list of setting sources to load (user, project, local)."),
    ("--settings <file-or-json>", "Settings file or JSON string to load more settings from"),
    ("--strict-mcp-config", "Only use built-in MCP servers and those from --mcp-config"),
    ("--system-prompt <prompt>", "System prompt to use for the session"),
    ("--tools <tools...>", "Built-in tools to make available"),
    ("--verbose", "Override the verbose setting"),
    ("-v, --version", "Output the version number"),
]
OLD_MISSING = {"--json-schema", "--restricted", "--permission-prompts", "--disable-slash-commands"}


def _help() -> str:
    mode = os.environ.get("FAKE_CLAUDE_HELP", "new")
    lines = ["Usage: claude [options] [command] [prompt]", "", "Options:"]
    for flag, desc in HELP_FLAGS:
        name = re.findall(r"--[\w-]+", flag)
        if mode in ("old", "ancient") and name and name[0] in OLD_MISSING:
            continue
        if mode == "ancient" and name and name[0] == "--setting-sources":
            continue
        if mode in ("old", "ancient") and flag.startswith("--effort"):
            desc = "Effort level for the current session (low, medium, high)"
        lines.append(f"  {flag:<38}{desc}")
    lines += ["", "Commands:", "  auth                                  Manage authentication",
              "  doctor                                Check the health of your Claude Code installation"]
    return "\n".join(lines) + "\n"


def _emit(ev: dict) -> None:
    sys.stdout.write(json.dumps(ev) + "\n")
    sys.stdout.flush()


def _arg(argv: list[str], flag: str) -> str | None:
    for i, a in enumerate(argv):
        if a == flag and i + 1 < len(argv):
            return argv[i + 1]
    return None



@contextlib.contextmanager
def _locked(path: str):
    """One fake process at a time per file. Disprove runs three calls at once, and on Windows appends
    from parallel processes interleave, which garbled the call log."""
    lock = path + ".lock"
    deadline = time.monotonic() + 30
    while True:
        try:
            os.mkdir(lock)
            break
        except FileExistsError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.01)
    try:
        yield
    finally:
        os.rmdir(lock)


def _append(path: str, text: str) -> None:
    with _locked(path), open(path, "a", encoding="utf-8", newline="\n") as f:
        f.write(text)

def _once(tag: str) -> bool:
    """True the first time this tag is seen (per FAKE_CLAUDE_STATE file)."""
    path = os.environ.get("FAKE_CLAUDE_STATE")
    if not path:
        return True
    with _locked(path):
        seen = open(path, encoding="utf-8").read().split() if os.path.exists(path) else []
        if tag in seen:
            return False
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(tag + "\n")
    return True


def _numbered(path: str, start: int, end: int) -> tuple[str, int, int]:
    with open(path, encoding="utf-8") as f:
        lines = f.read().splitlines()
    end = min(end, len(lines))
    body = "\n".join(f"{n:>6}\u2192{lines[n - 1]}" for n in range(start, end + 1))
    return body, start, end


def _result(model: str, structured: dict | None, text: str, turns: int, *, is_error: bool = False,
            subtype: str = "success") -> dict:
    ev = {"type": "result", "subtype": subtype, "is_error": is_error, "result": text, "num_turns": turns,
          "duration_ms": 1500, "total_cost_usd": 0.0123,
          "usage": {"input_tokens": 900, "output_tokens": 300, "cache_read_input_tokens": 2000,
                    "cache_creation_input_tokens": 100},
          "modelUsage": {model: {"inputTokens": 900, "outputTokens": 300, "cacheReadInputTokens": 2000,
                                 "cacheCreationInputTokens": 100, "costUSD": 0.0123}}}
    if structured is not None:
        ev["structured_output"] = structured
    return ev


def run_print(argv: list[str]) -> int:
    prompt = sys.stdin.read()
    mode = os.environ.get("FAKE_CLAUDE_MODE", "review")
    log = os.environ.get("FAKE_CLAUDE_LOG")
    if log:
        _append(log, json.dumps({"argv": argv, "cwd": os.getcwd(), "stdin_chars": len(prompt),
                                 "env": {k: os.environ.get(k) for k in (
                                     "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_DISABLE_AUTO_MEMORY",
                                     "ENABLE_CLAUDEAI_MCP_SERVERS")}}) + "\n")
    if mode == "reject_restricted" and "--restricted" in argv:
        sys.stderr.write("error: unknown option '--restricted'\n")
        return 1
    model = _arg(argv, "--model") or "claude-sonnet-5-6"
    system = _arg(argv, "--system-prompt") or ""
    schema_raw = _arg(argv, "--json-schema")
    tools = ["Read", "Grep", "Glob"] + (["StructuredOutput"] if schema_raw else [])
    if mode == "bad_tools":
        tools += ["Bash", "mcp__repo__run"]
    if mode == "hang":
        import time
        time.sleep(60)
        return 0
    if mode == "garbage":
        sys.stdout.write("this is not json\n{broken\n")
        return 1
    if mode == "exit_error":
        sys.stderr.write("Error: something broke inside Claude Code\n")
        return 3
    _emit({"type": "system", "subtype": "init", "model": model, "tools": tools, "mcp_servers": [],
           "cwd": os.getcwd(), "permissionMode": _arg(argv, "--permission-mode")})
    if mode == "auth_fail":
        _emit(_result(model, None, "Not logged in \u00b7 Please run /login", 0, is_error=True))
        return 1
    if mode == "limit_once" and _once("limit"):
        _emit({"type": "system", "subtype": "api_retry", "attempt": 1, "max_retries": 1, "retry_delay_ms": 2000,
               "error_status": 429, "error": "rate_limit"})
        _emit(_result(model, None, "Claude AI usage limit reached|1", 0, is_error=True))
        return 1
    if mode == "limit_far":
        import time
        _emit(_result(model, None, f"Claude AI usage limit reached|{int(time.time()) + 3 * 3600}", 0, is_error=True))
        return 1
    if mode == "outside_read":
        _emit({"type": "assistant", "message": {"model": model, "content": [
            {"type": "tool_use", "id": "toolu_x1", "name": "Read", "input": {"file_path": "/etc/hostname"}},
            {"type": "tool_use", "id": "toolu_x2", "name": "Read", "input": {"file_path": "../outside.py"}}]}})
        _emit({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "toolu_x1", "content": "     1\u2192host"},
            {"type": "tool_result", "tool_use_id": "toolu_x2", "content": "     1\u2192x = 1"}]}})

    from prtrail.engine.scripted import demo_reviewer

    m = re.search(r"say to call (\w+)", system)
    name = m.group(1) if m else ""
    params: dict = {"tools": [{"name": name}], "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]}
    responder = demo_reviewer(delay=0)
    structured = None
    turns = 0
    cwd = os.getcwd()
    for n in range(1, 6):
        turns = n
        msg = responder(params, n)
        content = []
        uses = []
        for b in msg.content:
            if b.type == "thinking" and b.thinking:
                content.append({"type": "thinking", "thinking": b.thinking, "signature": "sig"})
            elif b.type == "text" and b.text:
                content.append({"type": "text", "text": b.text})
            elif b.type == "tool_use" and b.name == name:
                structured = b.input
            elif b.type == "tool_use":
                uses.append(b)
        if structured is not None:
            if content:
                _emit({"type": "assistant", "parent_tool_use_id": None, "message": {"model": model, "content": content}})
            break
        results = []
        for u in uses:
            tid = f"toolu_{n}_{u.id}"
            if u.name == "read_file":
                start = int(u.input.get("start", 1))
                end = int(u.input.get("end", start + 199))
                path = os.path.join(cwd, u.input["path"])
                content.append({"type": "tool_use", "id": tid, "name": "Read",
                                "input": {"file_path": path, "offset": start, "limit": end - start + 1}})
                try:
                    body, _, _ = _numbered(path, start, end)
                    results.append({"type": "tool_result", "tool_use_id": tid, "content": body})
                except OSError:
                    results.append({"type": "tool_result", "tool_use_id": tid, "is_error": True,
                                    "content": "File does not exist."})
            else:
                content.append({"type": "tool_use", "id": tid, "name": "Grep",
                                "input": {"pattern": str(u.input.get("pattern", "x")), "path": cwd}})
                results.append({"type": "tool_result", "tool_use_id": tid, "content": "No matches found"})
        _emit({"type": "assistant", "parent_tool_use_id": None, "message": {"model": model, "content": content}})
        _emit({"type": "user", "parent_tool_use_id": None, "message": {"role": "user", "content": results}})
        params["messages"].append({"role": "assistant", "content": []})
        params["messages"].append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]})
    if structured is None:
        structured = {}
    if mode == "no_structured" or (mode == "schema_bad_once" and _once("schema")):
        _emit(_result(model, None, "I reviewed it but forgot the format.", turns))
        return 0
    if schema_raw:
        _emit(_result(model, structured, "", turns))
    else:
        _emit(_result(model, None, "Here is my report.\n```json\n" + json.dumps(structured) + "\n```", turns))
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] in (["--version"], ["-v"]):
        print(VERSION)
        return 0
    if argv[:1] in (["--help"], ["-h"]):
        sys.stdout.write(_help())
        return 0
    if argv[:2] == ["auth", "status"]:
        logged = os.environ.get("FAKE_CLAUDE_LOGGED_IN", "1") == "1"
        print(json.dumps({"loggedIn": logged, "authMethod": "claude.ai" if logged else "none",
                          "apiProvider": "firstParty"}))
        return 0 if logged else 1
    if "-p" in argv or "--print" in argv:
        return run_print(argv)
    sys.stderr.write("fake claude: only --version, --help, auth status and -p are supported\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
