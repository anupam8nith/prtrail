"""A blind second review of a saved session, then a comparison with the first (decision 4).

``run_rerun(store, session_id, model=..., effort=...)`` reviews the same base..head again as run "B":

* **Blind.** Run B starts from an empty state. No prompt it sends contains anything run A wrote: not its
  findings, verdict, narration, question texts, answers to them, goal judgements or story. The PR's stated
  goals go in reset to "pending". What the user taught prtrail (Teach rules, answers saved with "remember",
  intended trade-offs in learnings.toml) still applies, because those are facts from the user, not model
  opinions. Run B asks no questions of its own (``question_cap=0``); it writes assumptions instead, since
  the questions screen belongs to run A.
* **Same steps.** Triage, the call graph and the walk plan are computed locally from the same commits and the
  same fast or full mode, with no model call, so both runs walk the same steps. The run checks that its step
  list matches run A's and says so in its narration.
* **One session.** Run B's whole state is written under ``other_runs.B`` of the same session (its events are
  tagged run id "B"), so the session list still shows one review with 2 runs and run A stays the review you read.
* **Then reconcile** (``engine/reconcile.py``): match findings, cross-check the ones only one run made with
  the other run's model, and store the result in ``compare``, with a reconciled verdict by the usual rules.
"""

from __future__ import annotations

import copy
import os
import time
from pathlib import Path
from typing import Any, Callable, Optional

from ..models import Compare, PullRequest
from .backends import API, CLAUDE_CODE, CLI_BACKENDS, CODEX, make_llm
from .disprove import disprove_one
from .gitutil import CodeSource, GitError, run_git
from ..procutil import pid_alive
from .llm import BudgetExceeded, CostTracker, LLMError, ToolLog
from .pipeline import _now, _Run, clean_text, initial_state, session_backend
from .pricing import (CODEX_DEEP_MODEL, CODEX_DEFAULT_MODEL, DEFAULT_MODEL, cost_usd, deep_model_for,
                      is_openai_model, resolve_model)
from .reconcile import CHECKED_SEVERITIES, reconcile
from .target import ReviewTarget, _add_worktree

RUN_B = "B"
PREFIX = f"other_runs.{RUN_B}"


class RerunError(ValueError):
    """A second opinion can't start. ``str(e)`` is one sentence that says why and what to do."""


# --------------------------------------------------------------------------
# Checks before a rerun
# --------------------------------------------------------------------------

def default_second_model(state: dict, backend: Optional[str] = None) -> str:
    """A different model from run A's by default.

    On a Claude backend: Opus after Sonnet, Sonnet after anything else (unchanged default). On Codex:
    GPT-6.3 Astra after GPT-6.2 Sol, GPT-6.2 Sol after anything else, so asking for ``--backend codex``
    alone gives a cross-vendor second opinion on OpenAI's everyday model.
    """
    m = resolve_model((state.get("run") or {}).get("model") or DEFAULT_MODEL)
    if backend == CODEX:
        return CODEX_DEEP_MODEL if m == CODEX_DEFAULT_MODEL else CODEX_DEFAULT_MODEL
    if backend is None and is_openai_model(m):
        # run A ran on Codex and B stays there
        return CODEX_DEEP_MODEL if m == CODEX_DEFAULT_MODEL else CODEX_DEFAULT_MODEL
    return "claude-opus-5-6" if "sonnet" in m else "claude-sonnet-5-6"


def codex_available() -> bool:
    """True when the Codex CLI is installed here (no model call, no sign-in check)."""
    try:
        from .backends.codex import find_binary
        return find_binary() is not None
    except Exception:
        return False


def second_opinion_backends(state: dict) -> list[str]:
    """Backends to offer for a second opinion: the Claude ones always, Codex when it is installed (or run A
    used it). Codex runs another vendor's models, which disagree more usefully than a second Claude run."""
    out = [API, CLAUDE_CODE]
    a_backend = ((state.get("run") or {}).get("manifest") or {}).get("backend") or (state.get("run") or {}).get("backend")
    if codex_available() or a_backend == CODEX:
        out.append(CODEX)
    return out


