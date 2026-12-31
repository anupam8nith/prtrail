"""The prtrail review engine.

Typical use::

    from prtrail.engine import resolve_target, run_review
    target = resolve_target("https://github.com/o/r/pull/12", cwd=".")
    state = run_review(target, emitter, model="claude-sonnet-5-6", effort="medium", budget_usd=5.0)

Modules: target (what to review), diff, triage, pygraph / tsgraph (with tsimports,
and tsregex as its fallback) / graph
(call graph and walk plan), rules (TOML rule packs), llm (API wrapper),
prompts, disprove, anchor, verdict, scoring, coverage, pricing, pipeline,
hooks (rebut and ask for the server), repo_rules (the repo's guidance files, read
at the base commit), learnings (learnings.toml: rules, answers, trade-offs),
fake (scripted client for tests).
"""

from .pipeline import engine_ask, engine_rebut, initial_state, run_review  # noqa: F401
from .learnings import record_tradeoff  # noqa: F401
from .pricing import estimate_cost  # noqa: F401
from .target import ReviewTarget, resolve_target  # noqa: F401
