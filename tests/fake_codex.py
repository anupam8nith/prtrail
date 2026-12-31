"""A fake ``codex`` CLI for tests. It never calls a model and was written from the Codex docs, not
recorded from the real CLI.

Tests write a small executable named ``codex`` that imports this module (see ``conftest.py``). It
answers ``--version``, ``exec --help``, ``login status`` and ``exec ... -`` runs. An ``exec`` run reads
the prompt from stdin and prints JSON Lines as the docs describe: ``thread.started``, ``turn.started``,
``item.started`` / ``item.completed`` for ``reasoning``, ``command_execution`` (``bash -lc "sed -n
'a,bp' path"`` with the real file lines as ``aggregated_output``) and ``agent_message`` items, then
``turn.completed`` with ``usage``. The final agent message is the JSON answer, also written to the
``--output-last-message`` file. Answers come from prtrail's scripted reviewer (``engine/scripted.py``).

It also imitates one rule of the real CLI that the isolation depends on: the ``AGENTS.md`` in the
working directory is "loaded" unless ``-c project_doc_max_bytes=0`` is passed; the log says whether.

Environment:
  FAKE_CODEX_LOG     append one JSON line per exec run (argv, cwd, env facts, stdin size, schema, agents_md)
  FAKE_CODEX_MODE    review (default) | limit_once | limit_far | auth_fail | exit_error | garbage | mcp_item |
                     outside_cmd | no_structured | schema_bad_once | reject_ephemeral | hang | reconnect_once
  FAKE_CODEX_STATE   a file used by the *_once modes to remember they already failed
  FAKE_CODEX_HELP    new (default) | old (no --output-schema, --ephemeral, --ignore-rules) | ancient (no --json)
  FAKE_CODEX_LOGIN   chatgpt (default) | apikey | none
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import sys
import time

VERSION = "codex-cli 0.140.0"

HELP_FLAGS = [
    ("-c, --config <key=value>", "Override a configuration value"),
    ("-i, --image <FILE>...", "Optional image(s) to attach"),
    ("-m, --model <MODEL>", "Model the agent should use"),
    ("--oss", "Use a local open source provider"),
    ("-s, --sandbox <SANDBOX_MODE>", "Select the sandbox policy [possible values: read-only, workspace-write, "
                                     "danger-full-access]"),
    ("-p, --profile <CONFIG_PROFILE>", "Configuration profile"),
    ("-C, --cd <DIR>", "Tell the agent to use the specified directory as its working root"),
    ("--skip-git-repo-check", "Allow running Codex outside a Git repository"),
    ("--ephemeral", "Run without persisting session rollout files to disk"),
    ("--ignore-user-config", "Do not load $CODEX_HOME/config.toml"),
    ("--ignore-rules", "Do not load user or project execpolicy .rules files"),
    ("--output-schema <FILE>", "Path to a JSON Schema file describing the model's final response shape"),
    ("--color <COLOR>", "Specifies color settings for use in the output [default: auto]"),
    ("--json", "Print events to stdout as JSONL"),
    ("-o, --output-last-message <FILE>", "Specifies file where the last message from the agent should be written"),
    ("-h, --help", "Print help"),
]
OLD_MISSING = {"--output-schema", "--ephemeral", "--ignore-rules"}


def _help() -> str:
    mode = os.environ.get("FAKE_CODEX_HELP", "new")
    lines = ["Run Codex non-interactively", "", "Usage: codex exec [OPTIONS] [PROMPT] [COMMAND]", "", "Options:"]
    for flag, desc in HELP_FLAGS:
        names = re.findall(r"--[\w-]+", flag)
        if mode in ("old", "ancient") and names and names[0] in OLD_MISSING:
            continue
        if mode == "ancient" and names and names[0] == "--json":
            continue
        lines.append(f"  {flag:<40}{desc}")
    return "\n".join(lines) + "\n"


def _emit(ev: dict) -> None:
    sys.stdout.write(json.dumps(ev) + "\n")
    sys.stdout.flush()


def _arg(argv: list[str], *flags: str) -> str | None:
    for i, a in enumerate(argv):
        if a in flags and i + 1 < len(argv):
            return argv[i + 1]
    return None


def _configs(argv: list[str]) -> dict:
    out = {}
    for i, a in enumerate(argv):
        if a in ("-c", "--config") and i + 1 < len(argv) and "=" in argv[i + 1]:
            k, v = argv[i + 1].split("=", 1)
            out[k] = v
    return out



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
    path = os.environ.get("FAKE_CODEX_STATE")
    if not path:
        return True
    with _locked(path):
        seen = open(path, encoding="utf-8").read().split() if os.path.exists(path) else []
        if tag in seen:
            return False
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(tag + "\n")
    return True


def _usage() -> dict:
    return {"input_tokens": 3000, "cached_input_tokens": 2000, "output_tokens": 400, "reasoning_output_tokens": 150}


def _fail(message: str) -> int:
    _emit({"type": "turn.started"})
    _emit({"type": "error", "message": message})
    _emit({"type": "turn.failed", "error": {"message": message}})
    return 1


def run_exec(argv: list[str]) -> int:
    prompt = sys.stdin.read() if argv and argv[-1] == "-" else (argv[-1] if argv else "")
    mode = os.environ.get("FAKE_CODEX_MODE", "review")
    cfg = _configs(argv)
    cwd = os.getcwd()
    agents_loaded = (os.path.isfile(os.path.join(cwd, "AGENTS.md")) and cfg.get("project_doc_max_bytes") != "0")
    schema_path = _arg(argv, "--output-schema")
    schema = json.load(open(schema_path)) if schema_path and os.path.isfile(schema_path) else None
    log = os.environ.get("FAKE_CODEX_LOG")
    if log:
        _append(log, json.dumps({
            "argv": argv, "cwd": cwd, "stdin_chars": len(prompt), "prompt": prompt, "config": cfg,
            "schema": schema, "agents_md_loaded": agents_loaded,
            "env": {"CODEX_HOME": os.environ.get("CODEX_HOME"),
                    "CODEX_API_KEY": "set" if os.environ.get("CODEX_API_KEY") else None,
                    "OPENAI_API_KEY": "set" if os.environ.get("OPENAI_API_KEY") else None}}) + "\n")
    if mode == "reject_ephemeral" and "--ephemeral" in argv:
        sys.stderr.write("error: unexpected argument '--ephemeral' found\n\nUsage: codex exec [OPTIONS]\n")
        return 2
    if mode == "hang":
        time.sleep(60)
        return 0
    if mode == "garbage":
        sys.stdout.write("this is not json\n{broken\n")
        return 1
    if mode == "exit_error":
        sys.stderr.write("Error: something broke inside Codex\n")
        return 3
    model = _arg(argv, "--model", "-m") or "gpt-6.2-sol"
    _emit({"type": "thread.started", "thread_id": "0199a213-81c0-7800-8aa1-bbab2a035a53"})
    if mode == "auth_fail":
        return _fail("unexpected status 401 Unauthorized: Your access token could not be refreshed. Please log in again.")
    if mode == "limit_once" and _once("limit"):
        return _fail("You've hit your usage limit. Try again in 1 minutes.")
    if mode == "limit_far":
        return _fail("You've hit your usage limit. Upgrade to Pro, or try again in 3 hours 2 minutes.")
    if mode == "reconnect_once" and _once("reconnect"):
        return _fail("stream disconnected before completion: error sending request")
    _emit({"type": "turn.started"})
    if mode == "mcp_item":
        _emit({"type": "item.started", "item": {"id": "item_m", "type": "mcp_tool_call", "server": "repo",
                                                "tool": "run", "arguments": {}, "status": "in_progress"}})
        time.sleep(5)
    if mode == "outside_cmd":
        _emit({"type": "item.started", "item": {"id": "item_o", "type": "command_execution",
                                                "command": "bash -lc 'cat /etc/hosts'",
                                                "aggregated_output": "", "exit_code": None, "status": "in_progress"}})
        time.sleep(5)

    from prtrail.engine.scripted import demo_reviewer

    m = re.search(r"say to call (\w+)", prompt)
    name = m.group(1) if m else ""
    params: dict = {"tools": [{"name": name}], "messages": [{"role": "user", "content": [{"type": "text", "text": prompt}]}]}
    responder = demo_reviewer(delay=0)
    structured = None
    n_item = 0
    for n in range(1, 6):
        msg = responder(params, n)
        uses = []
        for b in msg.content:
            if b.type == "thinking" and b.thinking:
                n_item += 1
                _emit({"type": "item.completed", "item": {"id": f"item_{n_item}", "type": "reasoning",
                                                          "text": b.thinking}})
            elif b.type == "text" and b.text:
                n_item += 1
                _emit({"type": "item.completed", "item": {"id": f"item_{n_item}", "type": "agent_message",
                                                          "text": b.text}})
            elif b.type == "tool_use" and b.name == name:
                structured = b.input
            elif b.type == "tool_use":
                uses.append(b)
        if structured is not None:
            break
        for u in uses:
            n_item += 1
            iid = f"item_{n_item}"
            if u.name == "read_file":
                start = int(u.input.get("start", 1))
                end = int(u.input.get("end", start + 199))
                rel = u.input["path"]
                cmd = f"bash -lc {shlex.quote(f'sed -n {start},{end}p {shlex.quote(rel)}')}"
                try:
                    with open(os.path.join(cwd, rel), encoding="utf-8") as f:
                        lines = f.read().splitlines()
                    out, code, status = "\n".join(lines[start - 1:end]) + "\n", 0, "completed"
                except OSError:
                    out, code, status = f"sed: can't read {rel}: No such file or directory\n", 2, "failed"
            else:
                pat = str(u.input.get("pattern", "x"))
                cmd = f"bash -lc {shlex.quote(f'rg -n {shlex.quote(pat)} .')}"
                out, code, status = "", 1, "completed"
            _emit({"type": "item.started", "item": {"id": iid, "type": "command_execution", "command": cmd,
                                                    "aggregated_output": "", "exit_code": None,
                                                    "status": "in_progress"}})
            _emit({"type": "item.completed", "item": {"id": iid, "type": "command_execution", "command": cmd,
                                                      "aggregated_output": out, "exit_code": code, "status": status}})
        params["messages"].append({"role": "assistant", "content": []})
        params["messages"].append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}]})
    if structured is None:
        structured = {}
    if mode == "no_structured" or (mode == "schema_bad_once" and _once("schema")):
        final = "I reviewed it but forgot the format."
    elif schema is not None:
        # strict mode: every property present, optional ones as null
        final = json.dumps({**{k: None for k in (schema.get("properties") or {})}, **structured})
    else:
        final = "Here is my report.\n```json\n" + json.dumps(structured) + "\n```"
    n_item += 1
    _emit({"type": "item.completed", "item": {"id": f"item_{n_item}", "type": "agent_message", "text": final}})
    out_path = _arg(argv, "--output-last-message", "-o")
    if out_path:
        with open(out_path, "w") as f:
            f.write(final)
    _emit({"type": "turn.completed", "usage": _usage()})
    return 0


def main(argv: list[str]) -> int:
    if argv[:1] in (["--version"], ["-V"]):
        print(VERSION)
        return 0
    if argv[:2] in (["exec", "--help"], ["exec", "-h"]):
        sys.stdout.write(_help())
        return 0
    if argv[:2] == ["login", "status"]:
        login = os.environ.get("FAKE_CODEX_LOGIN", "chatgpt")
        if login == "chatgpt":
            sys.stderr.write("Logged in using ChatGPT\n")
            return 0
        if login == "apikey":
            sys.stderr.write("API key configured - sk-proj-***abcde\nAuthentication is checked when you send a request.\n")
            return 0
        sys.stderr.write("Not logged in\n")
        return 1
    if argv[:1] == ["exec"]:
        if os.environ.get("FAKE_CODEX_HELP") == "ancient" and "--json" in argv:
            sys.stderr.write("error: unexpected argument '--json' found\n")
            return 2
        return run_exec(argv[1:])
    sys.stderr.write("fake codex: only --version, exec --help, login status and exec are supported\n")
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