def second_opinion_hint(state: dict) -> str:
    """One line suggesting Codex for a cross-vendor second opinion, or "" when it does not apply."""
    a_backend = ((state.get("run") or {}).get("manifest") or {}).get("backend") or (state.get("run") or {}).get("backend")
    if a_backend == CODEX or not codex_available():
        return ""
    return ("Codex is installed: `--backend codex` gets a second opinion from OpenAI models, which tends to disagree "
            "more usefully than a second Claude run.")


def check_can_rerun(state: dict, source: str = "live") -> None:
    run = state.get("run") or {}
    if source != "live":
        raise RerunError("This is a replayed sample, not a review of code on your machine, so it can't get a second "
                         "opinion; fix: review a real PR with `prtrail review`, then ask for one there.")
    if run.get("status") != "done":
        what = {"running": "is still running", "queued": "has not started", "paused": "was interrupted",
                "failed": "failed"}.get(str(run.get("status")), "has not finished")
        raise RerunError(f"Run A {what}, and a second opinion needs a finished review to compare with; fix: let it "
                         f"finish (or review again), then ask for a second opinion.")
    cmp_ = state.get("compare") or {}
    if cmp_.get("status") in ("running", "reconciling") and _pid_alive(cmp_.get("pid")):
        raise RerunError("A second opinion is already running for this review; wait for it to finish.")


def backend_problem(backend: str) -> Optional[str]:
    """Why ``backend`` can't run here, or None. Cheap: no model call."""
    from .scripted import fake_llm_enabled
    if fake_llm_enabled():
        return None
    if backend == CLAUDE_CODE:
        from .backends.claude_code import find_binary
        if find_binary() is None:
            return ("The Claude Code CLI (`claude`) was not found; fix: install Claude Code and sign in, or pick the "
                    "API backend.")
        return None
    if backend == CODEX:
        from .backends.codex import find_binary as find_codex
        if find_codex() is None:
            return ("The Codex CLI (`codex`) was not found; fix: install Codex and sign in with `codex login`, or "
                    "pick another backend.")
        return None
    if not os.environ.get("ANTHROPIC_API_KEY"):
        return ("ANTHROPIC_API_KEY is not set, so the API backend can't call a model; fix: export the key before "
                "`prtrail open`, or pick the Claude Code backend.")
    return None


def _pid_alive(pid: Any) -> bool:
    return pid_alive(pid)


def fail_stale_compares(store: Any) -> list[str]:
    """Mark second opinions whose process is gone (Ctrl+C, closed terminal) as failed. Returns session ids."""
    out = []
    for s in store.list_sessions():
        try:
            state = store.get_state(s["id"])
        except Exception:
            continue
        c = state.get("compare") or {}
        if c.get("status") in ("running", "reconciling") and not _pid_alive(c.get("pid")):
            store.emitter(s["id"], run_id=RUN_B).emit("merge", "compare", {
                "status": "failed", "finished_at": _now(),
                "message": "The second opinion was interrupted before it finished. Ask for a new one to compare."},
                "Second opinion interrupted")
            out.append(s["id"])
    return out


# --------------------------------------------------------------------------
# Target and estimate
# --------------------------------------------------------------------------

def rerun_target(state: dict) -> ReviewTarget:
    """The same repository, base and head as run A, with a worktree at the head (reused when it still exists)."""
    run = state.get("run") or {}
    m = run.get("manifest") or {}
    repo = m.get("repo_path") or m.get("repo_dir")
    pr = state.get("pr") or {}
    base, head = m.get("base_sha") or pr.get("base_sha"), m.get("head_sha") or pr.get("head_sha")
    if not repo or not Path(repo).is_dir() or not base or not head:
        raise RerunError(f"The reviewed repository ({repo or 'unknown'}) is no longer on this machine, so the same "
                         f"commits can't be read; fix: review the PR again with `prtrail review`.")
    for sha in (base, head):
        try:
            run_git(["cat-file", "-e", f"{sha}^{{commit}}"], repo)
        except GitError:
            raise RerunError(f"Commit {sha[:10]} is no longer in {repo}, so the same diff can't be read; fix: fetch "
                             f"it again, or review the PR again with `prtrail review`.")
    wt = m.get("worktree_path")
    ok = False
    if wt and Path(wt).is_dir():
        try:
            ok = run_git(["rev-parse", "HEAD"], wt).strip() == head
        except GitError:
            ok = False
    if not ok:
        wt, _ = _add_worktree(repo, head, Path(repo).name)
    blind_pr = copy.deepcopy(pr)
    blind_pr["goals"] = [{"id": g.get("id"), "text": g.get("text", ""), "status": "pending", "reason": ""}
                         for g in pr.get("goals") or []]
    return ReviewTarget(repo_path=repo, base_sha=base, head_sha=head, pr=PullRequest.model_validate(blind_pr),
                        worktree_path=wt)


