"""Estimate a review's cost, time and coverage before any model call.

Uses the engine's triage and pricing when they are installed, otherwise a
line count from ``gh pr view`` or ``git diff --numstat`` and the local price
table below. Never calls a model. The numbers are ranges on purpose: the real
cost depends on how much untouched code the walk pulls in.
"""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from .procutil import TEXT

# USD per million tokens: (input, output, cache read). Anthropic first-party
# rates as of December 2026. The engine's table wins when present.
DEFAULT_PRICES: dict[str, tuple[float, float, float]] = {
    "claude-opus-5-6": (4.00, 20.00, 0.40),
    "claude-sonnet-5-6": (2.00, 10.00, 0.20),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-fable-5-2": (8.00, 40.00, 0.20),
    "gpt-6.2-sol": (2.00, 10.00, 0.10),
    "gpt-6.3-astra": (8.00, 40.00, 0.40),
}
ALIASES = {"opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5",
           "fable": "claude-fable-5-2"}

EFFORT_FACTOR = {"low": 0.6, "medium": 1.0, "high": 1.5, "xhigh": 2.0, "max": 2.8}

NON_LOGIC = re.compile(
    r"(^|/)(tests?|__tests__|spec)/|_test\.py$|\.test\.[jt]sx?$|\.spec\.[jt]sx?$|"
    r"\.(json|ya?ml|toml|ini|cfg|lock|md|txt|csv|svg|png|jpg|snap)$|(^|/)(package-lock|yarn\.lock|poetry\.lock)"
)


@dataclass
class Estimate:
    target: str
    model: str
    effort: str
    deep_model: str = ""
    backend: str = "api"
    files_total: int = 0
    logic_files: int = 0
    logic_lines: int = 0
    other_lines: int = 0
    tokens_in: tuple[int, int] = (0, 0)
    tokens_out: tuple[int, int] = (0, 0)
    usd: tuple[float, float] = (0.0, 0.0)
    seconds: tuple[int, int] = (0, 0)
    mode: str = "full"
    coverage_note: str = ""
    source: str = ""
    notes: list[str] = field(default_factory=list)
    engine_backend: bool = False
    rechecks: int = 0              # re-review: earlier findings that get a fix check
    rereview: bool = False         # re-review: no whole-picture, story or checklist calls
    size: Optional[dict] = None    # SizeNotice when the PR is past one sitting (engine/split.py)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def resolve_model(model: str) -> str:
    return ALIASES.get(model, model)


DEFAULT_WALK_MODEL = "claude-sonnet-5-6"
DEFAULT_DEEP_MODEL = "claude-opus-5-6"


def deep_model_for(model: str, deep_model: Optional[str] = None, effort: Optional[str] = None) -> str:
    """The model the disprove step runs on, chosen the same way the engine chooses it."""
    try:
        from prtrail.engine.pricing import deep_model_for as engine_deep  # type: ignore

        return engine_deep(model, deep_model, effort)
    except Exception:
        if deep_model:
            return resolve_model(deep_model)
        m = resolve_model(model)
        return DEFAULT_DEEP_MODEL if (m == DEFAULT_WALK_MODEL and effort in ("high", "xhigh", "max")) else m


def prices_for(model: str) -> tuple[float, float, float]:
    model = resolve_model(model)
    try:
        from prtrail.engine import pricing  # type: ignore

        table = getattr(pricing, "PRICES", None) or getattr(pricing, "PRICING", None)
        if isinstance(table, dict) and model in table:
            p = table[model]
            if isinstance(p, dict):
                inp = float(p.get("input", p.get("in", 0)))
                out = float(p.get("output", p.get("out", 0)))
                cache = float(p.get("cache_read", inp / 10))
                return (inp, out, cache)
            if isinstance(p, (tuple, list)) and len(p) >= 2:
                return (float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else float(p[0]) / 10)
    except Exception:
        pass
    return DEFAULT_PRICES.get(model, DEFAULT_PRICES["claude-sonnet-5-6"])


def _run(cmd: list[str], cwd: Optional[str] = None) -> Optional[str]:
    try:
        res = subprocess.run(cmd, cwd=cwd, capture_output=True, timeout=30, **TEXT)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return res.stdout if res.returncode == 0 else None


