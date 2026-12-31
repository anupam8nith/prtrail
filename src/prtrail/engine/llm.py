"""Thin wrapper over the Anthropic Messages API for one review.

* Streams every request and lets the SDK build the final message.
* Caches the system prompt and the shared PR context block (``cache_control``).
* Gives the model read-only tools that run locally against the head commit:
  ``read_file``, ``grep``, ``list_files``, ``find_symbol``. Every call is logged
  with its path and line range, because coverage is computed from that log and
  never from what the model says it read.
* Parses results from a structured-output tool per phase (``report_step`` and
  so on), never by scraping text.
* Accounts tokens, cache reads and cost per call into ``PhaseCost``.
* Retries 429 / 529 / overloaded with exponential backoff, showing
  "Rate limited by provider, retrying in N s. Progress is saved." on the run,
  and clears it after.
* Stops hard when the budget is spent.
"""

from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..models import Cost, PhaseCost
from .gitutil import CodeSource, iter_numbered
from .pricing import cost_usd, resolve_model

MAX_READ_LINES = 400
MAX_TOOL_OUTPUT = 24_000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
FALLBACK_MODELS = ("claude-sonnet-5-6", "claude-opus-5-6", "claude-fable-5-2", "claude-fable-5-1")
RATE_MSG = "Rate limited by provider, retrying in {n} s. Progress is saved."


class BudgetExceeded(RuntimeError):
    pass


class LLMError(RuntimeError):
    pass


class UsageLimitReached(RuntimeError):
    """The provider or Claude Code refuses more calls for now (a usage limit, or a rate limit that
    outlasted every retry). Not an ``LLMError``, so no phase swallows it: the review pauses, keeps what
    it finished, and can be resumed. ``reset_at`` is a Unix time when the limit says when it resets."""

    def __init__(self, message: str, reset_at: Optional[float] = None) -> None:
        super().__init__(message)
        self.reset_at = reset_at


# --------------------------------------------------------------------------
# Tool log (coverage is computed from this)
# --------------------------------------------------------------------------

@dataclass
class ToolLogEntry:
    phase: str
    step_id: Optional[str]
    tool: str                    # prompt | read_file | grep | list_files | find_symbol
    path: str = ""
    start: int = 0
    end: int = 0
    detail: str = ""


@dataclass
class ToolLog:
    entries: list[ToolLogEntry] = field(default_factory=list)

    def add(self, **kw: Any) -> ToolLogEntry:
        e = ToolLogEntry(**kw)
        self.entries.append(e)
        return e

    def loaded(self, path: str, line: int, step_id: Optional[str] = None, phases: Optional[set[str]] = None) -> bool:
        for e in self.entries:
            if e.path != path or e.tool not in ("prompt", "read_file"):
                continue
            if step_id is not None and e.step_id != step_id:
                continue
            if phases is not None and e.phase not in phases:
                continue
            if e.start <= line <= e.end:
                return True
        return False

    def to_list(self) -> list[dict]:
        return [e.__dict__.copy() for e in self.entries]


# --------------------------------------------------------------------------
# Cost tracking
# --------------------------------------------------------------------------