def _counts(state: dict) -> tuple[int, int, int, int]:
    files = state.get("files") or []
    logic = [f for f in files if f.get("kind") in ("logic", "migration")]
    other = [f for f in files if f.get("kind") not in ("logic", "migration")]
    cov = state.get("coverage") or {}
    logic_lines = int(cov.get("logic_lines_total") or 0) or sum(int(f.get("additions") or 0) for f in logic)
    return (len(files), len(logic), logic_lines,
            sum(int(f.get("additions") or 0) + int(f.get("deletions") or 0) for f in other))


def rerun_estimate(state: dict, *, model: Optional[str] = None, effort: Optional[str] = None,
                   backend: Optional[str] = None, budget_usd: Optional[float] = None) -> dict:
    """What a second opinion should cost and take, before any model call. Says plainly that it roughly doubles."""
    from ..estimate import estimate, format_estimate

    run = state.get("run") or {}
    backend = backend or session_backend(state)[0]
    model = resolve_model(model or default_second_model(state, backend))
    effort = effort or run.get("effort") or "medium"
    pr = state.get("pr") or {}
    label = f"{pr.get('repo', '')}" + (f" #{pr['number']}" if pr.get("number") else "") + " (second opinion)"
    est = estimate(label.strip(), model=model, effort=effort, fast=run.get("mode") == "fast", counts=_counts(state),
                   backend=backend)
    # cross-checks: one fresh disprove call per medium-or-higher finding only one run makes
    n_a = sum(1 for f in state.get("findings") or []
              if f.get("status") in ("confirmed", "potential", "disputed") and f.get("severity") in CHECKED_SEVERITIES)
    max_checks = 2 * n_a + 2
    a_deep = ((run.get("manifest") or {}).get("models") or {}).get("deep") or run.get("model") or DEFAULT_MODEL
    per = max(cost_usd(est.deep_model or model, input_tokens=9000, output_tokens=2500),
              cost_usd(a_deep, input_tokens=9000, output_tokens=2500))
    check_usd = round(per * max_checks, 2)
    a_cost = float((state.get("cost") or {}).get("usd") or 0.0)
    usage = "plan usage" if backend in CLI_BACKENDS else "cost"
    doubles = (f"A second opinion is a second full review, so it roughly doubles this review's {usage}"
               + (f" (run A: ${a_cost:.2f}" + (" at API prices" if backend in CLI_BACKENDS else "") + ")" if a_cost else "")
               + f", plus up to {max_checks} cross-checks of findings only one run makes (about ${check_usd:.2f}).")
    lo, hi = est.usd[0], round(est.usd[1] + check_usd, 2)
    text = format_estimate(est, budget_usd)
    return {"model": model, "effort": effort, "backend": backend, "deep_model": est.deep_model, "mode": est.mode,
            "usd": [lo, hi], "seconds": [int(est.seconds[0]), int(est.seconds[1] + 30 * min(max_checks, 6))],
            "review_usd": [est.usd[0], est.usd[1]], "cross_checks": {"max": max_checks, "usd": check_usd},
            "run_a_usd": round(a_cost, 4), "doubles": doubles, "notes": list(est.notes),
            "text": text + "\n  " + doubles, "budget_usd": budget_usd,
            "record": {"usd": [round(lo, 4), round(hi, 4)], "seconds": [int(est.seconds[0]), int(est.seconds[1])],
                       "model": model, "deep_model": est.deep_model, "backend": backend, "mode": est.mode,
                       "logic_lines": est.logic_lines, "source": "run A's triage"}}


# --------------------------------------------------------------------------
# The blind run
# --------------------------------------------------------------------------