def _numstat_rows(target: str, cwd: Optional[str]) -> tuple[list[tuple[str, int]], str]:
    """(path, changed lines) for each file, and where the numbers came from."""
    if ".." in target and not target.startswith("http"):
        spec = target.replace("--local", "").strip()
        out = _run(["git", "diff", "--numstat", spec], cwd)
        if out is not None:
            rows = []
            for line in out.splitlines():
                parts = line.split("\t")
                if len(parts) == 3:
                    add = int(parts[0]) if parts[0].isdigit() else 0
                    dele = int(parts[1]) if parts[1].isdigit() else 0
                    rows.append((parts[2], add + dele))
            return rows, "git diff --numstat"
    out = _run(["gh", "pr", "view", target, "--json", "files"], cwd)
    if out:
        try:
            data = json.loads(out)
            rows = [(f["path"], int(f.get("additions", 0)) + int(f.get("deletions", 0))) for f in data.get("files", [])]
            return rows, "gh pr view"
        except (ValueError, KeyError):
            pass
    return [], ""


def _engine_triage(target: str, cwd: Optional[str]) -> Optional[tuple[int, int, int, int]]:
    """(files_total, logic_files, logic_lines, other_lines) from the engine, if it can."""
    try:
        from prtrail.engine.target import resolve_target  # type: ignore
        from prtrail.engine import triage  # type: ignore
    except Exception:
        return None
    fn = getattr(triage, "estimate_counts", None) or getattr(triage, "count_lines", None)
    if fn is None:
        return None
    try:
        t = resolve_target(target, cwd=cwd or ".", make_worktree=False)
        try:
            res = fn(t)
        finally:
            t.close()
        if isinstance(res, dict):
            return (int(res.get("files_total", 0)), int(res.get("logic_files", 0)),
                    int(res.get("logic_lines", 0)), int(res.get("other_lines", 0)))
    except Exception:
        return None
    return None


def estimate(target: str, model: str = "claude-sonnet-5-6", effort: str = "medium",
             cwd: Optional[str] = None, fast: Optional[bool] = None,
             counts: Optional[tuple[int, int, int, int]] = None,
             deep_model: Optional[str] = None, backend: str = "api", rereview: Optional[dict] = None) -> Estimate:
    """``rereview`` (from ``engine.rereview.plan_counts``) prices a re-review: only the new commits are walked,
    each earlier finding whose code changed gets one fix check, and the closing passes are not made."""
    model = resolve_model(model)
    est = Estimate(target=target, model=model, effort=effort, deep_model=deep_model_for(model, deep_model, effort),
                   backend=backend or "api")
    est.rechecks = int((rereview or {}).get("rechecks") or 0)
    est.rereview = rereview is not None
    if rereview is not None:
        n = int(rereview.get("commits") or 0)
        est.notes.append(f"Re-review: only the {n or 'new'} commit{'s' if n != 1 else ''} since the earlier review "
                         f"{'is' if n == 1 else 'are'} walked. {est.rechecks} of {rereview.get('earlier_findings', 0)} "
                         f"earlier findings {'sits' if est.rechecks == 1 else 'sit'} in changed code and "
                         f"{'gets' if est.rechecks == 1 else 'get'} a fix check; the rest stay open without a model call.")
    return _for_backend(_estimate(est, target, effort, cwd, fast, counts))


# Claude Code runs its own agent loop: it tends to read whole files with Read (up to 2,000 lines) where
# the api engine reads line ranges, and every turn re-sends the conversation. These factors widen the api
# estimate to cover that; they are a guess until real Claude Code runs are measured.
CLAUDE_CODE_TOKEN_FACTOR = (1.3, 2.5)
CLAUDE_CODE_TIME_FACTOR = (1.3, 2.5)


CODEX_NOTE = ("Codex backend: on a ChatGPT plan this draws on your plan's Codex usage limits instead of billing "
              "you; the cost shown is the OpenAI API price of the same tokens. With CODEX_API_KEY it is billed to "
              "that key.")


