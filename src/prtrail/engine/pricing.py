"""Model prices and the cost estimate shown before a review spends anything.

Prices are USD per million tokens: input, output, cache read, cache write.
Anthropic models from Anthropic's published table (cached 2026-12-10; cache write is the
5 minute TTL, 1.25x input). OpenAI models, used by the Codex backend, from OpenAI's API
pricing page (developers.openai.com/api/docs/pricing, read 2026-12-24): standard tier,
short context (up to 272,000 input tokens per request; longer requests cost more and are
not modelled here), cache write at the 30 minute rate.
"""

from __future__ import annotations

from typing import Any, NamedTuple, Optional

DEFAULT_MODEL = "claude-sonnet-5-6"
DEFAULT_DEEP_MODEL = "claude-opus-5-6"   # disprove step, when the walk uses the default model
# The Codex backend runs OpenAI models. Defaults from the Codex models page (Dec 2026): GPT-6.2 Sol for
# everyday work, GPT-6.3 Astra for the hardest work.
CODEX_DEFAULT_MODEL = "gpt-6.2-sol"
CODEX_DEEP_MODEL = "gpt-6.3-astra"


class Price(NamedTuple):
    input: float
    output: float
    cache_read: float
    cache_write: float


PRICES: dict[str, Price] = {
    "claude-sonnet-5-6": Price(2.00, 10.00, 0.10, 2.50),
    "claude-sonnet-5": Price(2.00, 10.00, 0.20, 2.50),
    "claude-opus-5-6": Price(4.00, 20.00, 0.20, 5.00),
    "claude-opus-5": Price(5.00, 25.00, 0.50, 6.25),
    "claude-haiku-5-5": Price(0.10, 0.50, 0.01, 0.125),
    "claude-fable-5-2": Price(8.00, 40.00, 0.20, 10.00),
    "claude-opus-4-8": Price(5.00, 25.00, 0.50, 6.25),
    "claude-sonnet-4-6": Price(3.00, 15.00, 0.30, 3.75),
    "claude-haiku-4-5": Price(1.00, 5.00, 0.10, 1.25),
    # OpenAI, for the Codex backend
    "gpt-6.3-astra": Price(8.00, 40.00, 0.40, 10.00),
    "gpt-6.2-sol": Price(2.00, 10.00, 0.10, 2.50),
    "gpt-6.1-terra": Price(1.00, 5.00, 0.05, 1.25),
    "gpt-6-luna": Price(0.10, 0.50, 0.01, 0.125),
}
OPENAI_MODELS = ("gpt-6.2-sol", "gpt-6.3-astra", "gpt-6.1-terra", "gpt-6-luna")

ALIASES = {
    "sonnet": "claude-sonnet-5-6",
    "opus": "claude-opus-5-6",
    "haiku": "claude-haiku-5-5",
    "fable": "claude-fable-5-2",
    "sol": "gpt-6.2-sol",
    "astra": "gpt-6.3-astra",
    "terra": "gpt-6.1-terra",
    "luna": "gpt-6-luna",
}

EFFORTS = ("low", "medium", "high", "xhigh", "max")


def resolve_model(name: Optional[str]) -> str:
    if not name:
        return DEFAULT_MODEL
    n = name.strip()
    return ALIASES.get(n.lower(), n)


DEEP_EFFORTS = ("high", "xhigh", "max")


def is_openai_model(name: Optional[str]) -> bool:
    """True for OpenAI model ids (the Codex backend's), false for Claude ids."""
    m = resolve_model(name).lower()
    return m.startswith(("gpt-", "o1", "o3", "o4", "codex-")) or m in OPENAI_MODELS


def default_model_for(backend: Optional[str]) -> str:
    """The walk model a backend uses when none is given: GPT-6.2 Sol on Codex, else Sonnet."""
    return CODEX_DEFAULT_MODEL if backend == "codex" else DEFAULT_MODEL


def model_for_backend(model: Optional[str], backend: Optional[str], *, explicit: bool = False) -> str:
    """The model to run on ``backend``. A model the user named wins; a default that belongs to the other
    vendor (the config's Sonnet on Codex, a GPT model on a Claude backend) is swapped for that backend's
    default, because Codex can't run Claude models and Claude can't run GPT models."""
    m = resolve_model(model) if model else default_model_for(backend)
    if explicit:
        return m
    if backend == "codex" and not is_openai_model(m):
        return CODEX_DEFAULT_MODEL
    if backend != "codex" and is_openai_model(m):
        return DEFAULT_MODEL
    return m


def deep_model_for(model: Optional[str], deep_model: Optional[str] = None, effort: Optional[str] = None) -> str:
    """The model the disprove step uses.

    The one asked for with ``--deep-model``; else the default deep model when the walk uses the
    default model at high effort or above; else the walk model itself. A real review on Dec 23
    spent 70% of its cost on an Opus disprove step at low effort, so Opus is now opt-in below high.
    On Codex the same rule picks GPT-6.3 Astra after the default GPT-6.2 Sol.
    """
    if deep_model:
        return resolve_model(deep_model)
    m = resolve_model(model)
    if m == DEFAULT_MODEL and (effort or "medium") in DEEP_EFFORTS:
        return DEFAULT_DEEP_MODEL
    if m == CODEX_DEFAULT_MODEL and (effort or "medium") in DEEP_EFFORTS:
        return CODEX_DEEP_MODEL
    return m