class _Prefixed:
    """Forwards every event of run B under ``other_runs.B`` of the session."""

    def __init__(self, emitter: Any, prefix: str, progress: Optional[Callable[[str], None]] = None) -> None:
        self.emitter = emitter
        self.prefix = prefix
        self.progress = progress

    def emit(self, op: str, path: str, value: Any, label: str = "") -> Any:
        ev = self.emitter.emit(op, f"{self.prefix}.{path}", value, label)
        if self.progress is not None and label and (path == "run" or (path == "narration" and isinstance(value, dict)
                                                                     and value.get("kind") == "warning")):
            try:
                self.progress(label)
            except Exception:
                pass
        return ev


class _BlindRun(_Run):
    """Run B: an ordinary review, plus a check that it walks the same steps as run A."""

    def __init__(self, *a: Any, a_steps: Optional[list[dict]] = None, **kw: Any) -> None:
        super().__init__(*a, **kw)
        self.a_steps = a_steps or []

    def start(self) -> None:
        super().start()
        self.narrate("Second opinion, run blind: this review does not see run A's findings, verdict, notes or answers. "
                     "Your Teach rules and saved trade-offs still apply.", phase="fetch")

    def do_graph(self) -> None:
        super().do_graph()
        mine = [(st.id, st.title) for st in (self.plan.steps if self.plan else [])]
        theirs = [(st.get("id"), st.get("title")) for st in sorted(self.a_steps, key=lambda s: s.get("index") or 0)]
        same = bool(theirs) and mine[:len(theirs)] == theirs
        self.emit("merge", "run", {"manifest": {**self.out.state.get("run", {}).get("manifest", {}),
                                                "same_steps_as_a": same, "steps_a": len(theirs)}}, "")
        if same and len(mine) == len(theirs):
            self.narrate(f"Walks the same {len(mine)} steps as run A, in the same order, planned locally from the same "
                         f"commits with no model call.", phase="entrypoints")
        elif same:
            self.narrate(f"Walks run A's {len(theirs)} steps plus {len(mine) - len(theirs)} run A did not reach.",
                         phase="entrypoints")
        elif theirs:
            self.narrate(f"The plan differs from run A's ({len(mine)} steps here, {len(theirs)} in run A), so some "
                         f"steps can't be compared one to one.", kind="warning", phase="entrypoints")