def _for_backend(est: Estimate) -> Estimate:
    if est.backend == "codex":
        lo, hi = CLAUDE_CODE_TOKEN_FACTOR
        if not getattr(est, "engine_backend", False):
            est.tokens_in = (int(est.tokens_in[0] * lo), int(est.tokens_in[1] * hi))
            est.tokens_out = (int(est.tokens_out[0] * lo), int(est.tokens_out[1] * hi))
            est.usd = (round(est.usd[0] * lo, 2), round(est.usd[1] * hi, 2))
            tlo, thi = CLAUDE_CODE_TIME_FACTOR
            est.seconds = (int(est.seconds[0] * tlo), int(est.seconds[1] * thi))
        est.notes.append(CODEX_NOTE)
        est.notes.append("Codex runs each call as its own agent loop, like Claude Code, so the range is widened the "
                         "same way. No Codex run has been measured yet, so treat it as rough.")
        return est
    if est.backend != "claude-code":
        return est
    if getattr(est, "engine_backend", False):
        est.notes.append("Claude Code backend: on a Claude plan this draws on your plan's usage limits instead of "
                         "billing you; the cost is the API price of the same tokens, which is also what Claude Code "
                         "reports. With an API key it is billed to that key.")
        est.notes.append("Claude Code runs each call as its own agent loop, so it uses several times the tokens of "
                         "the api engine. The range is fitted to one measured review (Dec 23) and is rough.")
        return est
    lo, hi = CLAUDE_CODE_TOKEN_FACTOR
    est.tokens_in = (int(est.tokens_in[0] * lo), int(est.tokens_in[1] * hi))
    est.tokens_out = (int(est.tokens_out[0] * lo), int(est.tokens_out[1] * hi))
    est.usd = (round(est.usd[0] * lo, 2), round(est.usd[1] * hi, 2))
    tlo, thi = CLAUDE_CODE_TIME_FACTOR
    est.seconds = (int(est.seconds[0] * tlo), int(est.seconds[1] * thi))
    est.notes.append("Claude Code backend: on a Claude plan this draws on your plan's usage limits instead of "
                     "billing you; the cost is the API price of the same tokens, which is also what Claude Code "
                     "reports. With an API key it is billed to that key.")
    est.notes.append(f"Claude Code's own loop usually reads more code per step than the api engine, so tokens are "
                     f"{lo} to {hi} times the api estimate. Real Claude Code runs have not been measured yet.")
    return est


def _estimate(est: Estimate, target: str, effort: str, cwd: Optional[str], fast: Optional[bool],
              counts: Optional[tuple[int, int, int, int]]) -> Estimate:
    model = est.model
    if counts is None:
        counts = _engine_triage(target, cwd)
        if counts is not None:
            est.source = "engine triage"
    else:
        est.source = "given counts"
    if counts is None:
        rows, src = _numstat_rows(target, cwd)
        est.source = src or "unknown"
        if rows:
            logic = [(p, n) for p, n in rows if not NON_LOGIC.search(p)]
            counts = (len(rows), len(logic), sum(n for _, n in logic),
                      sum(n for p, n in rows if NON_LOGIC.search(p)))
    if counts is None:
        est.notes.append("Could not count the changed lines (no engine triage, gh or git diff). "
                         "Showing the estimate for a medium PR of about 400 logic lines.")
        counts = (8, 5, 400, 200)
    est.files_total, est.logic_files, est.logic_lines, est.other_lines = counts

    small = est.logic_lines <= 250 and est.logic_files <= 3
    est.mode = "fast" if (fast is True or (fast is None and small)) else "full"
    factor = EFFORT_FACTOR.get(effort, 1.0) * (0.6 if est.mode == "fast" else 1.0)

    engine = _engine_estimate(est)
    if engine is not None:
        return _with_coverage_note(est)

    lines = max(est.logic_lines, 1)
    base_in = 25_000 + lines * 45 + est.other_lines * 2      # walk, context and passes
    base_out = 6_000 + lines * 6
    tin = int(base_in * factor)
    tout = int(base_out * factor)
    est.tokens_in = (int(tin * 0.7), int(tin * 1.4))
    est.tokens_out = (int(tout * 0.7), int(tout * 1.5))
    # The disprove step re-checks about one finding per two walk steps on the deep model, with
    # fresh context each time (no prompt cache). The rest runs on the walk model, where about
    # half of the input is served from the prompt cache after the first call.
    n_steps = max(1, round(lines / 22) + max(est.logic_files, 1))
    n_checks = max(1, round(n_steps * (0.4 if est.mode == "fast" else 0.5))) + est.rechecks
    deep_in = n_checks * 3_500
    deep_out = int(n_checks * 1_200 * EFFORT_FACTOR.get(effort, 1.0))
    w_in, w_out, w_cache = prices_for(model)
    d_in, d_out, _ = prices_for(est.deep_model)

    def usd(ti: int, to: int) -> float:
        di, do = min(deep_in, int(ti * 0.4)), min(deep_out, int(to * 0.4))
        wi, wo = ti - di, to - do
        walk = wi * 0.5 * w_in + wi * 0.5 * w_cache + wo * w_out
        deep = di * d_in + do * d_out
        return round((walk + deep) / 1_000_000, 2)
    est.usd = (usd(est.tokens_in[0], est.tokens_out[0]), usd(est.tokens_in[1], est.tokens_out[1]))
    secs = 20 + lines * 0.25 * factor
    est.seconds = (int(secs * 0.7), int(secs * 1.6))

    return _with_coverage_note(est)