class CostTracker:
    def __init__(self, emit: Optional[Callable[[Cost], None]] = None, budget_usd: float = 5.0) -> None:
        self.cost = Cost()
        self.budget_usd = budget_usd
        self._emit = emit
        self._phase: dict[tuple[str, str], PhaseCost] = {}
        self._lock = threading.RLock()

    @property
    def usd(self) -> float:
        return self.cost.usd

    def seed(self, cost: Any) -> None:
        """Start from what an earlier, interrupted part of the same review spent, so the budget counts it."""
        if not cost:
            return
        try:
            c = cost if isinstance(cost, Cost) else Cost.model_validate(cost)
        except Exception:
            return
        with self._lock:
            self.cost = c.model_copy(deep=True)
            self._phase = {(pc.phase, pc.model): pc for pc in self.cost.by_phase}

    def add(self, phase: str, model: str, usage: Any, seconds: float, usd: Optional[float] = None) -> float:
        """Account one model call. ``usd`` overrides the price table, for a backend that reports its
        own cost (Claude Code reports ``total_cost_usd``); otherwise cost comes from ``pricing``."""
        inp = int(getattr(usage, "input_tokens", 0) or 0)
        out = int(getattr(usage, "output_tokens", 0) or 0)
        cr = int(getattr(usage, "cache_read_input_tokens", 0) or 0)
        cw = int(getattr(usage, "cache_creation_input_tokens", 0) or 0)
        if usd is None:
            usd = cost_usd(model, input_tokens=inp, output_tokens=out, cache_read=cr, cache_write=cw)
        usd = float(usd)
        with self._lock:
            return self._add(phase, model, inp, out, cr, cw, seconds, usd)

    def _add(self, phase: str, model: str, inp: int, out: int, cr: int, cw: int, seconds: float, usd: float) -> float:
        key = (phase, model)
        pc = self._phase.get(key)
        if pc is None:
            pc = PhaseCost(phase=phase, model=model)
            self._phase[key] = pc
            self.cost.by_phase.append(pc)
        pc.usd = round(pc.usd + usd, 6)
        pc.tokens_in += inp + cr + cw
        pc.tokens_out += out
        pc.cache_read += cr
        pc.seconds = round(pc.seconds + seconds, 3)
        self.cost.usd = round(self.cost.usd + usd, 6)
        self.cost.tokens_in += inp + cr + cw
        self.cost.tokens_out += out
        self.cost.cache_read += cr
        self.cost.seconds = round(self.cost.seconds + seconds, 3)
        if self._emit:
            self._emit(self.cost)
        return usd

    def check(self) -> None:
        if self.budget_usd is not None and self.cost.usd >= self.budget_usd:
            raise BudgetExceeded(f"Budget of ${self.budget_usd:.2f} reached (${self.cost.usd:.2f} spent).")


# --------------------------------------------------------------------------
# Read-only tools
# --------------------------------------------------------------------------

READ_TOOLS: list[dict[str, Any]] = [
    {
        "name": "read_file",
        "description": ("Read lines of a file in the repository at the PR head commit. Returns numbered lines. "
                        f"At most {MAX_READ_LINES} lines per call; ask for the range you need."),
        "input_schema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Repo-relative path, e.g. services/jobs.py"},
                "start": {"type": "integer", "description": "First line, 1-based. Default 1."},
                "end": {"type": "integer", "description": "Last line, inclusive. Default start + 200."},
            },
            "required": ["path"],
        },
    },
    {
        "name": "grep",
        "description": "Search the repository at the head commit with a regular expression. Returns path:line: text, at most 100 hits.",
        "input_schema": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "Python regular expression"},
                "path_glob": {"type": "string", "description": "Glob to limit files, e.g. **/*.py. Default all files."},
            },
            "required": ["pattern"],
        },
    },
    {
        "name": "list_files",
        "description": "List repository files at the head commit matching a glob, at most 300.",
        "input_schema": {
            "type": "object",
            "properties": {"glob": {"type": "string", "description": "e.g. services/**/*.py"}},
            "required": ["glob"],
        },
    },
    {
        "name": "find_symbol",
        "description": "Find where a function, method or class is defined. Returns path, line range and signature.",
        "input_schema": {
            "type": "object",
            "properties": {"name": {"type": "string", "description": "Name or Class.method"}},
            "required": ["name"],
        },
    },
]