def price_for(model: str) -> tuple[Price, bool]:
    """Price for a model id, and whether it was known (unknown ids priced as the default)."""
    m = resolve_model(model)
    if m in PRICES:
        return PRICES[m], True
    for k, v in PRICES.items():
        if m.startswith(k):
            return v, True
    if is_openai_model(m):
        return PRICES[CODEX_DEFAULT_MODEL], False
    return PRICES[DEFAULT_MODEL], False


def cost_usd(model: str, *, input_tokens: int = 0, output_tokens: int = 0, cache_read: int = 0,
             cache_write: int = 0) -> float:
    p, _ = price_for(model)
    return (input_tokens * p.input + output_tokens * p.output + cache_read * p.cache_read
            + cache_write * p.cache_write) / 1_000_000


# Rough output tokens per call, thinking included, by effort.
_OUT_PER_CALL = {"low": 900, "medium": 1800, "high": 3200, "xhigh": 4500, "max": 7000}


# Claude Code runs every call as its own agent loop: a fresh process that writes its system prompt to
# the cache, then several turns that read files whole. Measured on one real review (Dec 23 2026, sample
# repo, 201 logic lines, sonnet walk at low effort, opus disprove): the walk and passes cost CC_WALK_FACTOR
# times this estimate and each disprove check CC_DEEP_FACTOR times. One run is thin evidence; the range
# is kept wide and `prtrail stats` shows estimate against actual so these can be re-fitted.
CC_WALK_FACTOR = 3.4
CC_DEEP_FACTOR = 12.0
CC_SECONDS_PER_CALL = 14


def estimate_cost(triage_result: Any, model: str = DEFAULT_MODEL, effort: str = "medium", *,
                  fast: Optional[bool] = None, deep_model: Optional[str] = None,
                  steps: Optional[int] = None, backend: str = "api", rechecks: int = 0,
                  final_passes: bool = True) -> dict[str, Any]:
    """Expected cost, time and coverage of a review, without calling a model.

    ``triage_result`` is a ``triage.TriageResult``. ``steps`` is the planned
    number of walk steps when the graph has been built; otherwise it is
    estimated from changed logic lines. A re-review passes ``rechecks`` (earlier findings whose code
    changed, one fix check each on the deep model) and ``final_passes=False`` (it keeps the earlier goals,
    story and checklist, so the whole-picture, story and checklist calls are not made).
    """
    model = resolve_model(model)
    deep = deep_model_for(model, deep_model, effort)
    effort = effort if effort in _OUT_PER_CALL else "medium"
    logic_lines = int(triage_result.logic_lines)
    logic_files = len(triage_result.logic_files)
    is_fast = triage_result.fast if fast is None else fast
    n_steps = steps if steps is not None else max(1, min(400, round(logic_lines / 22) + logic_files))
    out_call = _OUT_PER_CALL[effort]
    shared_ctx = 3000 + 40 * len(triage_result.files)
    calls = []  # (model, fresh_in, cached_in, out, on the deep model)
    if is_fast:
        calls.append((model, 1500 + logic_lines * 14, shared_ctx, out_call * 2, False))
        n_find = max(1, round(n_steps * 0.4))
    else:
        for _ in range(n_steps):
            calls.append((model, 2400, shared_ctx, out_call, False))
            # about one tool round trip per step
            calls.append((model, 1500, shared_ctx + 2400, 300, False))
        n_find = max(1, round(n_steps * 0.5))
    for _ in range(n_find + max(0, int(rechecks))):
        calls.append((deep, 3500, 0, out_call // 2 + 300, True))
    for _ in range(3 if final_passes else 0):  # whole picture, story, checks
        calls.append((model, 6000, shared_ctx, out_call, False))
    usd_walk = usd_deep = 0.0
    tin = tout = 0
    for m, fresh, cached, out, is_deep in calls:
        p, _ = price_for(m)
        c = (fresh * p.input + cached * p.cache_read + out * p.output) / 1_000_000
        if is_deep:
            usd_deep += c
        else:
            usd_walk += c
        tin += fresh + cached
        tout += out
    usd_walk += shared_ctx * price_for(model)[0].cache_write / 1_000_000
    per_call = {"low": 8, "medium": 14, "high": 22, "xhigh": 30, "max": 45}[effort]
    cc = backend in ("claude-code", "codex")
    if cc:
        usd_walk *= CC_WALK_FACTOR
        usd_deep *= CC_DEEP_FACTOR
        tin = int(tin * CC_WALK_FACTOR)
        per_call += CC_SECONDS_PER_CALL
    usd = usd_walk + usd_deep
    secs = len(calls) * per_call
    return {
        "model": model,
        "deep_model": deep,
        "effort": effort,
        "mode": "fast" if is_fast else "full",
        "logic_lines": logic_lines,
        "logic_files": logic_files,
        "steps": n_steps,
        "calls": len(calls),
        "tokens_in": tin,
        "tokens_out": tout,
        "usd": round(usd, 2),
        "usd_walk": round(usd_walk, 2),
        "usd_deep": round(usd_deep, 2),
        "backend": backend,
        "usd_low": round(usd * 0.6, 2),
        "usd_high": round(usd * 1.6, 2),
        "minutes_low": round(secs * 0.6 / 60, 1),
        "minutes_high": round(secs * 1.5 / 60, 1),
        "coverage_note": (f"{logic_lines} changed logic lines in {logic_files} files will be walked; "
                          f"{len(triage_result.files) - logic_files} other files are judged by kind"),
        "known_price": price_for(model)[1],
        "note": ("Estimate from published prices, widened for Codex like Claude Code; Codex runs are not measured yet."
                 if backend == "codex" else
                 "Estimate from published prices, widened for Claude Code from one measured run." if cc
                 else "Estimate from published prices, not measured."),
    }