def run_rerun(store: Any, session_id: str, *, model: Optional[str] = None, effort: Optional[str] = None,
              backend: Optional[str] = None, backend_options: Optional[dict] = None, budget_usd: float = 5.0,
              deep_model: Optional[str] = None, client: Any = None, check_client: Any = None,
              sleep: Callable[[float], None] = time.sleep, seed: Optional[int] = None,
              progress: Optional[Callable[[str], None]] = None, estimate: Optional[dict] = None) -> dict:
    """Run a blind second review (run B) of a finished session, reconcile it with run A and store both.

    ``client`` answers run B's calls (a fake in tests; None builds the real backend). ``check_client`` answers
    the cross-checks (defaults to ``client``). Returns the session's final state.
    """
    state = store.get_state(session_id)
    check_can_rerun(state, store.source(session_id))
    a_backend, a_options = session_backend(state)
    backend = backend or a_backend
    if backend_options is None:
        backend_options = dict(a_options) if backend == a_backend else (
            {"auth": "auto", "bare": False} if backend == CLAUDE_CODE else {"auth": "auto"} if backend == CODEX else {})
    run_a = state.get("run") or {}
    model = resolve_model(model or default_second_model(state, backend))
    effort = effort or run_a.get("effort") or "medium"
    est = estimate or rerun_estimate(state, model=model, effort=effort, backend=backend, budget_usd=budget_usd)
    target = rerun_target(state)

    top = store.emitter(session_id, run_id=RUN_B)
    b_initial = initial_state(target, model=model, effort=effort, budget_usd=budget_usd, backend=backend)
    b_initial["id"] = session_id
    b_initial["run"].update({"id": RUN_B, "mode": run_a.get("mode", "full"), "estimate": est.get("record", {})})
    top.emit("set", PREFIX, b_initial, f"Second opinion started: {model}, {effort} effort")
    top.emit("set", "compare", Compare(status="running", estimate={k: v for k, v in est.items() if k != "record"},
                                       started_at=_now()).model_dump(mode="json") | {"pid": os.getpid()},
             "Second opinion running")
    out = _Prefixed(top, PREFIX, progress)
    run = _BlindRun(target, out, model=model, effort=effort, budget_usd=budget_usd,
                    fast=run_a.get("mode") == "fast", client=client, deep_model=deep_model, memory_rules=None,
                    run_id=RUN_B, sleep=sleep, seed=seed, question_cap=0,
                    finding_budget=int(state.get("finding_budget") or 7), use_fallbacks=True, resume_state=None,
                    backend=backend, backend_options=backend_options,
                    repo_rules=bool(((run_a.get("manifest") or {}).get("repo_rules") or {}).get("enabled", True)),
                    a_steps=state.get("steps") or [])
    try:
        run.start()
        run.do_triage()
        run.do_graph()
        run.do_walk()
        run.do_disprove()
        run.do_anchor()
        run.do_budget()
        run.do_whole_picture()
        run.do_story()
        run.do_scores()
        run.do_coverage()
        run.do_verdict()
        run.finish()
    except Exception as e:
        out.emit("merge", "run", {"status": "failed", "phase": "failed", "message": f"Review failed: {e}",
                                  "finished_at": _now()}, "Second opinion failed")
        top.emit("merge", "compare", {"status": "failed", "finished_at": _now(),
                                      "message": f"The second opinion stopped: {type(e).__name__}: {e}"},
                 "Second opinion failed")
        raise

    top.emit("merge", "compare", {"status": "reconciling"}, "Comparing the two runs")
    state = store.get_state(session_id)
    state_b = (state.get("other_runs") or {}).get(RUN_B) or {}
    b_cost = float((state_b.get("cost") or {}).get("usd") or 0.0)
    tracker = CostTracker(budget_usd=max(0.25, budget_usd - b_cost))
    check = _checker(state, state_b, target, check_client if check_client is not None else client, tracker, sleep)
    try:
        result = reconcile(state, state_b, check)
    except Exception as e:
        top.emit("merge", "compare", {"status": "failed", "finished_at": _now(),
                                      "message": f"Comparing the runs failed: {type(e).__name__}: {e}"},
                 "Comparison failed")
        raise
    result.update(cost=tracker.cost.model_dump(mode="json"), started_at=(state.get("compare") or {}).get("started_at"),
                  finished_at=_now(), estimate=(state.get("compare") or {}).get("estimate") or {}, pid=None)
    final = Compare.model_validate(result).model_dump(mode="json")
    v, c = final["verdict"], final["counts"]
    top.emit("set", "compare", final, f"Second opinion done: reconciled verdict {v['label']}")
    total = sum(c.values())
    agreed = c.get("both", 0)
    top.emit("append", "narration", {
        "seq": len(state.get("narration") or []) + 1, "phase": "done", "kind": "info",
        "text": clean_text(f"Second opinion by {model} ({effort} effort): the runs agreed on {agreed} of {total} "
                           f"findings; {c.get('settled', 0)} settled by a cross-check. Reconciled verdict: {v['label']}. "
                           f"See the Compare tab.")}, "Second opinion summary")
    return store.get_state(session_id)


def _checker(state_a: dict, state_b: dict, target: ReviewTarget, client: Any, tracker: CostTracker,
             sleep: Callable[[float], None]) -> Callable[[dict, str], Any]:
    """``check(finding, run_id)``: one fresh disprove call of a finding with the *other* run's model and backend."""
    source = CodeSource(root=target.worktree_path, repo_path=target.repo_path, sha=target.head_sha)
    llms: dict[tuple, Any] = {}

    def side(run_id: str) -> tuple[str, str, str, dict]:
        st = state_b if run_id == "A" else state_a  # the run that did NOT raise it checks it
        run = st.get("run") or {}
        m = run.get("manifest") or {}
        model = resolve_model(((m.get("models") or {}).get("deep")) or deep_model_for(run.get("model"), None,
                                                                                         run.get("effort")))
        backend, options = session_backend(st)
        return model, run.get("effort") or "medium", backend, options

    def check(f: dict, run_id: str) -> Any:
        model, effort, backend, options = side(run_id)
        key = (backend, model)
        if key not in llms:
            llms[key] = make_llm(backend, client=client, model=model, effort=effort, source=source,
                                 tool_log=ToolLog(), costs=tracker, sleep=sleep, options=options)
        try:
            return disprove_one(llms[key], f, source.lines, model=model, passes=1)
        except (BudgetExceeded, LLMError) as e:
            from .reconcile import _Unchecked
            return _Unchecked(str(e))

    return check