class Tools:
    def __init__(self, source: CodeSource, log: ToolLog, find_symbol: Optional[Callable[[str], list]] = None) -> None:
        self.source = source
        self.log = log
        self._find_symbol = find_symbol

    def execute(self, name: str, args: Any, *, phase: str, step_id: Optional[str]) -> tuple[str, bool]:
        if not isinstance(args, dict):
            return "Invalid input: expected an object.", True
        try:
            if name == "read_file":
                return self._read_file(args, phase, step_id)
            if name == "grep":
                pat = args.get("pattern")
                if not isinstance(pat, str) or not pat:
                    return "Invalid input: pattern is required.", True
                glob = args.get("path_glob") if isinstance(args.get("path_glob"), str) else "**/*"
                hits = self.source.grep(pat, glob or "**/*", max_matches=100)
                self.log.add(phase=phase, step_id=step_id, tool="grep", detail=f"{pat} in {glob}",
                             path="", start=0, end=len(hits))
                if not hits:
                    return f"No matches for {pat!r} in {glob}.", False
                return _clip("\n".join(f"{p}:{n}: {t.strip()}" for p, n, t in hits)), False
            if name == "list_files":
                glob = args.get("glob") if isinstance(args.get("glob"), str) else "**/*"
                files = self.source.glob(glob)[:300]
                self.log.add(phase=phase, step_id=step_id, tool="list_files", detail=glob, end=len(files))
                return ("\n".join(files) or f"No files match {glob}."), False
            if name == "find_symbol":
                sym = args.get("name")
                if not isinstance(sym, str) or not sym:
                    return "Invalid input: name is required.", True
                units = self._find_symbol(sym) if self._find_symbol else []
                self.log.add(phase=phase, step_id=step_id, tool="find_symbol", detail=sym, end=len(units))
                if not units:
                    hits = self.source.grep(rf"(def|class|function)\s+{_re_escape(sym.split('.')[-1])}\b", "**/*", 20)
                    if not hits:
                        return f"No definition found for {sym}.", False
                    return "\n".join(f"{p}:{n}: {t.strip()}" for p, n, t in hits), False
                return "\n".join(f"{u.file}:{u.start}-{u.end}  {u.signature or u.qualname}" for u in units), False
        except ValueError as e:
            return f"Refused: {e}", True
        return f"Unknown tool {name}.", True

    def _read_file(self, args: dict, phase: str, step_id: Optional[str]) -> tuple[str, bool]:
        path = args.get("path")
        if not isinstance(path, str) or not path:
            return "Invalid input: path is required.", True
        rel = self.source.safe_rel(path)
        lines = self.source.lines(rel)
        if not lines and self.source.read(rel) is None:
            return f"File not found at the head commit: {rel}", True
        start = args.get("start") if isinstance(args.get("start"), int) else 1
        start = max(1, start)
        end = args.get("end") if isinstance(args.get("end"), int) else start + 199
        end = min(len(lines), max(start, end), start + MAX_READ_LINES - 1)
        if start > len(lines):
            return f"{rel} has only {len(lines)} lines.", True
        self.log.add(phase=phase, step_id=step_id, tool="read_file", path=rel, start=start, end=end)
        body = iter_numbered(lines[start - 1:end], start)
        more = f"\n(file has {len(lines)} lines)" if end < len(lines) else ""
        return _clip(f"{rel} lines {start} to {end}:\n{body}{more}"), False


def _re_escape(s: str) -> str:
    import re
    return re.escape(s)


def _clip(s: str) -> str:
    return s if len(s) <= MAX_TOOL_OUTPUT else s[:MAX_TOOL_OUTPUT] + "\n(output cut)"


# --------------------------------------------------------------------------
# The wrapper
# --------------------------------------------------------------------------

@dataclass
class CallResult:
    data: Optional[dict]
    text: str = ""
    thinking: list[str] = field(default_factory=list)
    usd: float = 0.0
    model: str = ""
    turns: int = 0
    stop_reason: str = ""
    error: str = ""


def _validate(schema: dict, data: Any) -> list[str]:
    """Light validation of the structured output: required keys and basic types."""
    problems: list[str] = []
    if not isinstance(data, dict):
        return ["input must be an object"]
    props = schema.get("properties", {})
    for k in schema.get("required", []):
        if k not in data:
            problems.append(f"missing {k}")
    for k, v in data.items():
        p = props.get(k)
        if not p:
            continue
        t = p.get("type")
        types = t if isinstance(t, list) else [t]
        ok = False
        for tt in types:
            if tt is None or (tt == "string" and isinstance(v, str)) or (tt == "array" and isinstance(v, list)) \
                    or (tt == "object" and isinstance(v, dict)) or (tt == "boolean" and isinstance(v, bool)) \
                    or (tt == "integer" and isinstance(v, int) and not isinstance(v, bool)) \
                    or (tt == "number" and isinstance(v, (int, float))) or (tt == "null" and v is None):
                ok = True
        if not ok:
            problems.append(f"{k} should be {t}")
    return problems


def is_retryable(exc: BaseException) -> bool:
    status = getattr(exc, "status_code", None)
    if status in (429, 500, 502, 503, 504, 529):
        return True
    name = type(exc).__name__
    if name in ("RateLimitError", "OverloadedError", "InternalServerError", "ServiceUnavailableError",
                "APIConnectionError", "APITimeoutError", "GatewayTimeoutError", "DeadlineExceededError"):
        return True
    return "overloaded" in str(exc).lower()