def _engine_estimate(est: Estimate) -> Optional[dict]:
    """Fill ``est`` from the engine's call-by-call price model, if the engine is installed.

    The engine prices each planned call on the model that will make it: walk steps, tool round
    trips and the whole-picture passes on the walk model (with the prompt cache), and the
    disprove step on the deep model, fresh each time.
    """
    try:
        from types import SimpleNamespace

        from prtrail.engine.pricing import estimate_cost  # type: ignore
    except Exception:
        return None
    try:
        shim = SimpleNamespace(logic_lines=est.logic_lines, logic_files=[None] * est.logic_files,
                               files=[None] * max(est.files_total, est.logic_files), fast=est.mode == "fast")
        e = estimate_cost(shim, est.model, est.effort, fast=est.mode == "fast", deep_model=est.deep_model or None,
                          backend=est.backend, rechecks=est.rechecks, final_passes=not est.rereview)
        est.engine_backend = True
    except Exception:
        return None
    est.deep_model = e.get("deep_model", est.deep_model)
    tin, tout = int(e["tokens_in"]), int(e["tokens_out"])
    est.tokens_in = (int(tin * 0.6), int(tin * 1.6))
    est.tokens_out = (int(tout * 0.6), int(tout * 1.6))
    est.usd = (float(e["usd_low"]), float(e["usd_high"]))
    est.seconds = (int(float(e["minutes_low"]) * 60), int(float(e["minutes_high"]) * 60))
    return e


def _with_coverage_note(est: Estimate) -> Estimate:
    if est.size is None:
        try:
            from prtrail.engine.split import size_notice

            n = size_notice(est.logic_lines, est.logic_files, [])
            est.size = n.model_dump(mode="json") if n is not None else None
        except Exception:
            est.size = None
    if est.logic_lines > 20_000:
        est.coverage_note = ("Over 20,000 changed logic lines: expect a coverage gap and a likely "
                             "\"Can't judge\" verdict unless the budget is raised.")
    else:
        est.coverage_note = "Expected to review all changed logic lines (verdict needs 90%)."
    return est


def _fmt_secs(s: int) -> str:
    return f"{s} s" if s < 90 else f"{round(s / 60)} min"


def _size_lines(size: Optional[dict]) -> list[str]:
    if not size:
        return []
    out = [f"  Size            {size.get('headline', '')}. {size.get('why', '')}"]
    if size.get("proposal"):
        out.append(f"                  {size['proposal']}")
    elif size.get("over_lines"):
        out.append("                  The story screen proposes a reading split by entrypoint once the walk is "
                   "planned (`prtrail estimate` shows it now).")
    return out


def format_estimate(est: Estimate, budget: Optional[float] = None) -> str:
    lines = [
        f"Estimate for {est.target}",
        f"  Model           {est.model}, {est.effort} effort, {est.mode} mode"
        + (", through Claude Code" if est.backend == "claude-code" else ", through Codex" if est.backend == "codex" else "")
        + (f"; disprove step on {est.deep_model}" if est.deep_model and est.deep_model != est.model else ""),
        f"  Changed files   {est.files_total} ({est.logic_files} logic)",
        f"  Changed lines   {est.logic_lines:,} logic, {est.other_lines:,} tests, config and other",
        f"  Tokens          {est.tokens_in[0]:,} to {est.tokens_in[1]:,} in, "
        f"{est.tokens_out[0]:,} to {est.tokens_out[1]:,} out",
        (f"  Cost            ${est.usd[0]:.2f} to ${est.usd[1]:.2f} at API prices (on a Claude plan: plan usage, not billed)"
         if est.backend == "claude-code" else
         f"  Cost            ${est.usd[0]:.2f} to ${est.usd[1]:.2f} at OpenAI API prices (on a ChatGPT plan: plan usage, not billed)"
         if est.backend == "codex" else
         f"  Cost            ${est.usd[0]:.2f} to ${est.usd[1]:.2f}"),
        f"  Time            {_fmt_secs(est.seconds[0])} to {_fmt_secs(est.seconds[1])}",
        f"  Coverage        {est.coverage_note}",
    ]
    lines += _size_lines(est.size)
    if budget is not None:
        state = "within" if est.usd[1] <= budget else "may go over"
        lines.append(f"  Budget          ${budget:.2f} ({state} budget)")
    if est.source:
        lines.append(f"  Counted with    {est.source}")
    for n in est.notes:
        lines.append(f"  Note: {n}")
    lines.append("  No model was called for this estimate.")
    return "\n".join(lines)
