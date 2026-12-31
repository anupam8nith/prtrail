"""Review backends: who answers each model call of a review.

Every model call in the pipeline goes through one object with the same interface::

    result = llm.call(phase=..., system=..., user=..., output_tool=..., shared_context=...,
                      step_id=..., model=..., effort=..., read_tools=True, max_turns=10, max_tokens=32000)

It returns a ``CallResult`` (``engine/llm.py``): the parsed structured result in ``data``, the
assistant text and thinking for the live feed, the model that answered, the cost of the call,
and an ``error`` when no valid result came back. Every file read is written to the shared
``ToolLog`` with its path and line range, because coverage is computed from that log. Usage
(tokens, cache reads, cost, seconds) goes into the shared ``CostTracker``.

Three backends implement it:

* ``api``: prtrail's own loop on the Anthropic Messages API (``engine/llm.py``, class ``LLM``),
  with prtrail's read-only tools. Needs ``ANTHROPIC_API_KEY``.
* ``claude-code``: each call runs ``claude -p`` (the user's installed and signed-in Claude Code
  CLI) in the review worktree with only the Read, Grep and Glob tools
  (``engine/backends/claude_code.py``). Uses the user's Claude plan, or a key if they choose.
* ``codex``: each call runs ``codex exec --json`` (the user's installed and signed-in OpenAI Codex
  CLI) in the review worktree in the read-only sandbox (``engine/backends/codex.py``). Uses the
  user's ChatGPT plan, or ``CODEX_API_KEY``. Runs OpenAI models, so it is the natural cross-vendor
  second opinion.
"""

from __future__ import annotations

import os
from typing import Any, Callable, Optional

from ..gitutil import CodeSource
from ..llm import LLM, CostTracker, ToolLog, make_client

API = "api"
CLAUDE_CODE = "claude-code"
CODEX = "codex"
BACKENDS = (API, CLAUDE_CODE, CODEX)
CLI_BACKENDS = (CLAUDE_CODE, CODEX)
LABELS = {API: "API", CLAUDE_CODE: "Claude Code", CODEX: "Codex"}
AUTH_MODES = ("auto", "subscription", "api-key")


class BackendError(RuntimeError):
    """A backend can't be used as asked. The message is one sentence that ends with a fix."""


def normalize_backend(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    n = name.strip().lower().replace("_", "-")
    if n in ("claude", "claudecode", "cc"):
        n = CLAUDE_CODE
    if n in ("openai", "codex-cli"):
        n = CODEX
    if n not in BACKENDS:
        raise BackendError(f"Unknown backend {name!r}; fix: pass --backend api, --backend claude-code or "
                           f"--backend codex.")
    return n


def choose_backend(requested: Optional[str], *, env: Optional[dict] = None,
                   probe: Optional[Callable[[], Any]] = None) -> tuple[str, str]:
    """The backend a review uses, and one sentence saying why.

    An explicit choice wins. Otherwise: ``api`` when ``ANTHROPIC_API_KEY`` is set, else
    ``claude-code`` when the CLI is found and signed in, else ``codex`` when only the Codex CLI is
    found and signed in, else a ``BackendError`` that names the ways. Codex comes last because it
    runs other models than the ones prtrail's defaults name.
    """
    env = os.environ if env is None else env
    chosen = normalize_backend(requested)
    if chosen:
        return chosen, f"You chose the {LABELS[chosen]} backend."
    if env.get("ANTHROPIC_API_KEY"):
        return API, "ANTHROPIC_API_KEY is set, so the review runs on the Anthropic API (pass --backend claude-code to use Claude Code)."
    from .claude_code import auth_status, probe_cli
    info = (probe or probe_cli)()
    if info is not None and info.found:
        status = auth_status(info)
        if status.logged_in:
            return CLAUDE_CODE, (f"ANTHROPIC_API_KEY is not set and Claude Code {info.version} is signed in "
                                 f"({status.method}), so the review runs through Claude Code on your Claude plan.")
    codex = _codex_ready(env)
    if codex:
        return CODEX, codex
    if info is not None and info.found:
        raise BackendError(
            "ANTHROPIC_API_KEY is not set and Claude Code is not signed in, so prtrail can't call a model; fix: run "
            "`export ANTHROPIC_API_KEY=sk-ant-...`, or sign in with `claude auth login` to review on your Claude plan "
            "(or try `prtrail demo`, which needs neither).")
    raise BackendError(
        "ANTHROPIC_API_KEY is not set and the Claude Code CLI was not found, so prtrail can't call a model; fix: run "
        "`export ANTHROPIC_API_KEY=sk-ant-...`, or install Claude Code and sign in with `claude auth login` "
        "(or try `prtrail demo`, which needs neither).")


def _codex_ready(env: dict) -> str:
    """Why the Codex backend is used when nothing else is ready, or "" when Codex is not ready either."""
    try:
        from .codex import login_status, probe_cli as probe_codex
    except Exception:  # pragma: no cover
        return ""
    info = probe_codex()
    if not info.found:
        return ""
    if env.get("CODEX_API_KEY"):
        return ("ANTHROPIC_API_KEY is not set and Claude Code is not ready, but CODEX_API_KEY is, so the review runs "
                "through Codex on OpenAI models.")
    st = login_status(info)
    if st.logged_in:
        return (f"ANTHROPIC_API_KEY is not set and Claude Code is not ready, but Codex {info.version} is signed in"
                + (f" ({st.method})" if st.method else "") + ", so the review runs through Codex on OpenAI models.")
    return ""


def make_llm(backend: str, *, client: Any, model: str, effort: str, source: CodeSource, tool_log: ToolLog,
             costs: CostTracker, find_symbol: Optional[Callable[[str], list]] = None,
             set_run_message: Optional[Callable[[str], None]] = None, use_fallbacks: bool = True,
             sleep: Optional[Callable[[float], None]] = None, options: Optional[dict] = None) -> Any:
    """Build the object that answers model calls for ``backend``.

    With ``PRTRAIL_FAKE_LLM=1`` (tests and demos) or an explicit ``client``, the ``api`` loop runs
    against that client whatever the backend, so the scripted stand-in keeps working.
    """
    import time
    sleep = sleep or time.sleep
    from ..scripted import fake_llm_enabled
    if backend == CLAUDE_CODE and client is None and not fake_llm_enabled():
        from .claude_code import ClaudeCodeLLM
        return ClaudeCodeLLM(model=model, effort=effort, source=source, tool_log=tool_log, costs=costs,
                             set_run_message=set_run_message, sleep=sleep, **(options or {}))
    if backend == CODEX and client is None and not fake_llm_enabled():
        from .codex import CodexLLM
        opts = {k: v for k, v in (options or {}).items() if k in ("auth", "binary", "timeout", "env")}
        return CodexLLM(model=model, effort=effort, source=source, tool_log=tool_log, costs=costs,
                        set_run_message=set_run_message, sleep=sleep, **opts)
    return LLM(client if client is not None else make_client(), model=model, effort=effort, source=source,
               tool_log=tool_log, costs=costs, find_symbol=find_symbol, set_run_message=set_run_message,
               use_fallbacks=use_fallbacks, sleep=sleep)