def _retry_after(exc: BaseException) -> Optional[float]:
    resp = getattr(exc, "response", None)
    headers = getattr(resp, "headers", None)
    if headers:
        try:
            v = headers.get("retry-after")
            if v:
                return float(v)
        except (TypeError, ValueError):
            return None
    return None


def make_client() -> Any:
    """The real Anthropic client, with SDK retries off so backoff is visible in the run.

    With ``PRTRAIL_FAKE_LLM=1`` (tests and demos only) this returns the scripted
    stand-in from ``engine/scripted.py`` instead, and no API key is needed.
    """
    from .scripted import fake_client_from_env, fake_llm_enabled
    if fake_llm_enabled():
        return fake_client_from_env()
    import anthropic
    return anthropic.Anthropic(max_retries=0)


class LLM:
    def __init__(self, client: Any, *, model: str, effort: str, source: CodeSource, tool_log: ToolLog,
                 costs: CostTracker, find_symbol: Optional[Callable[[str], list]] = None,
                 set_run_message: Optional[Callable[[str], None]] = None, use_fallbacks: bool = True,
                 sleep: Callable[[float], None] = time.sleep, max_attempts: int = 6,
                 thinking_display: str = "summarized") -> None:
        if hasattr(client, "with_options"):
            try:
                client = client.with_options(max_retries=0)
            except Exception:
                pass
        self.client = client
        self.model = resolve_model(model)
        self.effort = effort
        self.tools = Tools(source, tool_log, find_symbol)
        self.log = tool_log
        self.costs = costs
        self.set_run_message = set_run_message or (lambda m: None)
        self.use_fallbacks = use_fallbacks
        self.sleep = sleep
        self.max_attempts = max_attempts
        self.thinking_display = thinking_display
        self.calls = 0

    # -- request building ---------------------------------------------------
    def _params(self, model: str, system: str, messages: list, tools: list, max_tokens: int, effort: str) -> dict:
        params: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": messages,
            "tools": tools,
            "tool_choice": {"type": "auto"},
        }
        if not model.startswith("claude-haiku-4"):
            params["thinking"] = {"type": "adaptive", "display": self.thinking_display}
            params["output_config"] = {"effort": effort}
        return params

    def _stream(self, params: dict) -> Any:
        use_fb = self.use_fallbacks and params["model"] in FALLBACK_MODELS and hasattr(self.client, "beta")
        if use_fb:
            try:
                with self.client.beta.messages.stream(**params, betas=[FALLBACK_BETA], fallbacks="default") as s:
                    for _ in s:
                        pass
                    return s.get_final_message()
            except Exception as e:  # fall back to the plain endpoint if the beta is not accepted here
                if type(e).__name__ in ("BadRequestError", "TypeError", "NotFoundError") and "fallback" in str(e).lower():
                    self.use_fallbacks = False
                else:
                    raise
        with self.client.messages.stream(**params) as s:
            for _ in s:
                pass
            return s.get_final_message()

    def _request(self, params: dict) -> Any:
        attempt = 0
        shown = False
        while True:
            self.costs.check()
            try:
                msg = self._stream(params)
                if shown:
                    self.set_run_message("")
                return msg
            except ValueError:
                # unparseable streamed tool JSON: re-issue the turn, bounded
                attempt += 1
                if attempt >= 3:
                    raise LLMError("The model returned tool input that could not be parsed, three times.")
            except Exception as e:
                if not is_retryable(e):
                    raise
                attempt += 1
                if attempt >= self.max_attempts:
                    if shown:
                        self.set_run_message("")
                    if getattr(e, "status_code", None) == 429 or type(e).__name__ == "RateLimitError":
                        raise UsageLimitReached(f"The provider kept rate limiting after {attempt} tries") from e
                    raise LLMError(f"Provider still unavailable after {attempt} tries: {e}") from e
                wait = _retry_after(e) or min(120.0, 5.0 * (2 ** (attempt - 1)))
                self.set_run_message(RATE_MSG.format(n=int(round(wait))))
                shown = True
                self.sleep(wait)

    # -- the loop -------------------------------------------------------------
    def call(self, *, phase: str, system: str, user: str, output_tool: dict, shared_context: Optional[str] = None,
             step_id: Optional[str] = None, model: Optional[str] = None, effort: Optional[str] = None,
             read_tools: bool = True, max_turns: int = 10, max_tokens: int = 32000) -> CallResult:
        model = resolve_model(model) if model else self.model
        effort = effort or self.effort
        out_name = output_tool["name"]
        out_tool = dict(output_tool)
        out_tool["eager_input_streaming"] = True
        tool_defs = ([dict(t, eager_input_streaming=True) for t in READ_TOOLS] if read_tools else []) + [out_tool]
        content: list[dict] = []
        if shared_context:
            content.append({"type": "text", "text": shared_context, "cache_control": {"type": "ephemeral"}})
        content.append({"type": "text", "text": user})
        messages: list[dict] = [{"role": "user", "content": content}]
        result = CallResult(data=None, model=model)
        nudges = 0
        schema_retries = 0
        for turn in range(max_turns):
            result.turns = turn + 1
            params = self._params(model, system, messages, tool_defs, max_tokens, effort)
            t0 = time.monotonic()
            msg = self._request(params)
            self.calls += 1
            served = getattr(msg, "model", None) or model
            result.usd += self.costs.add(phase, served if isinstance(served, str) else model,
                                         getattr(msg, "usage", None), time.monotonic() - t0)
            result.model = served if isinstance(served, str) else model
            stop = getattr(msg, "stop_reason", "") or ""
            result.stop_reason = stop
            blocks = list(getattr(msg, "content", []) or [])
            for b in blocks:
                bt = getattr(b, "type", "")
                if bt == "thinking" and getattr(b, "thinking", ""):
                    result.thinking.append(b.thinking)
                elif bt == "text" and getattr(b, "text", ""):
                    result.text += b.text
            if stop == "schema_enforcement_failed":
                schema_retries += 1
                if schema_retries > 1:
                    result.error = "output never matched the schema"
                    return result
                continue
            if stop == "refusal":
                result.error = "the model declined this request"
                return result
            if stop == "pause_turn":
                messages.append({"role": "assistant", "content": blocks})
                continue
            uses = [b for b in blocks if getattr(b, "type", "") == "tool_use"]
            if stop == "max_tokens":
                messages.append({"role": "assistant", "content": blocks})
                if uses:
                    messages.append({"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": u.id, "is_error": True,
                         "content": "Output was cut off at the token limit. Call again with shorter text."} for u in uses]})
                else:
                    messages.append({"role": "user", "content": f"You ran out of space. Call {out_name} now, briefly."})
                continue
            out_uses = [u for u in uses if u.name == out_name]
            if out_uses and stop == "tool_use":
                data = out_uses[-1].input
                problems = _validate(output_tool["input_schema"], data)
                if not problems:
                    result.data = data
                    return result
                messages.append({"role": "assistant", "content": blocks})
                results = []
                for u in uses:
                    if u.name == out_name:
                        results.append({"type": "tool_result", "tool_use_id": u.id, "is_error": True,
                                        "content": "Invalid report: " + "; ".join(problems) + ". Call it again, fixed."})
                    else:
                        results.append({"type": "tool_result", "tool_use_id": u.id,
                                        "content": "Skipped: the report call in the same turn was invalid."})
                messages.append({"role": "user", "content": results})
                continue
            if uses and stop == "tool_use":
                messages.append({"role": "assistant", "content": blocks})
                results = []
                for u in uses:
                    if not read_tools:
                        results.append({"type": "tool_result", "tool_use_id": u.id, "is_error": True,
                                        "content": f"No tools here except {out_name}."})
                        continue
                    text, err = self.tools.execute(u.name, u.input, phase=phase, step_id=step_id)
                    r = {"type": "tool_result", "tool_use_id": u.id, "content": text}
                    if err:
                        r["is_error"] = True
                    results.append(r)
                messages.append({"role": "user", "content": results})
                continue
            # end_turn (or anything else) without the report
            if nudges >= 2:
                result.error = f"the model did not call {out_name}"
                return result
            nudges += 1
            messages.append({"role": "assistant", "content": blocks or [{"type": "text", "text": "(no answer)"}]})
            messages.append({"role": "user", "content": f"Call {out_name} now with your result. Text outside the tool is ignored."})
        result.error = f"no report after {max_turns} turns"
        return result


def json_dumps(v: Any) -> str:
    return json.dumps(v, ensure_ascii=False, default=str)
