"""Run one review end to end and emit every change as an event.

fetch -> triage -> fast path or entrypoints -> walk each lane step by step ->
leftover -> disprove -> anchor -> finding budget -> whole picture, goals and
story -> scores -> coverage -> verdict -> done.

Everything the UI shows arrives through ``emitter.emit``, so a live run and a
replayed fixture look the same. Rate-limit pauses show on ``run.message``; a
spent budget stops the model calls and the review still finishes, honestly
reporting what was not reviewed.
"""

from __future__ import annotations

import copy
import os
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from ..models import Box, Coverage, Event, Finding, Narration, Question, Story, Unknown, apply_event
from . import prompts as P
from .anchor import anchor_quote
from .coverage import compute_coverage
from .diff import load_diff
from .disprove import DisproveResult, cited_code, disprove_one
from .gitutil import CodeSource
from .graph import CodeGraph, PlannedStep, WalkPlan, assign_lines, plan_walk
from .learnings import Learned, collect as collect_learnings, match_tradeoff, tradeoff_reason
from .backends import API, BACKENDS, CLAUDE_CODE, CLI_BACKENDS, CODEX, make_llm
from .llm import BudgetExceeded, CostTracker, LLMError, ToolLog, UsageLimitReached
from .pricing import DEFAULT_MODEL, deep_model_for, resolve_model
from .pygraph import PyIndex
from .repo_rules import RepoConventions, load_repo_conventions
from . import rereview as RR
from .rules import load_rule_packs
from .split import notice_for_plan
from .scoring import RUBRIC_VERSION, auto_checks, implementation_score, local_metrics, simplicity_score
from .target import ReviewTarget
from .tomlmini import loads as toml_loads
from .triage import TriageResult, triage
from .tsgraph import TS_EXT, TsIndex
from .verdict import confidence_from_signals, rank_and_budget, recompute_verdict

TOOL_VERSION = "prtrail 0.1"
CONTEXT_CHARS_PER_STEP = 12_000
SOURCES_SEARCHED = ["PR description", "linked issues", "commit messages", "code and comments", "repo conventions",
                    "saved learnings"]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# Repo memory (Teach rules and remembered answers)
# --------------------------------------------------------------------------

def load_memory(repo_path: Optional[str]) -> tuple[list[str], list[tuple[str, str]]]:
    """Conventions and remembered answers from ``<repo>/.prtrail/memory.toml``, read leniently.

    Kept for callers of v1; reviews now use ``learnings.collect``, which also reads this file.
    """
    rules: list[str] = []
    answers: list[tuple[str, str]] = []
    if not repo_path:
        return rules, answers
    f = Path(repo_path) / ".prtrail" / "memory.toml"
    if not f.is_file():
        return rules, answers
    try:
        data = toml_loads(f.read_text(encoding="utf-8"))
    except Exception:
        return rules, answers
    for key in ("rules", "rule", "teach", "conventions"):
        v = data.get(key)
        for item in (v if isinstance(v, list) else [v] if v else []):
            if isinstance(item, str):
                rules.append(item)
            elif isinstance(item, dict):
                t = item.get("text") or item.get("rule")
                if t:
                    rules.append(str(t))
    for key in ("answers", "answer"):
        v = data.get(key)
        for item in (v if isinstance(v, list) else []):
            if isinstance(item, dict) and item.get("question") and item.get("answer"):
                answers.append((str(item["question"]), str(item["answer"])))
    return rules, answers


# --------------------------------------------------------------------------
# Mirror emitter: forwards events and keeps a local state for rule checks
# --------------------------------------------------------------------------

class _Mirror:
    def __init__(self, emitter: Any, initial: dict) -> None:
        self.emitter = emitter
        self.state = copy.deepcopy(initial)
        self._lock = threading.RLock()

    def emit(self, op: str, path: str, value: Any, label: str = "") -> None:
        if hasattr(value, "model_dump"):
            value = value.model_dump(mode="json")
        with self._lock:
            self.emitter.emit(op, path, value, label)
            apply_event(self.state, Event(op=op, path=path, value=value, label=label))  # type: ignore[arg-type]


@dataclass
class _StepState:
    plan: PlannedStep
    code_lines: list[str] = field(default_factory=list)
    finished: bool = False
    intent: str = ""
    narration: str = ""
    better_way: str = ""
    finding_ids: list[str] = field(default_factory=list)
    boxes: list[dict] = field(default_factory=list)
    error: str = ""


class _Run:
    def __init__(self, target: ReviewTarget, emitter: Any, *, model: str, effort: str, budget_usd: float,
                 fast: Optional[bool], client: Any, deep_model: Optional[str], memory_rules: Optional[list[str]],
                 run_id: str, sleep: Callable[[float], None], seed: Optional[int], question_cap: int,
                 finding_budget: int, use_fallbacks: bool, resume_state: Optional[dict],
                 backend: str = API, backend_options: Optional[dict] = None,
                 parallel: Optional[int] = None, repo_rules: bool = True,
                 previous_state: Optional[dict] = None) -> None:
        self.target = target
        self.backend = backend or API
        self.backend_options = dict(backend_options or {})
        self.model = resolve_model(model)
        # Opus checks findings only at high effort or when asked; otherwise the walk model does
        self.deep_model = deep_model_for(self.model, deep_model, effort)
        from .scripted import fake_llm_enabled
        self.fake_llm = client is None and fake_llm_enabled()
        # independent calls (disprove) run side by side on a real backend; scripted runs stay in order
        if parallel is None:
            parallel = 1 if (client is not None or self.fake_llm) else 3
        self.parallel = max(1, int(parallel))
        self.effort = effort
        self.budget_usd = budget_usd
        self.fast_opt = fast
        self.question_cap = question_cap
        self.finding_budget = finding_budget
        self.rng = random.Random(seed)
        self.run_id = run_id
        pr = target.pr
        initial = resume_state or initial_state(target, model=model, effort=effort, budget_usd=budget_usd,
                                                backend=self.backend)
        self.out = _Mirror(emitter, initial)
        self.resume = resume_state
        self.source = CodeSource(root=target.worktree_path, repo_path=target.repo_path, sha=target.head_sha)
        self.base_source = CodeSource(repo_path=target.repo_path, sha=target.base_sha)
        self.log = ToolLog()
        self.costs = CostTracker(emit=lambda c: self.out.emit("set", "cost", c.model_dump(mode="json")),
                                 budget_usd=budget_usd)
        if resume_state:
            # a resumed run continues the same budget: what the interrupted part spent counts
            self.costs.seed(resume_state.get("cost"))
        # re-review of the commits pushed since an earlier finished review (engine/rereview.py)
        self.prev = previous_state
        self.incremental = previous_state is not None
        self.old_head = RR.previous_head(previous_state) if previous_state else ""
        self.direct: list = []                      # old head to new head diff
        self.new_lines: dict[str, set[int]] = {}    # new-head lines the new commits changed
        self.pr_tri: Optional[TriageResult] = None  # the whole PR's triage, for scores on a re-review
        self.carried_qids: set[str] = {q.get("id") for q in (previous_state or {}).get("questions") or []}
        self.commits = 0
        self.client = client
        self.use_fallbacks = use_fallbacks
        self.sleep = sleep
        self.rules = load_rule_packs([Path(target.repo_path) / ".prtrail" / "rules"])
        # Teach rules, remembered answers and intended trade-offs (learnings.toml, plus older memory.toml)
        if memory_rules is None:
            self.learned = collect_learnings(target.repo_path, target.pr.repo)
        else:
            self.learned = Learned(rules=list(memory_rules))
        self.conventions, self.memory_answers = list(self.learned.rules), list(self.learned.answers)
        # the repo's own AGENTS.md, CLAUDE.md, CONTRIBUTING.md...: read at the base commit in start()
        self.repo_rules_on = bool(repo_rules)
        self.repo_conv = RepoConventions(enabled=self.repo_rules_on)
        self.narr_seq = len((resume_state or {}).get("narration", []))
        self.finding_seq = 0
        self.question_seq = 0
        self.graph = CodeGraph()
        self.py: Optional[PyIndex] = None
        self.ts_parser = ""             # "tree-sitter" or "regex" once TypeScript files were indexed
        self.findings: dict[str, dict] = {}
        self.steps: dict[str, _StepState] = {}
        self.gap_reasons: dict[str, str] = {}
        self.stopped_reason = ""
        self.llm: Optional[LLM] = None
        self.tri: Optional[TriageResult] = None
        self.plan: Optional[WalkPlan] = None
        self.shared_ctx = ""
        self._word_index: Optional[dict[str, list[tuple[str, int]]]] = None
        self._pending_test_logs: list[tuple[str, int, int]] = []

    # -- emit helpers -------------------------------------------------------
    def emit(self, op: str, path: str, value: Any, label: str = "") -> None:
        self.out.emit(op, path, value, label)

    def narrate(self, text: str, kind: str = "info", phase: Optional[str] = None) -> None:
        with self.out._lock:
            self.narr_seq += 1
            self._narrate(text, kind, phase)

    def _narrate(self, text: str, kind: str, phase: Optional[str]) -> None:
        self.emit("append", "narration", Narration(seq=self.narr_seq, phase=phase or self.out.state.get("run", {}).get("phase", ""),
                                                   text=text, kind=kind).model_dump(), text[:120])  # type: ignore[arg-type]

    def phase(self, name: str, label: str = "") -> None:
        self.emit("merge", "run", {"phase": name}, label or f"Phase: {name}")

    def set_run_message(self, msg: str) -> None:
        self.emit("merge", "run", {"message": msg}, msg or "Resumed")

    def file_update(self, path: str, **kw: Any) -> None:
        # only files of the PR are listed; a promoted step can sit in an unchanged file
        if self.tri is not None and self.tri.get(path) is not None:
            self.emit("upsert", "files", dict(path=path, **kw), "")

    # -- helpers ------------------------------------------------------------
    def _llm(self) -> LLM:
        if self.llm is None:
            self.llm = make_llm(self.backend, client=self.client, model=self.model, effort=self.effort,
                                source=self.source, tool_log=self.log, costs=self.costs, find_symbol=self._find_symbol,
                                set_run_message=self.set_run_message, use_fallbacks=self.use_fallbacks,
                                sleep=self.sleep, options=self.backend_options)
        return self.llm

    def _uses_claude_code(self) -> bool:
        return self.backend == CLAUDE_CODE and self.client is None and not self.fake_llm

    def _uses_cli_backend(self) -> bool:
        """Claude Code or Codex really answers (not a test client or the scripted stand-in)."""
        return self.backend in CLI_BACKENDS and self.client is None and not self.fake_llm

    def _backend_manifest(self) -> dict:
        """Backend, CLI version and flags for ``run.manifest``. No model call, no secrets."""
        if not self._uses_cli_backend():
            return {"backend": self.backend, "backend_options": self.backend_options}
        try:
            m = self._llm().manifest()
        except LLMError as e:
            m = {"backend": self.backend, "error": str(e)}
        m["backend_options"] = self.backend_options
        return m

    def _find_symbol(self, name: str) -> list:
        n = name.replace("()", "").strip()
        out = [u for u in self.graph.units.values()
               if u.name == n or u.qualname == n or u.qualname.endswith("." + n)]
        return out[:20]

    def _words(self) -> dict[str, list[tuple[str, int]]]:
        """word -> [(path, line)] over logic files at head, built once, for config key promotion."""
        if self._word_index is None:
            idx: dict[str, list[tuple[str, int]]] = {}
            from .triage import classify_path
            for f in self.source.files():
                if classify_path(f) not in ("logic", "migration"):
                    continue
                text = self.source.read(f)
                if not text or len(text) > 800_000:
                    continue
                for i, line in enumerate(text.splitlines(), 1):
                    for w in set(re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", line)):
                        lst = idx.setdefault(w, [])
                        if len(lst) < 20:
                            lst.append((f, i))
            self._word_index = idx
        return self._word_index

    def _numbered(self, file: str, a: int, b: int, hl: set[int]) -> tuple[str, list[str]]:
        lines = self.source.lines(file)
        b = min(b, len(lines))
        chunk = lines[a - 1:b]
        out = [f"{'>' if (a + i) in hl else ' '}{a + i:5d} | {t}" for i, t in enumerate(chunk)]
        return "\n".join(out), chunk

    # -- phases -------------------------------------------------------------
    def start(self) -> None:
        pr = self.target.pr
        from ..models import Goal
        kept = None
        if self.resume and (self.resume.get("pr") or {}).get("head_sha") == pr.head_sha:
            kept = (self.resume.get("pr") or {}).get("goals")
        elif self.incremental:
            kept = (self.prev.get("pr") or {}).get("goals")  # type: ignore[union-attr]
        if kept:
            pr.goals = [Goal.model_validate(g) for g in kept]
        self.emit("set", "pr", pr.model_dump(mode="json"), f"Reviewing {pr.repo}" + (f" #{pr.number}" if pr.number else ""))
        prev_run = (self.resume or {}).get("run") or {}
        run = {"id": self.run_id, "model": self.model, "effort": self.effort, "status": "running",
               "backend": self.backend, "phase": "fetch", "budget_usd": self.budget_usd,
               "message": "", "finished_at": None, "stopped": "",
               "started_at": prev_run.get("started_at") or _now() if self.resume else _now(),
               "phases_done": list(prev_run.get("phases_done") or []) if self.resume else []}
        if self.resume:
            # this process runs it now, so `prtrail open` elsewhere does not mark it interrupted
            run["manifest"] = {**(prev_run.get("manifest") or {}), "pid": os.getpid()}
        self.emit("merge", "run", run, "Run resumed" if self.resume else "Run started")
        if self.resume:
            spent = self.costs.usd
            self.narrate(f"Resuming from where it stopped, with the same model ({self.model}), backend and effort. "
                         + (f"${spent:.2f} was already spent and counts toward the ${self.budget_usd:.2f} budget."
                            if spent else ""), phase="fetch")
        if self.incremental:
            self._start_rereview()
        self.emit("set", "finding_budget", self.finding_budget, "")
        self.emit("set", "question_cap", self.question_cap, "")
        if self.fake_llm:
            self.narrate("Developer mode: PRTRAIL_FAKE_LLM=1 is set, so every answer in this review comes from a scripted "
                         "stand-in, not from a model. Use it for tests and demos only.", kind="warning", phase="fetch")
        if self._uses_claude_code():
            bm = self._backend_manifest()
            if bm.get("error"):
                self.narrate(f"Claude Code backend problem: {bm['error']}", kind="warning", phase="fetch")
            else:
                auth = {"subscription": "your signed-in Claude plan", "api-key": "your API key"}.get(
                    str(bm.get("auth")), "Claude Code's own sign-in")
                self.narrate(f"Backend: Claude Code {bm.get('cli_version', '')} using {auth}. It can only Read, Grep "
                             f"and Glob inside the review worktree; repo hooks, MCP servers and settings are not loaded, "
                             f"and Claude Code does not load CLAUDE.md itself (prtrail passes the base commit's copy as "
                             f"plain context). Costs shown are Claude Code's own estimates.", phase="fetch")
                for n in bm.get("env_notes") or []:
                    self.narrate(n, kind="info", phase="fetch")
        elif self._uses_cli_backend() and self.backend == CODEX:
            bm = self._backend_manifest()
            if bm.get("error"):
                self.narrate(f"Codex backend problem: {bm['error']}", kind="warning", phase="fetch")
            else:
                who = "your OpenAI API key" if bm.get("uses_api_key") else "your signed-in Codex login"
                self.narrate(f"Backend: Codex {bm.get('cli_version', '')} using {who}, on {self.model}. It runs in "
                             f"Codex's read-only sandbox inside the review worktree with web search, MCP servers, "
                             f"hooks and your Codex config off, and prtrail asks Codex not to load the repo's "
                             f"AGENTS.md (prtrail passes the base commit's copy as plain context). Codex reads code "
                             f"with shell commands; coverage counts the line ranges those commands printed. Costs "
                             f"shown are its token counts at OpenAI API prices.", phase="fetch")
                for n in bm.get("env_notes") or []:
                    self.narrate(n, kind="info", phase="fetch")
        self.narrate(f"Fetched {pr.repo}" + (f" #{pr.number}" if pr.number else "") +
                     f": base {pr.base_sha[:7]}, head {pr.head_sha[:7]}. Diff comes from local git, so there is no size limit.",
                     phase="fetch")
        self.load_conventions()

    def _start_rereview(self) -> None:
        prev = self.prev or {}
        nums = [int(m.group(1)) for f in prev.get("findings") or [] if (m := re.match(r"f(\d+)$", f.get("id", "")))]
        self.finding_seq = max([self.finding_seq] + nums)
        qnums = [int(m.group(1)) for x in (prev.get("questions") or []) + (prev.get("unknowns") or [])
                 if (m := re.match(r"[qu](\d+)$", x.get("id", "")))]
        self.question_seq = max([self.question_seq] + qnums)
        try:
            self.commits = RR.commits_between(self.target.repo_path, self.old_head, self.target.head_sha)
        except Exception:
            self.commits = 0
        if not self.resume:
            self.emit("set", "previous_session", prev.get("id"), "")
            if prev.get("story"):
                self.emit("set", "story", prev["story"], "")
        self.emit("set", "rereview", {
            "previous_session": prev.get("id") or "", "previous_head_sha": self.old_head,
            "head_sha": self.target.head_sha, "commits": self.commits, "fixed": 0, "still_open": 0, "moved": 0,
            "new": 0, "note": "Goals and the story are kept from the earlier review."}, "Re-review")
        shown = [f for f in prev.get("findings") or [] if f.get("status") in RR.SHOWN]
        n = self.commits
        what = f"the {n} new commit{'s' if n != 1 else ''}" if n else "the new commits"
        self.narrate(f"Re-review of {prev.get('id')}: only {what} since "
                     f"{self.old_head[:7]} {'is' if n == 1 else 'are'} walked, and the {len(shown)} earlier finding"
                     f"{'s are' if len(shown) != 1 else ' is'} re-checked. Unchanged code is not reviewed again.",
                     phase="fetch")
        cov = prev.get("coverage") or {}
        tot, done = int(cov.get("logic_lines_total") or 0), int(cov.get("logic_lines_done") or 0)
        if tot and done / tot < float(cov.get("threshold") or 0.9):
            self.narrate(f"The earlier review covered only {done} of {tot} changed logic lines; this re-review does "
                         f"not fill those gaps. Run `prtrail review --full` for a complete review.", kind="warning",
                         phase="fetch")

    def _phase_done(self, name: str) -> None:
        done = list(self.out.state.get("run", {}).get("phases_done") or [])
        if name not in done:
            self.emit("merge", "run", {"phases_done": done + [name]}, "")

    def _already_done(self, name: str) -> bool:
        """A model phase the interrupted run finished; a resumed run keeps its result and skips it."""
        return bool(self.resume) and name in ((self.resume.get("run") or {}).get("phases_done") or [])

    def load_conventions(self) -> None:
        """Read the repo's guidance files from the base commit and say what was used."""
        try:
            self.repo_conv = load_repo_conventions(self.base_source, enabled=self.repo_rules_on)
        except Exception as e:  # a broken git call must not stop the review
            self.repo_conv = RepoConventions(enabled=self.repo_rules_on, sha=self.target.base_sha)
            self.narrate(f"Could not read the repo's convention files ({e}); reviewing without them.",
                         kind="warning", phase="fetch")
        line = self.repo_conv.narration()
        if line:
            self.narrate(line, phase="fetch")
        lr = self.learned
        if lr.rules or lr.answers or lr.tradeoffs:
            parts = [f"{len(lr.rules)} rule{'s' if len(lr.rules) != 1 else ''}" if lr.rules else "",
                     f"{len(lr.answers)} remembered answer{'s' if len(lr.answers) != 1 else ''}" if lr.answers else "",
                     f"{len(lr.tradeoffs)} intended trade-off{'s' if len(lr.tradeoffs) != 1 else ''}" if lr.tradeoffs else ""]
            self.narrate("Using what you taught prtrail: " + ", ".join(p for p in parts if p) + ".", phase="fetch")

    def do_triage(self) -> None:
        self.phase("triage", "Sorting files by kind")
        diffs = load_diff(self.target.repo_path, self.target.base_sha, self.target.head_sha)
        read_base = self.base_source.read
        if self.incremental:
            pr_diffs = diffs
            self.direct = RR.load_direct_diff(self.target.repo_path, self.old_head, self.target.head_sha)
            self.new_lines = RR.changed_lines(self.direct)
            diffs = RR.restrict_to_new(pr_diffs, self.direct)
            # config keys and dependencies are compared with the earlier head, so only new changes show
            read_base = CodeSource(repo_path=self.target.repo_path, sha=self.old_head).read
            self.pr_tri = triage(pr_diffs, read_head=self.source.read, read_base=self.base_source.read,
                                 grep_code=None, fast=False)
        words = None

        def grep_code(word: str) -> list[tuple[str, int]]:
            nonlocal words
            if words is None:
                words = self._words()
            return words.get(word, [])
        self.tri = triage(diffs, read_head=self.source.read, read_base=read_base, grep_code=grep_code,
                          fast=self.fast_opt)
        for cf in self.tri.changed_files():
            self.emit("upsert", "files", cf.model_dump(mode="json"), f"{cf.path}: {cf.kind}")
        counts: dict[str, int] = {}
        for f in self.tri.files:
            counts[f.kind] = counts.get(f.kind, 0) + 1
        desc = ", ".join(f"{v} {k}" for k, v in sorted(counts.items(), key=lambda x: -x[1]))
        if self.incremental:
            self.narrate(f"Triage of the new commits: {len(self.tri.files)} files of the PR changed since "
                         f"{self.old_head[:7]}" + (f" ({desc})" if desc else "") + f". {self.tri.fast_reason}.",
                         phase="triage")
        else:
            self.narrate(f"Triage: {len(self.tri.files)} files ({desc}). {self.tri.fast_reason}.", phase="triage")
        for p in self.tri.promoted[:5]:
            self.narrate(f"Config change joins the walk: {p.text()}.", phase="triage")
        majors = [d for d in self.tri.dep_changes if d.major_bump]
        if majors:
            self.narrate("Major dependency bumps: " + ", ".join(d.text() for d in majors[:5]) + ".", phase="triage")
        self.emit("merge", "run", {"mode": "fast" if self.tri.fast else "full"}, "")

    def do_graph(self) -> None:
        assert self.tri is not None
        self.phase("entrypoints", "Finding entrypoints")
        tri = self.tri
        ip = index_and_plan(self.source, tri, self.rules, self.graph)
        if ip.py is not None:
            self.py = ip.py
        if ip.ts_parser:
            self.ts_parser = ip.ts_parser
        if ip.ts_fallback:
            self.narrate("The TypeScript parser (tree-sitter) did not load, so TypeScript entrypoints and calls "
                         f"come from simpler pattern rules that miss more ({ip.ts_fallback}). "
                         "Reinstalling prtrail usually fixes this.", kind="warning", phase="entrypoints")
        changed = ip.changed
        self.plan = ip.plan
        plan = self.plan
        if tri.fast:
            # fast path: no entrypoint lanes, steps in file order
            plan.entrypoints = plan.entrypoints[:3]
        for ep in plan.entrypoints:
            self.emit("upsert", "entrypoints", ep.model_dump(mode="json"), f"Entrypoint: {ep.label}")
            shape = f", request shape from {ep.shape_source}" if ep.input_shape else ""
            self.narrate(f"Found the entrypoint: {ep.label} ({ep.framework or ep.kind}){shape}.", phase="entrypoints")
        if not plan.entrypoints and changed:
            self.narrate("No route, CLI, job or consumer reaches the changed code; it is reviewed in the leftover pass.",
                         phase="entrypoints")
        for n in plan.nodes:
            self.emit("upsert", "flow.nodes", n.model_dump(mode="json"), "")
        for e in plan.edges:
            self.emit("append", "flow.edges", e.model_dump(mode="json"), "")
        self.emit("merge", "run", {"manifest": self._manifest()}, "")
        notice = notice_for_plan(plan, tri.logic_lines, len(tri.logic_files))
        if notice is not None:
            self.emit("set", "size", notice.model_dump(mode="json"), f"Large PR: {notice.headline}")
        files = list(tri.changed_files())
        self.shared_ctx = P.build_pr_context(
            pr=self.target.pr, files=files, entrypoints=plan.entrypoints, promoted=tri.promoted,
            dep_changes=tri.dep_changes,
            config_summaries=[(f.path, f.config_diff.summary()) for f in tri.of_kind("config") if f.config_diff],
            conventions=self.conventions, answers=self.memory_answers + self._answered_questions(),
            flow_outline=self._outline(), repo_conventions=self.repo_conv.text, tradeoffs=self.learned.tradeoffs)
        if self.incremental:
            prev_shown = [f for f in (self.prev or {}).get("findings") or [] if f.get("status") in RR.SHOWN]
            self.shared_ctx += "\n\n" + P.rereview_context(old_head=self.old_head, commits=self.commits,
                                                            still_open=prev_shown)
        for st in plan.steps:
            self.steps[st.id] = _StepState(plan=st)

    def _outline(self) -> str:
        assert self.plan is not None
        lines = []
        for st in self.plan.steps[:60]:
            lane = st.entrypoint_id or "leftover"
            lines.append(f"{st.index}. {st.title} ({st.file}:{st.start}-{st.end}) [{lane}]")
        if len(self.plan.steps) > 60:
            lines.append(f"... {len(self.plan.steps) - 60} more steps")
        return "\n".join(lines)

    def _answered_questions(self) -> list[tuple[str, str]]:
        out = []
        for q in (self.resume or {}).get("questions", []) + (self.prev or {}).get("questions", []):
            if q.get("status") == "answered" and q.get("answer"):
                out.append((q["text"], q["answer"]))
        return out

    def _manifest(self) -> dict:
        assert self.plan is not None and self.tri is not None
        return {"tool": TOOL_VERSION, "rubric": RUBRIC_VERSION, "rule_packs": self.rules.manifest(),
                "prompts": P.prompt_hashes(), "models": {"walk": self.model, "deep": self.deep_model},
                "effort": self.effort, "base_sha": self.target.base_sha, "head_sha": self.target.head_sha,
                "budget_usd": self.budget_usd, "repo_path": self.target.repo_path, "repo_dir": self.target.repo_path,
                "worktree_path": self.target.worktree_path, "mode": "fast" if self.tri.fast else "full",
                "steps_planned": len(self.plan.steps), "conventions": len(self.conventions),
                "repo_rules": self.repo_conv.manifest(), "learnings": self.learned.manifest(),
                "fake_llm": self.fake_llm, "pid": os.getpid(),
                **({"ts_parser": self.ts_parser} if self.ts_parser else {}), **self._backend_manifest()}

    # -- step rendering -------------------------------------------------------
    def _context_blocks(self, st: PlannedStep) -> list[str]:
        blocks: list[str] = []
        used = 0
        for uid in st.context_unit_ids:
            u = self.graph.units.get(uid)
            if not u:
                continue
            lines = self.source.lines(u.file)
            a, b = u.start, min(u.end, len(lines))
            if b - a + 1 > 40:
                b = a + 14
                more = f"\n      ... {u.end - b} more lines (read_file {u.file} {b + 1}-{u.end})"
            else:
                more = ""
            body = "\n".join(f" {a + i:5d} | {t}" for i, t in enumerate(lines[a - 1:b]))
            text = f"{u.label} in {u.file}:\n```\n{body}{more}\n```"
            if used + len(text) > CONTEXT_CHARS_PER_STEP:
                break
            used += len(text)
            blocks.append(text)
            self.log.add(phase="context", step_id=st.id, tool="prompt", path=u.file, start=a, end=b)
        return blocks

    def _related_tests(self, st: PlannedStep) -> list[str]:
        assert self.tri is not None
        name = (self.graph.units[st.unit_id].name if st.unit_id and st.unit_id in self.graph.units else "")
        out = []
        for tf in self.tri.of_kind("test"):
            text = self.source.read(tf.path) or ""
            if name and re.search(rf"\b{re.escape(name)}\b", text):
                out.append(tf.path)
        return out

    def _emit_step(self, s: _StepState, status: str = "draft") -> None:
        st = s.plan
        self.emit("upsert", "steps", {
            "id": st.id, "index": st.index, "title": st.title, "entrypoint_id": st.entrypoint_id,
            "node_id": st.node_id, "file": st.file, "start_line": st.start, "end_line": st.end,
            "code": "\n".join(s.code_lines), "highlight_lines": st.highlight_lines, "status": status,
            "narration": s.narration, "boxes": s.boxes, "error": s.error,
        }, f"Step {st.index}: {st.title}")

    def _node(self, nid: Optional[str], **kw: Any) -> None:
        if nid:
            self.emit("upsert", "flow.nodes", dict(id=nid, **kw), "")

    # -- findings -------------------------------------------------------------
    def _new_finding(self, raw: dict, st: PlannedStep, origin: str = "walk") -> Optional[dict]:
        self.finding_seq += 1
        fid = f"f{self.finding_seq}"
        file = raw.get("file") if isinstance(raw.get("file"), str) and raw.get("file") else st.file
        try:
            file = self.source.safe_rel(file)
        except ValueError:
            file = st.file
        sev = raw.get("severity") if raw.get("severity") in P.SEVERITIES else "medium"
        area = raw.get("area") if raw.get("area") in P.AREAS + ["goal"] else "correctness"
        f = {"id": fid, "n": 0, "title": clean_text(raw.get("title") or "Untitled finding")[:120], "severity": sev,
             "status": "draft", "area": area, "confidence": 0.0, "band": "low", "file": file, "line": None,
             "end_line": None, "anchored": False, "quote": str(raw.get("quote", "")), "chain": clean_text(raw.get("chain")),
             "disprove_by": clean_text(raw.get("disprove_by")), "better_way": clean_text(raw.get("better_way")),
             "evidence": [], "checks_passed": [], "step_id": st.id, "demoted_reason": "", "disputed_reason": "",
             "model": self.model, "assumption": clean_text(raw.get("assumption"))}
        hint = (st.start, st.end) if file == st.file else None
        a = anchor_quote(self.source.read(file), f["quote"], hint)
        if a.anchored:
            f["line"], f["end_line"], f["anchored"] = a.line, a.end_line, True
            f["_hint_line"] = a.line
        missing = [k for k in ("quote", "chain", "disprove_by") if not f[k].strip()]
        if missing:
            f["status"] = "demoted"
            f["demoted_reason"] = "Missing evidence (" + ", ".join(missing) + "), so it is not shown."
        elif self.incremental and f["anchored"] and not RR.touches_change(f, self.new_lines):
            # a re-review never raises new findings on code that already passed review
            f["status"] = "demoted"
            f["demoted_reason"] = ("On lines the new commits did not change, which the earlier review already "
                                   "covered, so it is not shown.")
        elif self.learned.tradeoffs:
            t = match_tradeoff(f, self.learned.tradeoffs)
            if t is not None:
                f["status"] = "demoted"
                why = clean_text(t.get("reason"))
                f["demoted_reason"] = tradeoff_reason(t) + (f": {why}" if why else ".")
                self.narrate(f"Not shown: \"{f['title']}\" matches a trade-off you marked as intended.", kind="info")
        self.findings[fid] = f
        self.emit("upsert", "findings", self._public(f), f"Finding (draft): {f['title']}")
        return f

    @staticmethod
    def _public(f: dict) -> dict:
        return Finding.model_validate({k: v for k, v in f.items() if not k.startswith("_")}).model_dump(mode="json")

    def _finding_boxes(self, s: _StepState) -> list[dict]:
        boxes: list[dict] = []
        if s.intent:
            boxes.append(Box(kind="intent", title="Intent", body=s.intent).model_dump())
        better = []
        for fid in s.finding_ids:
            f = self.findings[fid]
            if f["status"] == "demoted":
                continue
            label = {"confirmed": "Finding", "potential": "Potential finding", "disputed": "Finding, disputed by you",
                     "draft": "Finding, still being checked"}.get(f["status"], "Finding")
            if f.get("carried") in ("open", "moved"):
                label = "Still open from the earlier review"
            loc = f"`{f['file']}:{f['line']}`" if f.get("line") else f"`{f['file']}` (not pinned to a line)"
            body = f"**{f['title']}.** {f['chain']}\n{loc}"
            if f.get("assumption"):
                body += f"\nAssumed: {f['assumption']}"
            boxes.append(Box(kind="finding", title=f"{label} · {f['severity']}", body=body, finding_id=fid,
                             severity=f["severity"]).model_dump())
            if f.get("better_way"):
                better.append(f["better_way"])
        if not better and s.better_way:
            better.append(s.better_way)
        if better:
            boxes.append(Box(kind="better_way", title="Better way", body="\n\n".join(better)).model_dump())
        for q in self.out.state.get("questions", []):
            if set(q.get("affects") or []) & set(s.finding_ids):
                status = {"open": "Unknown, open", "answered": "Unknown, answered", "skipped": "Unknown, skipped"}[q["status"]]
                body = f"\"{q['text']}\""
                body += f" You said: {q['answer']}." if q["status"] == "answered" else f" If unanswered: {q.get('assumption', '')}"
                boxes.append(Box(kind="unknown", title=status, body=body).model_dump())
        ev = []
        for fid in s.finding_ids:
            f = self.findings[fid]
            if f["status"] != "demoted" and (f["checks_passed"] or f["anchored"]):
                bits = list(f["checks_passed"])
                if f["anchored"] and not any("nchored" in b for b in bits):
                    bits.append(f"Anchored to line {f['line']}")
                ev.append(" · ".join(bits))
        if ev:
            boxes.append(Box(kind="evidence", title="Evidence", body="\n".join(ev)).model_dump())
        return boxes

    def _handle_question(self, raw: Any, s: _StepState, new_ids: list[str]) -> None:
        if not isinstance(raw, dict) or not raw.get("text"):
            return
        affects = []
        for i in raw.get("affects") or []:
            if isinstance(i, int) and 0 <= i < len(new_ids):
                affects.append(new_ids[i])
        asked = [q for q in self.out.state.get("questions", []) if q.get("id") not in self.carried_qids]
        self.question_seq += 1
        qid = f"q{self.question_seq}"
        assumption = clean_text(raw.get("assumption"))
        if len(asked) < self.question_cap:
            options = [clean_text(o) for o in (raw.get("options") or [])][:4]
            q = Question(id=qid, text=clean_text(raw["text"]), why=clean_text(raw.get("why")), affects=affects,
                         options=options, assumption=assumption,
                         effects=effects_from_raw(raw.get("effects"), new_ids, options, affects))
            self.emit("upsert", "questions", q.model_dump(mode="json"), f"Question: {q.text}")
            self.emit("upsert", "unknowns", Unknown(
                id=f"u{self.question_seq}", question=q.text, status="open", why_unknown=q.why, assumed=assumption,
                impact=("Affects " + ", ".join(affects) if affects else "Affects the step's assessment"),
                sources=SOURCES_SEARCHED).model_dump(mode="json"), "")
            self.narrate(f"Parked a question for you: {q.text} The walk carries on.", kind="info")
        else:
            self.emit("upsert", "unknowns", Unknown(
                id=f"u{self.question_seq}", question=str(raw["text"]), status="not_asked",
                why_unknown=str(raw.get("why", "")) + " Question cap reached.", assumed=assumption,
                impact=("Affects " + ", ".join(affects) if affects else ""), sources=SOURCES_SEARCHED).model_dump(mode="json"), "")
            for fid in affects:
                f = self.findings[fid]
                if assumption and not f["assumption"]:
                    f["assumption"] = assumption
                    self.emit("upsert", "findings", self._public(f), "")

    def _apply_step_result(self, s: _StepState, data: dict, thinking: list[str]) -> None:
        st = s.plan
        s.intent = clean_text(data.get("intent", ""))
        s.narration = clean_text(data.get("narration", ""))
        s.better_way = clean_text(data.get("better_way", ""))
        new_ids = []
        for raw in data.get("findings") or []:
            if not isinstance(raw, dict):
                continue
            f = self._new_finding(raw, st)
            if f:
                new_ids.append(f["id"])
                s.finding_ids.append(f["id"])
        self._handle_question(data.get("question"), s, new_ids)
        s.finished = True
        if thinking:
            self.narrate(clean_text(_short(thinking[-1], 280)), kind="thinking", phase="walk")
        if s.narration:
            self.narrate(s.narration, kind="finding" if new_ids else "info")
        live = [fid for fid in new_ids if self.findings[fid]["status"] != "demoted"]
        s.boxes = self._finding_boxes(s)
        self._emit_step(s, status="draft" if live else "checked")
        self._node(st.node_id, status="done", finding_ids=live)

    # -- walk -----------------------------------------------------------------
    def do_walk(self) -> None:
        assert self.plan is not None and self.tri is not None
        plan = self.plan
        ordered = [self.steps[st.id] for st in plan.steps]
        for s in ordered:
            hl = set(s.plan.highlight_lines)
            _, s.code_lines = self._numbered(s.plan.file, s.plan.start, s.plan.end, hl)
        resumed = self._resume_steps(ordered)
        if self.tri.fast:
            self.phase("walk", "Fast path: one pass")
            self.narrate(f"Small PR: reviewing {len(ordered)} changed units in one pass instead of building lanes.", phase="walk")
            self._fast_pass([s for s in ordered if s.plan.id not in resumed])
        lanes_done = set()
        for s in ordered:
            if s.finished or s.plan.id in resumed:
                continue
            if self.stopped_reason:
                self.gap_reasons[s.plan.file] = self.gap_reasons.get(s.plan.file) or self.stopped_reason
                continue
            leftover = s.plan.entrypoint_id is None
            if leftover and "leftover" not in lanes_done:
                lanes_done.add("leftover")
                self.phase("leftover", "Leftover pass")
                n = sum(1 for x in ordered if x.plan.entrypoint_id is None and not x.finished)
                self.narrate(f"Leftover pass: {n} changed parts no entrypoint walk reached. Unreached code can mean dead "
                             f"code or missing wiring.", phase="leftover")
            elif not leftover and s.plan.entrypoint_id not in lanes_done:
                lanes_done.add(s.plan.entrypoint_id)
                self.phase("walk", "Walking")
                ep = next((e for e in plan.entrypoints if e.id == s.plan.entrypoint_id), None)
                if ep:
                    self.narrate(f"Walking {ep.label} in call order.", phase="walk")
            self._walk_step(s, ordered)

    def _resume_steps(self, ordered: list[_StepState]) -> set[str]:
        done: set[str] = set()
        if not self.resume:
            return done
        prev = {st["id"]: st for st in self.resume.get("steps", [])}
        prev_f = self.resume.get("findings", [])
        for f in prev_f:
            m = re.match(r"f(\d+)$", f.get("id", ""))
            if m:
                self.finding_seq = max(self.finding_seq, int(m.group(1)))
        # unknowns past the question cap use the same counter, so count them too, or a new id overwrites one
        qnums = [int(m.group(1)) for x in self.resume.get("questions", []) + self.resume.get("unknowns", [])
                 if (m := re.match(r"[qu](\d+)$", x.get("id", "")))]
        self.question_seq = max([self.question_seq, len(self.resume.get("questions", []))] + qnums)
        plan_ids = {s.plan.id for s in ordered}
        for f in prev_f:
            # whole-picture findings and findings carried from an earlier review belong to no walked step
            if f.get("carried") or not f.get("step_id") or f.get("step_id") not in plan_ids:
                if f.get("status") == "draft":
                    continue
                d = dict(f)
                d["_hint_line"] = d.get("line")
                d["_resumed"] = True
                d["_carried"] = bool(f.get("carried"))
                self.findings[d["id"]] = d
        for s in ordered:
            p = prev.get(s.plan.id)
            if not p or p.get("title") != s.plan.title or not _step_finished(p):
                continue
            s.finished = True
            s.narration = p.get("narration", "")
            s.boxes = p.get("boxes", [])
            for b in s.boxes:
                if b.get("kind") == "intent":
                    s.intent = b.get("body", "")
            for f in prev_f:
                if f.get("step_id") == s.plan.id:
                    if f["id"] not in self.findings:
                        d = dict(f)
                        d["_hint_line"] = d.get("line")
                        d["_resumed"] = d.get("status") != "draft"
                        self.findings[d["id"]] = d
                    s.finding_ids.append(f["id"])
            self.log.add(phase="walk", step_id=s.plan.id, tool="prompt", path=s.plan.file, start=s.plan.start,
                         end=s.plan.end, detail="resumed")
            done.add(s.plan.id)
        if done:
            self.narrate(f"Resumed: {len(done)} steps were already reviewed and are kept.", phase="walk")
        return done

    def _walk_step(self, s: _StepState, ordered: list[_StepState]) -> None:
        st = s.plan
        total = len(ordered)
        self.file_update(st.file, review_status="analysing")
        self._node(st.node_id, status="visiting")
        self._emit_step(s, "draft")
        hl = set(st.highlight_lines)
        code_numbered, _ = self._numbered(st.file, st.start, st.end, hl)
        self.log.add(phase="walk", step_id=st.id, tool="prompt", path=st.file, start=st.start,
                     end=min(st.end, max(st.start, len(self.source.lines(st.file)))))
        carried = []
        for o in ordered:
            if o is s:
                break
            if o.finished and o.plan.entrypoint_id == st.entrypoint_id and (o.intent or o.narration):
                carried.append(f"{o.plan.title}: {o.intent or o.narration}")
        lane = next((e.label for e in (self.plan.entrypoints if self.plan else []) if e.id == st.entrypoint_id),
                    "not reached from any entrypoint (leftover pass)")
        promoted_here = [p.text() for p in (self.tri.promoted if self.tri else [])
                         if any(path == st.file and st.start <= line <= st.end for path, line in p.readers)]
        note = st.note
        tf = self.tri.get(st.file) if self.tri else None
        if tf is not None and tf.kind == "migration":
            note = (note + " " if note else "") + ("This is a database migration: also check for data loss, long "
                                                   "locks on large tables, and whether it can be rolled back.")
        user = P.step_prompt(index=st.index, total=total, title=st.title, lane=lane, reason=st.reason, note=note,
                             carried=carried, file=st.file, start=st.start, end=st.end, code_numbered=code_numbered,
                             context_blocks=self._context_blocks(st), promoted_here=promoted_here,
                             related_tests=self._related_tests(st),
                             questions_left=self._questions_left(),
                             marked="changed since the earlier review" if self.incremental else "changed in this PR")
        try:
            res = self._llm().call(phase="walk", system=P.SYSTEM_REVIEW, user=user, output_tool=P.REPORT_STEP,
                                   shared_context=self.shared_ctx, step_id=st.id)
        except BudgetExceeded as e:
            self._stop(str(e))
            self.gap_reasons[st.file] = self.stopped_reason
            return
        except LLMError as e:
            s.error = str(e) or "step failed"
            self.gap_reasons[f"{st.file}:{st.start}"] = f"Step failed: {e}"
            s.narration = f"Could not review this step: {e}"
            self.narrate(s.narration, kind="warning")
            self._emit_step(s, "draft")
            self._node(st.node_id, status="done")
            return
        if res.data is None:
            s.error = res.error or "no report"
            self.gap_reasons[f"{st.file}:{st.start}"] = f"Step not reviewed: {res.error}"
            s.narration = f"Could not review this step: {res.error}."
            self.narrate(s.narration, kind="warning")
            self._emit_step(s, "draft")
            self._node(st.node_id, status="done")
            return
        self._apply_step_result(s, res.data, res.thinking)
        self._file_progress(st.file)

    def _questions_left(self) -> int:
        asked = [q for q in self.out.state.get("questions", []) if q.get("id") not in self.carried_qids]
        return self.question_cap - len(asked)

    def _fast_pass(self, todo: list[_StepState]) -> None:
        if not todo:
            return
        items = []
        for s in todo:
            st = s.plan
            code_numbered, _ = self._numbered(st.file, st.start, st.end, set(st.highlight_lines))
            items.append({"id": st.id, "title": st.title, "file": st.file, "start": st.start, "end": st.end,
                          "code": code_numbered, "context": self._context_blocks(st)[:3]})
            self._emit_step(s, "draft")
            self.file_update(st.file, review_status="analysing")
        user = P.fast_prompt(steps=items, questions_left=self._questions_left())
        try:
            res = self._llm().call(phase="walk", system=P.SYSTEM_REVIEW, user=user, output_tool=P.REPORT_FAST,
                                   shared_context=self.shared_ctx, step_id=None)
        except BudgetExceeded as e:
            self._stop(str(e))
            return
        except LLMError as e:
            self.narrate(f"Fast pass failed ({e}); walking step by step instead.", kind="warning")
            return
        if not res.data:
            self.narrate(f"Fast pass returned no report ({res.error}); walking step by step instead.", kind="warning")
            return
        by_id = {str(x.get("step_id")): x for x in res.data.get("steps") or [] if isinstance(x, dict)}
        q = res.data.get("question")
        first = True
        for s in todo:
            d = by_id.get(s.plan.id)
            if not d:
                continue
            # the fast call loaded every listed step's code
            self.log.add(phase="walk", step_id=s.plan.id, tool="prompt", path=s.plan.file, start=s.plan.start,
                         end=s.plan.end, detail="fast pass")
            self._apply_step_result(s, {**d, "question": q if first else None}, res.thinking if first else [])
            first = False
            self._file_progress(s.plan.file)

    def _file_progress(self, path: str) -> None:
        mine = [x for x in self.steps.values() if x.plan.file == path]
        if mine and all(x.finished or x.error for x in mine):
            self.file_update(path, review_status="done")

    def _stop(self, reason: str) -> None:
        if not self.stopped_reason:
            self.stopped_reason = reason
            self.set_run_message(f"{reason} Remaining work is listed as not reviewed.")
            self.narrate(f"{reason} Model calls stop here; what was not reviewed is listed in coverage.", kind="warning")

    # -- re-review: earlier findings against the new head ----------------------------
    def do_recheck(self) -> None:
        """Re-check each earlier shown finding: still open, moved, or fixed. Only changed code costs a call."""
        if not self.incremental:
            return
        if self._already_done("recheck"):
            self._attach_carried()
            self._drop_repeats()
            return
        prev = self.prev or {}
        earlier = [f for f in prev.get("findings") or [] if f.get("status") in RR.SHOWN]
        if not earlier:
            self._phase_done("recheck")
            return
        self.phase("disprove", "Re-checking earlier findings")
        old_lines = CodeSource(repo_path=self.target.repo_path, sha=self.old_head).lines

        def unit_range(path: str, line: int) -> Optional[tuple[int, int]]:
            u = self.graph.unit_at(path, line, ("function", "method"))
            return (u.start, u.end) if u is not None else None

        todo: list[tuple[dict, RR.Placement]] = []
        quiet = 0
        for old in earlier:
            f = {k: v for k, v in old.items()}
            f["previous_line"] = old.get("line")
            f["_carried"] = f["_resumed"] = True
            pl = RR.place_finding(old, self.direct, unit_range)
            if pl.kind == "fixed":
                self._mark_fixed(f, pl.reason)
            elif pl.kind == "check":
                todo.append((f, pl))
            else:
                self._keep_open(f, pl.file, pl.line, quote=f.get("quote", ""), unchanged=True)
                quiet += 1
        if quiet:
            self.narrate(f"{quiet} earlier finding{'s sit' if quiet != 1 else ' sits'} in code the new commits did not "
                         f"touch, so {'they stay' if quiet != 1 else 'it stays'} open without a model call.",
                         phase="disprove")
        if todo:
            self.narrate(f"Re-checking {len(todo)} earlier finding{'s' if len(todo) != 1 else ''} whose code changed, "
                         f"each with a fresh pass that compares the code before and after.", phase="disprove")

        def check(item: tuple[dict, RR.Placement]) -> tuple[dict, RR.Placement, Optional[dict], str]:
            f, pl = item
            if self.stopped_reason:
                return f, pl, None, self.stopped_reason
            old_code = cited_code(old_lines, f)
            probe = dict(f, file=pl.file, line=pl.line, end_line=None)
            new_code = cited_code(self.source.lines, probe) if pl.line else "\n".join(
                f"{i + 1:5d} | {t}" for i, t in enumerate(self.source.lines(pl.file)[:80]))
            moved_away = bool(f.get("quote")) and not anchor_quote(self.source.read(pl.file), f["quote"],
                                                                     (pl.line, pl.line) if pl.line else None).anchored
            user = P.fix_check_prompt(finding=f, old_code=old_code, new_code=new_code, old_file=f.get("file", ""),
                                      new_file=pl.file, removed=moved_away)
            try:
                res = self._llm().call(phase="fix_check", system=P.SYSTEM_FIX_CHECK, user=user,
                                       output_tool=P.REPORT_FIX_CHECK, model=self.deep_model, step_id=None,
                                       max_turns=8, max_tokens=16000)
            except BudgetExceeded as e:
                self._stop(str(e))
                return f, pl, None, str(e)
            except LLMError as e:
                return f, pl, None, str(e)
            return f, pl, res.data, res.error or ""

        self._llm()
        if self.parallel > 1 and len(todo) > 1:
            with ThreadPoolExecutor(max_workers=min(self.parallel, len(todo)), thread_name_prefix="prtrail-fix") as ex:
                results = list(ex.map(check, todo))
        else:
            results = [check(t) for t in todo]
        for f, pl, data, err in results:
            if data and data.get("status") == "fixed":
                why = clean_text(data.get("reason")) or "the new code prevents it"
                ev = "; ".join(str(e) for e in (data.get("evidence") or [])[:2])
                self._mark_fixed(f, why + (f" ({ev})" if ev else ""))
                self.narrate(f"Fixed: \"{f['title']}\". {why}", kind="info", phase="disprove")
            elif data:
                why = clean_text(data.get("reason"))
                self._keep_open(f, pl.file, pl.line, quote=str(data.get("quote") or "") or f.get("quote", ""),
                                note=f"Still open after the new commits: {why}" if why else "")
                self.narrate(f"Still open: \"{f['title']}\". {why}", kind="finding", phase="disprove")
            else:
                self._keep_open(f, pl.file, pl.line, quote=f.get("quote", ""),
                                note=f"Not re-checked against the new commits ({err or 'no report'}); kept open.")
        self._attach_carried()
        self._drop_repeats()
        self._phase_done("recheck")

    def _drop_repeats(self) -> None:
        """A new candidate that repeats an earlier finding still open is shown once, as the earlier one."""
        from .learnings import titles_similar
        still = [f for f in self.findings.values() if f.get("carried") in ("open", "moved")]
        for f in list(self.findings.values()):
            if f.get("carried") or f["status"] != "draft":
                continue
            same = next((c for c in still if c.get("file") == f.get("file")
                         and titles_similar(c.get("title", ""), f.get("title", ""))), None)
            if same is not None:
                f["status"] = "demoted"
                f["demoted_reason"] = (f"Same problem as the earlier finding \"{same.get('title', '')}\", which is "
                                       f"still open, so it is shown once.")
                self.emit("upsert", "findings", self._public(f), f"Repeat of an earlier finding: {f['title']}")

    def _carried_step(self, file: str, line: Optional[int]) -> Optional[str]:
        if not line:
            return None
        for sid, st in self.steps.items():
            if st.plan.file == file and st.plan.start <= line <= st.plan.end:
                return sid
        return None

    def _mark_fixed(self, f: dict, reason: str) -> None:
        f.update(status="demoted", carried="fixed", n=0, step_id=None,
                 demoted_reason=f"Fixed in the new commits: {reason}")
        self.findings[f["id"]] = f
        self.emit("upsert", "findings", self._public(f), f"Fixed: {f['title']}")

    def _keep_open(self, f: dict, file: str, line: Optional[int], *, quote: str, note: str = "",
                   unchanged: bool = False) -> None:
        old_file, old_line = f.get("file"), f.get("line")
        span = max(0, int(f.get("end_line") or old_line or 0) - int(old_line or 0))
        a = anchor_quote(self.source.read(file), quote, (line, line + span) if line else None) if quote else None
        if a is not None and a.anchored:
            f.update(file=file, line=a.line, end_line=a.end_line, anchored=True, quote=quote)
        elif unchanged and line and old_line:
            # the code did not change, so the earlier anchor holds at the mapped line
            f.update(file=file, line=line, end_line=line + span, anchored=True)
        else:
            f.update(file=file, line=None, end_line=None, anchored=False)
        f["carried"] = "moved" if (f.get("file") != old_file or f.get("line") != old_line) else "open"
        if note and note not in (f.get("evidence") or []):
            f["evidence"] = list(f.get("evidence") or []) + [note]
        f["step_id"] = self._carried_step(f["file"], f.get("line"))
        self.findings[f["id"]] = f
        self.emit("upsert", "findings", self._public(f), f"Still open: {f['title']}")

    def _attach_carried(self) -> None:
        """Show carried open findings in the walk step that holds their line, and carry their questions."""
        touched = []
        for f in self.findings.values():
            if f.get("carried") in ("open", "moved") and f.get("step_id") in self.steps:
                s = self.steps[f["step_id"]]
                if f["id"] not in s.finding_ids:
                    s.finding_ids.append(f["id"])
                    touched.append(s)
        open_ids = {f["id"] for f in self.findings.values() if f.get("carried") in ("open", "moved")}
        have = {q.get("id") for q in self.out.state.get("questions", [])}
        prev = self.prev or {}
        for q in prev.get("questions") or []:
            if q.get("id") in have or not set(q.get("affects") or []) & open_ids:
                continue
            self.emit("upsert", "questions", q, "")
            u = next((x for x in prev.get("unknowns") or [] if x.get("question") == q.get("text")), None)
            if u is not None:
                self.emit("upsert", "unknowns", u, "")
        for s in touched:
            s.boxes = self._finding_boxes(s)
            self._emit_step(s, "checked" if s.finished else "draft")

    # -- verification -----------------------------------------------------------
    def do_disprove(self) -> None:
        cands = [f for f in self.findings.values() if f["status"] == "draft"]
        if not cands:
            return
        cands = self._merge_duplicates(cands)
        self.phase("disprove", "Trying to disprove findings")
        self.narrate(f"Disprove step: {len(cands)} candidate findings, each checked by a fresh pass that sees only the "
                     f"claim and the cited code.", phase="disprove")
        high_risk = {f["id"] for f in cands if f["severity"] in ("critical", "high")
                     and self.steps.get(f["step_id"]) and self.steps[f["step_id"]].plan.risk == "high"}
        order = list(cands)
        self.rng.shuffle(order)

        def check(f: dict) -> tuple[dict, Optional[DisproveResult], Optional[str]]:
            if self.stopped_reason:
                return f, None, self.stopped_reason
            try:
                return f, disprove_one(self._llm(), f, self.source.lines, model=self.deep_model,
                                       passes=3 if f["id"] in high_risk else 1, step_id=f.get("step_id")), None
            except BudgetExceeded as e:
                self._stop(str(e))
                return f, None, str(e)
            except LLMError as e:
                return f, DisproveResult(f["id"], survived=True, verdict="unchecked", reason=str(e), error=str(e)), None

        self._llm()  # build the backend once, before any worker thread needs it
        if self.parallel > 1 and len(order) > 1:
            with ThreadPoolExecutor(max_workers=min(self.parallel, len(order)), thread_name_prefix="prtrail-disprove") as ex:
                results = list(ex.map(check, order))
        else:
            results = [check(f) for f in order]
        for f, r, stopped in results:
            if r is None:
                f["status"] = "potential"
                f["checks_passed"] = ["Not verified: budget reached before the disprove step"]
                self.emit("upsert", "findings", self._public(f), "")
                continue
            self._apply_disprove(f, r)
        for s in self.steps.values():
            if s.finished and s.finding_ids:
                s.boxes = self._finding_boxes(s)
                self._emit_step(s, "checked")

    def _merge_duplicates(self, cands: list[dict]) -> list[dict]:
        """Show each problem once: fold duplicate candidates into one before they cost a disprove call."""
        from . import dedupe
        pairs: list[tuple[str, str]] = []
        if len(cands) >= 3 and not self.stopped_reason:
            def ask(**kw: Any) -> Any:
                return self._llm().call(phase="dedupe", step_id=None, max_turns=2, max_tokens=4000,
                                        read_tools=False, **kw)
            pairs = dedupe.model_pairs(ask, cands, system=P.SYSTEM_DEDUPE, output_tool=P.REPORT_DUPLICATES,
                                       prompt=P.dedupe_prompt)
        keep: list[dict] = []
        merged = 0
        for members in dedupe.group(cands, pairs):
            primary = dedupe.pick_primary(members)
            keep.append(primary)
            for other in members:
                if other is primary:
                    continue
                merged += 1
                where = f"{other['file']}:{other.get('line') or '?'}"
                other["status"] = "demoted"
                other["demoted_reason"] = (f"Same problem as \"{primary['title']}\", so it is shown once. "
                                           f"This copy was raised at {where}.")
                note = f"Also raised at {where}: {other['title']}"
                if note not in primary.setdefault("evidence", []):
                    primary["evidence"].append(note)
                self.emit("upsert", "findings", self._public(other), f"Merged duplicate: {other['title']}")
        if merged:
            self.narrate(f"Merged {merged} duplicate finding{'s' if merged != 1 else ''}, so each problem is shown and "
                         f"checked once.", phase="disprove")
        return keep

    def _apply_disprove(self, f: dict, r: DisproveResult) -> None:
        f["_disprove"] = r
        if not r.survived:
            f["status"] = "demoted"
            f["demoted_reason"] = "Disproved: " + clean_text(r.reason) + (f" ({'; '.join(r.evidence[:2])})" if r.evidence else "")
            self.narrate(f"Demoted \"{f['title']}\": {r.reason}", kind="info", phase="disprove")
        else:
            f["status"] = "confirmed" if r.verdict == "real" else "potential"
            checks = []
            if r.verdict == "unchecked":
                checks.append("Not verified: the disprove step failed")
            else:
                n = len(r.searched)
                searched = f", {n} place{'s' if n != 1 else ''} searched" if n else ""
                checks.append(f"Survived the disprove step{searched}")
            if r.votes:
                checks.append(f"{r.votes[0]} of {r.votes[1]} passes")
            f["checks_passed"] = checks
            f["evidence"] = list(r.evidence) + [e for e in f.get("evidence") or [] if e.startswith("Also raised at")]
            kind = "confirmed" if f["status"] == "confirmed" else "potential"
            self.narrate(f"{f['title']}: {kind} {f['severity']} issue at {f['file']}:{f.get('line') or '?'}.",
                         kind="finding", phase="disprove")
        self.emit("upsert", "findings", self._public(f), f"Checked: {f['title']}")

    def do_anchor(self) -> None:
        live = [f for f in self.findings.values() if f["status"] not in ("demoted",)]
        if not live:
            for s in self.steps.values():
                if s.plan.node_id and s.finding_ids:
                    self._node(s.plan.node_id, finding_ids=[])
            return
        self.phase("anchor", "Pinning findings to lines")
        for f in live:
            if f.get("_carried"):
                continue  # placed and checked by the re-review step against the new head
            st = self.steps.get(f.get("step_id") or "")
            hint = (st.plan.start, st.plan.end) if st and st.plan.file == f["file"] else None
            a = anchor_quote(self.source.read(f["file"]), f["quote"], hint)
            r: Optional[DisproveResult] = f.get("_disprove")
            if f.get("_resumed") and a.anchored:
                continue  # verified in the earlier run; keep its status and confidence
            if not a.anchored:
                f.update(line=None, end_line=None, anchored=False, status="demoted",
                         demoted_reason="The quoted code was not found in the file at the head commit, so it can't be "
                                        "pinned to a line.")
            else:
                f.update(line=a.line, end_line=a.end_line, anchored=True)
                if not any("nchored" in c for c in f["checks_passed"]):
                    f["checks_passed"] = f["checks_passed"] + [f"Anchored to line {a.line}" + (" (close match)" if a.method == "fuzzy" else "")]
            conf, band = confidence_from_signals(
                survived_disprove=None if (r is None or r.verdict == "unchecked") else r.survived,
                votes=r.votes if r else None, tool_evidence=len(r.evidence) if r else 0, anchored=f["anchored"],
                disprove_verdict=r.verdict if r else "")
            f["confidence"], f["band"] = conf, band
            if f["status"] == "confirmed" and band == "low":
                f["status"] = "potential"
            self.emit("upsert", "findings", self._public(f), "")
        # pin findings to flow nodes; a node whose findings were all demoted loses its pins
        by_node: dict[str, list[str]] = {}
        for f in self.findings.values():
            st = self.steps.get(f.get("step_id") or "")
            if st and st.plan.node_id:
                ids = by_node.setdefault(st.plan.node_id, [])
                if f["status"] != "demoted":
                    ids.append(f["id"])
        for nid, ids in by_node.items():
            self._node(nid, finding_ids=ids)

    def do_budget(self) -> None:
        live = [f for f in self.findings.values()]
        keep, over = rank_and_budget(live, self.finding_budget)
        for f in over:
            f["status"] = "demoted"
            f["demoted_reason"] = (f"Over the finding budget of {self.finding_budget}; ranked lower by severity and "
                                   f"confidence. Still one click away.")
        for f in keep + over:
            self.emit("upsert", "findings", self._public(f), "")
        if over:
            self.narrate(f"Showing {len(keep)} findings; {len(over)} more moved to the demoted drawer by the finding budget.",
                         phase="anchor")
        for s in self.steps.values():
            if s.finding_ids:
                s.boxes = self._finding_boxes(s)
                self._emit_step(s, "checked" if s.finished else "draft")

    # -- whole picture ------------------------------------------------------------
    def _shown(self) -> list[dict]:
        return sorted([f for f in self.findings.values() if f["status"] in ("confirmed", "potential", "disputed")],
                      key=lambda f: f.get("n") or 99)

    def _step_summaries(self) -> list[dict]:
        out = []
        for s in self.steps.values():
            st = s.plan
            out.append({"id": st.id, "title": st.title, "file": st.file, "start_line": st.start, "end_line": st.end,
                        "intent": s.intent or s.narration})
        return out

    def do_whole_picture(self) -> None:
        if self.stopped_reason or self.incremental:
            return  # a re-review keeps the earlier goals and story; only the new commits are walked
        if self._already_done("whole_picture"):
            return
        self.phase("whole_picture", "Whole picture")
        pr = self.target.pr
        deleted = [f for f in (self.tri.logic_files if self.tri else []) if f.diff.change == "deleted"]
        unreached = [self.graph.units[u].label for u in (self.plan.unreached_units if self.plan else []) if u in self.graph.units]
        extra = []
        for f in deleted:
            mod = Path(f.path).stem
            refs = self.source.grep(rf"\b{re.escape(mod)}\b", "**/*", 15)
            extra.append(f"{f.path} was deleted; references at head: " + (", ".join(f"{p}:{n}" for p, n, _ in refs) or "none"))
            self.log.add(phase="whole_picture", step_id=None, tool="prompt", detail=f"deleted:{f.path}")
        user = P.whole_picture_prompt(steps=self._step_summaries(), findings=self._shown(),
                                      goals=[g.model_dump() for g in pr.goals], unreached=unreached + extra,
                                      demoted=[f for f in self.findings.values() if f["status"] == "demoted"])
        try:
            res = self._llm().call(phase="whole_picture", system=P.SYSTEM_REVIEW, user=user, output_tool=P.REPORT_WHOLE,
                                   shared_context=self.shared_ctx)
        except BudgetExceeded as e:
            self._stop(str(e))
            return
        except LLMError as e:
            self.narrate(f"Whole-picture pass failed: {e}", kind="warning")
            return
        if not res.data:
            self.narrate(f"Whole-picture pass returned no report ({res.error}).", kind="warning")
            return
        goals = [g.model_dump() for g in pr.goals]
        by_id = {str(g.get("id")): g for g in res.data.get("goals") or [] if isinstance(g, dict)}
        for g in goals:
            got = by_id.get(g["id"])
            if got and got.get("status") in ("achieved", "partly", "missed", "unknown"):
                g["status"], g["reason"] = got["status"], clean_text(got.get("reason"))
            elif g["status"] == "pending":
                g["status"], g["reason"] = "unknown", "Not judged by the whole-picture pass."
        self.emit("set", "pr.goals", goals, "Goals judged")
        self.target.pr.goals = [type(pr.goals[0]).model_validate(g) for g in goals] if pr.goals else []
        if res.data.get("summary"):
            self.narrate(clean_text(res.data["summary"]), phase="whole_picture")
        cross = [x for x in res.data.get("findings") or [] if isinstance(x, dict)]
        if cross:
            pseudo = PlannedStep(id=self._last_step_id(), index=0, title="Whole picture", file=str(cross[0].get("file") or ""),
                                 start=1, end=1)
            for raw in cross[:3]:
                pseudo.file = str(raw.get("file") or pseudo.file)
                f = self._new_finding(raw, pseudo, origin="whole_picture")
                if not f or f["status"] == "demoted":
                    continue
                f["step_id"] = None
                try:
                    r = disprove_one(self._llm(), f, self.source.lines, model=self.deep_model, passes=1)
                except (BudgetExceeded, LLMError) as e:
                    r = DisproveResult(f["id"], survived=True, verdict="unchecked", reason=str(e))
                self._apply_disprove(f, r)
            self.do_anchor()
            self.do_budget()
        self._phase_done("whole_picture")

    def _last_step_id(self) -> str:
        return list(self.steps)[-1] if self.steps else "s0"

    def do_story(self) -> None:
        if self.stopped_reason or self.incremental or self._already_done("story"):
            return
        eps = [e.model_dump() for e in (self.plan.entrypoints if self.plan else [])]
        user = P.story_prompt(steps=self._step_summaries(), findings=self._shown(), entrypoints=eps)
        try:
            res = self._llm().call(phase="story", system=P.SYSTEM_REVIEW, user=user, output_tool=P.REPORT_STORY,
                                   shared_context=self.shared_ctx, read_tools=False, max_turns=3)
        except BudgetExceeded as e:
            self._stop(str(e))
            return
        except LLMError as e:
            self.narrate(f"Story pass failed: {e}", kind="warning")
            return
        if res.data:
            self.emit("set", "story", Story.model_validate({k: clean_text(res.data.get(k)) if k != "example" else str(res.data.get(k, "")) for k in
                                                            ("headline", "before", "after", "example", "watch")}).model_dump(),
                      "Story written")
            self._phase_done("story")

    def _carried_check_answers(self) -> dict[str, dict]:
        """The earlier review's checklist answers, for a re-review's scores without a model call. A "no" that
        rested on a finding now fixed no longer counts."""
        from .scoring import MODEL_IMPL_CHECKS, MODEL_SIMPL_CHECKS
        ids = {c.id for c in MODEL_IMPL_CHECKS + MODEL_SIMPL_CHECKS}
        out: dict[str, dict] = {}
        scores = (self.prev or {}).get("scores") or {}
        for part in ("implementation", "simplicity"):
            for c in (scores.get(part) or {}).get("checks") or []:
                if c.get("id") not in ids:
                    continue
                fid = c.get("finding_id")
                f = self.findings.get(fid) if fid else None
                if f is not None and f.get("carried") == "fixed":
                    out[c["id"]] = {"passed": None, "evidence": "", "finding_id": None}
                else:
                    out[c["id"]] = {"passed": c.get("passed"), "evidence": str(c.get("evidence") or ""),
                                    "finding_id": fid if f is not None else None}
        return out

    def do_scores(self) -> None:
        assert self.tri is not None
        if self._already_done("scores"):
            return
        if self.incremental:
            answers_impl = self._carried_check_answers()
        else:
            answers_impl = self._checklist()
        tri = self.pr_tri if (self.incremental and self.pr_tri is not None) else self.tri
        findings = list(self.findings.values())
        goals = [g.model_dump() for g in self.target.pr.goals]
        gen_alone = [f.path for f in tri.of_kind("generated") if "no source change" in f.note]
        auto = auto_checks(findings=findings, goals=goals, test_files_changed=len(tri.of_kind("test")),
                           logic_files_changed=len(tri.logic_files),
                           major_bumps=[d.text() for d in tri.dep_changes if d.major_bump],
                           generated_without_source=gen_alone,
                           unreached=[self.graph.units[u].label for u in (self.plan.unreached_units if self.plan else [])
                                      if u in self.graph.units])
        open_q = set()
        for q in self.out.state.get("questions", []):
            if q.get("status") == "open":
                open_q.update(q.get("affects") or [])
        impl = implementation_score(findings=findings, goals=goals, answers=answers_impl, auto=auto,
                                    open_question_findings=open_q or None)
        changed = {f.path: f.diff.changed_head_lines() for f in tri.logic_files if f.diff.change != "deleted"}
        renames = {f.path: f.diff.old_path for f in tri.logic_files if f.diff.old_path and f.diff.old_path != f.path}
        new_deps = sum(1 for d in tri.dep_changes if d.kind == "added")
        metrics = local_metrics(changed, self.base_source.read, self.source.read, new_dependencies=new_deps, renames=renames)
        simp = simplicity_score(metrics=metrics, answers=answers_impl)
        self.emit("set", "scores", {"implementation": impl, "simplicity": simp},
                  f"Scores: implementation {impl['value']}, simplicity {simp['value']}")
        if answers_impl or self.incremental:
            self._phase_done("scores")

    def _checklist(self) -> dict[str, dict]:
        assert self.tri is not None
        answers_impl: dict[str, dict] = {}
        tests_numbered: list[str] = []
        for tf in self.tri.of_kind("test"):
            if tf.diff.change == "deleted":
                continue
            lines = self.source.lines(tf.path)
            changed = sorted(set(tf.diff.added_lines))
            if not changed:
                continue
            a, b = max(1, changed[0] - 2), min(len(lines), changed[-1] + 2)
            if b - a > 300:
                b = a + 300
            tests_numbered.append(f"{tf.path}:\n```\n" + "\n".join(
                f"{'>' if (a + i) in changed else ' '}{a + i:5d} | {t}" for i, t in enumerate(lines[a - 1:b])) + "\n```")
            self._pending_test_logs.append((tf.path, a, b))
        if not self.stopped_reason:
            user = P.checks_prompt(steps=self._step_summaries(), findings=self._shown(), tests_numbered=tests_numbered)
            try:
                res = self._llm().call(phase="checks", system=P.SYSTEM_REVIEW, user=user, output_tool=P.REPORT_CHECKS,
                                       shared_context=self.shared_ctx)
                if res.data:
                    for path, a, b in self._pending_test_logs:
                        self.log.add(phase="checks", step_id=None, tool="prompt", path=path, start=a, end=b)
                        self.file_update(path, review_status="done", note="checked against the logic")
                    for c in res.data.get("checks") or []:
                        if not isinstance(c, dict) or not c.get("id"):
                            continue
                        ans = c.get("answer")
                        passed = True if ans == "yes" else False if ans == "no" else None
                        fid = c.get("finding_id") if isinstance(c.get("finding_id"), str) and c.get("finding_id") in self.findings else None
                        answers_impl[str(c["id"])] = {"passed": passed, "evidence": str(c.get("evidence", "")), "finding_id": fid}
            except BudgetExceeded as e:
                self._stop(str(e))
            except LLMError as e:
                self.narrate(f"Checklist pass failed: {e}", kind="warning")
        return answers_impl

    def do_coverage(self) -> Coverage:
        assert self.tri is not None
        finished = {sid: {"file": s.plan.file, "start_line": s.plan.start, "end_line": s.plan.end}
                    for sid, s in self.steps.items() if s.finished}
        ctx_entries = [e for e in self.log.entries if e.phase == "context"]
        ctx_units = len({(e.path, e.start) for e in ctx_entries})
        ctx_lines = sum(e.end - e.start + 1 for e in {(e.path, e.start, e.end): e for e in ctx_entries}.values())
        cov = compute_coverage(self.tri, self.log, finished, self.source.read, gap_reasons=self.gap_reasons,
                               context_units=ctx_units, context_lines=ctx_lines)
        if self.incremental:
            for row in cov.rows:
                row.how = {"Core logic": "changed in the new commits, walked and checked",
                           "Tests": "changed in the new commits; the checklist is kept from the earlier review"}.get(
                               row.kind, row.how)
        self.emit("set", "coverage", cov.model_dump(mode="json"),
                  f"Coverage: {cov.logic_lines_done}/{cov.logic_lines_total} logic lines")
        return cov

    def do_verdict(self) -> None:
        self.rereview_summary()
        self.phase("verdict", "Verdict")
        v = recompute_verdict(self.out.state)
        self.emit("set", "verdict", v, f"Verdict: {v['label']}")
        self.narrate(f"Verdict: {v['label']}. Rule fired: {v['rule']}" + (" Provisional until open questions are answered."
                                                                         if v.get("provisional") else ""),
                     phase="verdict")

    def pause_for_limit(self, e: UsageLimitReached) -> None:
        """Stop at a usage limit: keep what finished, say when to resume, and mark the run resumable."""
        sid = self.out.state.get("id")
        when = ""
        if e.reset_at:
            when = datetime.fromtimestamp(e.reset_at).strftime("%H:%M on %d %b")
        msg = (f"{str(e).rstrip('.')}. " + (f"It resets at {when}. " if when else "")
               + f"What finished is saved; resume {'then' if when else 'later'} with `prtrail resume {sid}` "
               f"or the Resume button.")
        self.narrate(msg, kind="warning")
        self.emit("merge", "run", {"status": "paused", "phase": "paused", "stopped": "limit", "message": msg},
                  "Review paused")

    def rereview_summary(self) -> None:
        if not self.incremental:
            return
        fixed = [f for f in self.findings.values() if f.get("carried") == "fixed"]
        still = [f for f in self.findings.values() if f.get("carried") in ("open", "moved")]
        moved = [f for f in still if f.get("carried") == "moved"]
        new = [f for f in self.findings.values() if not f.get("carried") and f["status"] in RR.SHOWN]
        rr = dict(self.out.state.get("rereview") or {})
        rr.update(fixed=len(fixed), still_open=len(still), moved=len(moved), new=len(new))
        self.emit("set", "rereview", rr, f"{len(fixed)} fixed, {len(still)} still open, {len(new)} new")
        self.narrate(f"Since the earlier review: {len(fixed)} fixed, {len(still)} still open"
                     + (f" ({len(moved)} moved)" if moved else "") + f", {len(new)} new.", phase="verdict")

    def finish(self) -> None:
        for f in self.tri.files if self.tri else []:
            n = sum(1 for x in self.findings.values() if x["file"] == f.path and x["status"] != "demoted")
            status = "done" if f.kind in ("logic", "migration", "test", "config", "lockfile", "docs") else "skipped"
            if f.kind in ("logic", "migration"):
                mine = [s for s in self.steps.values() if s.plan.file == f.path]
                if mine and not all(s.finished for s in mine):
                    status = "done" if any(s.finished for s in mine) else "skipped"
            self.file_update(f.path, findings=n, review_status=status)
        self.emit("merge", "run", {"status": "done", "phase": "done", "finished_at": _now(),
                                   "stopped": "budget" if self.stopped_reason else "",
                                   "message": self.stopped_reason and (
                                       f"{self.stopped_reason} Some code was not reviewed. To finish it, run "
                                       f"`prtrail resume {self.out.state.get('id')} --budget <more>`.")},
                  "Review finished")
        usd = self.costs.usd
        self.narrate(f"Done in {self.costs.cost.seconds:.0f} s of model time, ${usd:.2f}.", phase="done")


def _step_finished(step: dict) -> bool:
    """A stored step the model reviewed: it has the model's narration and no error. A failed step is walked again."""
    if step.get("error"):
        return False
    narration = str(step.get("narration") or "")
    return bool(narration) and not narration.startswith("Could not review this step")


def clean_text(s: Any) -> str:
    """Model prose for the UI: no em or en dashes (house style). Never used on quoted code."""
    t = str(s or "")
    t = t.replace(" \u2014 ", ", ").replace("\u2014", ", ").replace(" \u2013 ", ", ").replace("\u2013", "-")
    return t.strip()


def _short(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 3] + "..."


# --------------------------------------------------------------------------
# Public API
# --------------------------------------------------------------------------

def session_id_for(target: ReviewTarget) -> str:
    pr = target.pr
    slug = re.sub(r"[^A-Za-z0-9]+", "-", pr.repo).strip("-").lower() or "repo"
    return f"{slug}-{pr.number}" if pr.number else f"{slug}-local-{pr.head_sha[:8]}"


def initial_state(target: ReviewTarget, *, model: str = DEFAULT_MODEL, effort: str = "medium",
                  budget_usd: float = 5.0, backend: str = API) -> dict:
    """The state a session starts from before ``run_review`` emits anything.

    Every ``ReviewState`` field is present with its default, so a browser that
    opens the session before the first event still gets a complete shape.
    """
    from ..models import ReviewState
    return ReviewState.model_validate({
        "id": session_id_for(target),
        "created_at": _now(),
        "pr": target.pr.model_dump(mode="json"),
        "run": {"id": "A", "model": resolve_model(model), "effort": effort, "status": "queued", "phase": "queued",
                "budget_usd": budget_usd, "backend": backend,
                "manifest": {"backend": backend, "repo_path": target.repo_path, "repo_dir": target.repo_path,
                             "worktree_path": target.worktree_path, "base_sha": target.base_sha,
                             "head_sha": target.head_sha, "pid": os.getpid()}},
    }).model_dump(mode="json")


@dataclass
class IndexedPlan:
    """The code index and walk plan for a triaged diff. No model call."""

    graph: CodeGraph
    plan: WalkPlan
    changed: dict[str, list[int]]
    py: Optional[PyIndex] = None
    ts_parser: str = ""
    ts_fallback: str = ""


def index_and_plan(source: CodeSource, tri: TriageResult, rules: Any, graph: Optional[CodeGraph] = None) -> IndexedPlan:
    """Index the Python and TypeScript code, find entrypoints and plan the walk, locally.

    Used by the review itself and by the estimate's reading split (engine/split.py).
    """
    graph = graph if graph is not None else CodeGraph()
    logic = tri.logic_files
    py_changed = [f.path for f in logic if f.path.endswith(".py") and f.diff.change != "deleted"]
    ts_changed = [f.path for f in logic if f.path.endswith(TS_EXT) and f.diff.change != "deleted"]
    all_files: Optional[list[str]] = None
    if tri.fast:
        py_files = py_changed
        ts_files = ts_changed
    else:
        all_files = source.files()
        py_files = [f for f in all_files if f.endswith(".py")] if py_changed or tri.promoted else []
        ts_files = [f for f in all_files if f.endswith(TS_EXT) and not f.endswith(".d.ts")] if ts_changed else []
    py: Optional[PyIndex] = None
    ts_parser = ts_fallback = ""
    if py_files:
        py = PyIndex.build(source.read, py_files, rules)
        graph.merge(py.graph)
    if ts_files:
        ts = TsIndex.build(source.read, ts_files, rules, changed=ts_changed, all_files=all_files)
        ts_parser = ts.parser
        ts_fallback = ts.fallback_reason or ""
        graph.merge(ts.graph)
    changed: dict[str, list[int]] = {}
    loose: dict[str, list[int]] = {}
    ungraphed: dict[str, list[int]] = {}
    for f in logic:
        if f.diff.change == "deleted":
            continue
        head_lines = source.lines(f.path)
        lines = [ln for ln in f.diff.changed_head_lines()
                 if 1 <= ln <= max(1, len(head_lines)) and (ln > len(head_lines) or head_lines[ln - 1].strip()
                                                             or ln in f.diff.removed_anchors)]
        if not lines:
            continue
        if f.path in graph.by_file or (py is not None and f.path in py.by_path):
            c, l = assign_lines(graph, f.path, lines)
            for uid, ls in c.items():
                changed.setdefault(uid, []).extend(ls)
            if l:
                loose[f.path] = l
        else:
            ungraphed[f.path] = lines
    promoted: dict[str, tuple[int, str]] = {}
    for p in tri.promoted:
        for path, line in p.readers:
            u = graph.unit_at(path, line, ("function", "method"))
            if u is not None and u.id not in promoted:
                promoted[u.id] = (line, f"Reads changed config: {p.text()}")
    plan = plan_walk(graph, changed, loose_lines=loose, promoted=promoted, ungraphed_files=ungraphed, fast=tri.fast)
    return IndexedPlan(graph=graph, plan=plan, changed=changed, py=py, ts_parser=ts_parser, ts_fallback=ts_fallback)


def run_review(target: ReviewTarget, emitter: Any, *, model: str = DEFAULT_MODEL, effort: str = "medium",
               budget_usd: float = 5.0, fast: Optional[bool] = None, client: Any = None,
               deep_model: Optional[str] = None, memory_rules: Optional[list[str]] = None, run_id: str = "A",
               resume_state: Optional[dict] = None, sleep: Callable[[float], None] = time.sleep,
               seed: Optional[int] = None, question_cap: int = 3, finding_budget: int = 7,
               use_fallbacks: bool = True, backend: str = API, backend_options: Optional[dict] = None,
               repo_rules: bool = True, previous_state: Optional[dict] = None) -> dict:
    """Review ``target`` and emit events to ``emitter``. Returns the final state as a dict.

    ``client`` is an ``anthropic.Anthropic`` (created from the environment when
    None) or a ``fake.FakeClient``. ``resume_state`` is the stored state of an
    interrupted run of the same target; finished steps are kept, not re-run.
    ``backend`` is ``"api"`` (prtrail's own loop on the Messages API) or
    ``"claude-code"`` (each call through ``claude -p`` in the worktree);
    ``backend_options`` go to that backend (for Claude Code: ``auth``, ``bare``).
    ``repo_rules=False`` skips the repo's own guidance files (AGENTS.md, CLAUDE.md, CONTRIBUTING.md, ...);
    when on they are read from the base commit only, so the PR cannot change its own review's context.
    A given ``client`` or ``PRTRAIL_FAKE_LLM=1`` always runs the API loop on it.
    ``previous_state`` is a finished review of the same PR at an older head: only the commits since that
    head are walked and its shown findings are re-checked (``engine/rereview.py``). A usage limit pauses the
    run (status ``paused``, ``run.stopped = "limit"``) instead of failing it; resume it with ``resume_review``.
    """
    run = _Run(target, emitter, model=model, effort=effort, budget_usd=budget_usd, fast=fast, client=client,
               deep_model=deep_model, memory_rules=memory_rules, run_id=run_id, sleep=sleep, seed=seed,
               question_cap=question_cap, finding_budget=finding_budget, use_fallbacks=use_fallbacks,
               resume_state=resume_state, backend=backend, backend_options=backend_options, repo_rules=repo_rules,
               previous_state=previous_state)
    try:
        run.start()
        run.do_triage()
        run.do_graph()
        run.do_walk()
        run.do_recheck()
        run.do_disprove()
        run.do_anchor()
        run.do_budget()
        run.do_whole_picture()
        run.do_story()
        run.do_scores()
        run.do_coverage()
        run.do_verdict()
        run.finish()
    except UsageLimitReached as e:
        run.pause_for_limit(e)
    except Exception as e:
        run.emit("merge", "run", {"status": "failed", "phase": "failed", "message": f"Review failed: {e}",
                                  "finished_at": _now()}, "Review failed")
        raise
    return run.out.state


# --------------------------------------------------------------------------
# Resume a paused review
# --------------------------------------------------------------------------

def resume_problem(state: dict, *, budget_usd: Optional[float] = None) -> Optional[str]:
    """Why ``state`` can't be resumed now, as one sentence with the fix, or None when it can."""
    run = state.get("run") or {}
    status = run.get("status")
    sid = state.get("id")
    if status in ("running", "queued"):
        return "This review is still running."
    if status == "done" and run.get("stopped") != "budget":
        return ("This review finished, so there is nothing to resume; to review commits pushed since, run "
                "`prtrail review <PR> --update`.")
    if status not in ("paused", "failed", "done"):
        return f"A review in state {status!r} can't be resumed."
    budget = float(budget_usd if budget_usd is not None else run.get("budget_usd") or 5.0)
    spent = float((state.get("cost") or {}).get("usd") or 0.0)
    if spent >= budget:
        more = max(budget * 2, spent + 1.0)
        return (f"This review already spent ${spent:.2f} of its ${budget:.2f} budget; fix: resume with a higher "
                f"budget, for example `prtrail resume {sid} --budget {more:.0f}`.")
    return None


def resume_review(state: dict, emitter: Any, *, client: Any = None, budget_usd: Optional[float] = None,
                  previous_state: Optional[dict] = None, target: Optional[ReviewTarget] = None,
                  sleep: Callable[[float], None] = time.sleep) -> dict:
    """Continue an interrupted review in place, with the same model, backend, effort and commits.

    Finished steps, findings, questions and answers are kept; failed and unfinished steps are walked again;
    model phases that already finished are skipped; the budget counts what was already spent. A re-review
    needs ``previous_state`` (the earlier session it builds on). ``target`` defaults to the stored commits
    (``target.target_from_state``), so a push since the pause does not change what is resumed.
    """
    from .target import target_from_state
    run = state.get("run") or {}
    m = run.get("manifest") or {}
    backend, options = session_backend(state)
    if target is None:
        target = target_from_state(state)
    budget = float(budget_usd if budget_usd is not None else run.get("budget_usd") or 5.0)
    # keep the walk plan the interrupted run made; with nothing walked yet, decide afresh
    fast: Optional[bool] = (run.get("mode") == "fast") if state.get("steps") else None
    repo_rules = (m.get("repo_rules") or {}).get("enabled", True) if isinstance(m.get("repo_rules"), dict) else True
    return run_review(target, emitter, model=run.get("model") or DEFAULT_MODEL, effort=run.get("effort") or "medium",
                      budget_usd=budget, fast=fast, client=client, deep_model=(m.get("models") or {}).get("deep"),
                      run_id=run.get("id") or "A", resume_state=state, sleep=sleep, backend=backend,
                      backend_options=options, repo_rules=repo_rules, previous_state=previous_state,
                      finding_budget=int(state.get("finding_budget") or 7),
                      question_cap=int(state.get("question_cap") or 3))


# --------------------------------------------------------------------------
# Rebut and Ask on a stored review
# --------------------------------------------------------------------------

def _source_from_state(state: dict, worktree: Optional[str] = None) -> CodeSource:
    m = (state.get("run") or {}).get("manifest") or {}
    pr = state.get("pr") or {}
    return CodeSource(root=worktree or m.get("worktree_path"), repo_path=m.get("repo_path") or m.get("repo_dir"),
                      sha=m.get("head_sha") or pr.get("head_sha"))


def session_backend(state: dict) -> tuple[str, dict]:
    """The backend a stored review ran on and its options, so Ask, Rebut and answers use the same one."""
    run = state.get("run") or {}
    m = run.get("manifest") or {}
    backend = m.get("backend") or run.get("backend") or API
    return (backend if backend in BACKENDS else API), dict(m.get("backend_options") or {})


def _state_llm(state: dict, client: Any, *, model: str, source: CodeSource, tracker: CostTracker,
               sleep: Callable[[float], None]) -> Any:
    backend, options = session_backend(state)
    run = state.get("run") or {}
    return make_llm(backend, client=client, model=model, effort=run.get("effort", "medium"), source=source,
                    tool_log=ToolLog(), costs=tracker, sleep=sleep, options=options)


def _merge_cost(state: dict, tracker: CostTracker) -> dict:
    old = copy.deepcopy(state.get("cost") or {"usd": 0, "tokens_in": 0, "tokens_out": 0, "cache_read": 0,
                                              "seconds": 0, "by_phase": []})
    new = tracker.cost
    for k in ("usd", "tokens_in", "tokens_out", "cache_read", "seconds"):
        old[k] = round((old.get(k) or 0) + getattr(new, k), 6) if k in ("usd", "seconds") else (old.get(k) or 0) + getattr(new, k)
    old.setdefault("by_phase", []).extend(p.model_dump() for p in new.by_phase)
    if new.source:
        old["source"] = new.source
    return old


def engine_rebut(state: dict, finding_id: str, reason: str, client: Any = None, *, model: Optional[str] = None,
                 emitter: Any = None, worktree: Optional[str] = None, budget_usd: float = 1.0,
                 sleep: Callable[[float], None] = time.sleep) -> dict:
    """Fresh check of one finding with the developer's reason as evidence.

    The finding is dropped (demoted) only if the code supports the reason;
    otherwise it stays, marked ``disputed`` with the reason. Returns
    ``{"finding", "verdict", "usd", "model"}`` and emits the changes if an
    emitter is given.
    """
    f = next((x for x in state.get("findings", []) if x.get("id") == finding_id), None)
    if f is None:
        raise KeyError(f"No finding {finding_id}")
    run = state.get("run") or {}
    model = resolve_model(model or ((run.get("manifest") or {}).get("models") or {}).get("deep") or run.get("model") or DEFAULT_MODEL)
    source = _source_from_state(state, worktree)
    tracker = CostTracker(budget_usd=budget_usd)
    llm = _state_llm(state, client, model=model, source=source, tracker=tracker, sleep=sleep)
    res = llm.call(phase="rebut", system=P.SYSTEM_REBUT,
                   user=P.rebut_prompt(finding=f, reason=reason, code_numbered=cited_code(source.lines, f)),
                   output_tool=P.REPORT_REBUT, max_turns=8, max_tokens=16000)
    nf = dict(f)
    nf["disputed_reason"] = reason
    if res.data and res.data.get("code_supports_reason") is True:
        ev = "; ".join(str(e) for e in (res.data.get("evidence") or [])[:3])
        nf["status"] = "demoted"
        nf["demoted_reason"] = f"Dropped after your rebuttal, the code supports it: {res.data.get('reason', '')}" + (f" ({ev})" if ev else "")
    else:
        nf["status"] = "disputed"
        why = res.data.get("reason", "") if res.data else (res.error or "re-check failed")
        nf["evidence"] = list(nf.get("evidence") or []) + [f"Re-check after your rebuttal kept it: {why}"]
    new_state = copy.deepcopy(state)
    for i, x in enumerate(new_state.get("findings", [])):
        if x.get("id") == finding_id:
            new_state["findings"][i] = nf
    verdict = recompute_verdict(new_state)
    cost = _merge_cost(state, tracker)
    if emitter is not None:
        emitter.emit("upsert", "findings", nf, f"Rebut checked: {nf['title']}")
        emitter.emit("set", "verdict", verdict, f"Verdict: {verdict['label']}")
        emitter.emit("set", "cost", cost, "")
    return {"finding": nf, "verdict": verdict, "usd": round(tracker.usd, 6), "model": model}


def effects_from_raw(raw: Any, new_ids: list[str], options: list[str], affects: list[str]) -> dict[str, dict[str, dict]]:
    """Turn the model's ``effects`` list into ``Question.effects``: option -> finding id -> field changes.

    Indexes point into this step's findings; options must match one of the question's options
    (case and spacing ignored). Unknown options and findings outside ``affects`` are dropped.
    """
    out: dict[str, dict[str, dict]] = {}
    if not isinstance(raw, list):
        return out
    by_norm = {" ".join(o.lower().split()): o for o in options}
    for item in raw:
        if not isinstance(item, dict):
            continue
        opt = by_norm.get(" ".join(str(item.get("option", "")).lower().split()))
        i = item.get("finding")
        if opt is None or not isinstance(i, int) or not 0 <= i < len(new_ids) or new_ids[i] not in affects:
            continue
        change: dict[str, Any] = {}
        if item.get("severity") in ("critical", "high", "medium", "low"):
            change["severity"] = item["severity"]
        if item.get("drop") is True:
            change["status"] = "demoted"
            change["demoted_reason"] = f"Dropped by your answer \"{opt}\"."
        if item.get("assumption"):
            change["assumption"] = clean_text(item["assumption"])
        if change:
            out.setdefault(opt, {})[new_ids[i]] = change
    return out


def engine_answer(state: dict, question_id: str, answer: str, client: Any = None, *, model: Optional[str] = None,
                  emitter: Any = None, worktree: Optional[str] = None, budget_usd: float = 0.5,
                  sleep: Callable[[float], None] = time.sleep) -> dict:
    """Re-check the findings a question affects in the light of the developer's answer.

    Returns ``{"changes": {finding_id: {field: value}}, "reasons": {finding_id: str}, "usd", "model"}``.
    The caller applies the changes and recomputes the verdict, so a model re-check and a
    question's stated effects go through the same path.
    """
    q = next((x for x in state.get("questions", []) if x.get("id") == question_id), None)
    if q is None:
        raise KeyError(f"No question {question_id}")
    affected = [f for f in state.get("findings", []) if f.get("id") in set(q.get("affects") or [])]
    if not affected:
        return {"changes": {}, "reasons": {}, "usd": 0.0, "model": ""}
    run = state.get("run") or {}
    model = resolve_model(model or ((run.get("manifest") or {}).get("models") or {}).get("deep") or run.get("model") or DEFAULT_MODEL)
    source = _source_from_state(state, worktree)
    tracker = CostTracker(budget_usd=budget_usd)
    llm = _state_llm(state, client, model=model, source=source, tracker=tracker, sleep=sleep)
    code = {f["id"]: cited_code(source.lines, f) for f in affected}
    res = llm.call(phase="recheck", system=P.SYSTEM_RECHECK,
                   user=P.recheck_prompt(question=q, answer=answer, findings=affected, code=code),
                   output_tool=P.REPORT_RECHECK, max_turns=8, max_tokens=16000)
    if not res.data:
        raise LLMError(res.error or "re-check returned nothing")
    ids = {f["id"] for f in affected}
    changes: dict[str, dict] = {}
    reasons: dict[str, str] = {}
    for item in res.data.get("findings") or []:
        if not isinstance(item, dict) or item.get("id") not in ids:
            continue
        fid = item["id"]
        change: dict[str, Any] = {}
        if item.get("severity") in ("critical", "high", "medium", "low"):
            change["severity"] = item["severity"]
        if item.get("drop") is True:
            change["status"] = "demoted"
            change["demoted_reason"] = f"Dropped after your answer: {clean_text(item.get('reason', ''))}"
        if item.get("assumption"):
            change["assumption"] = clean_text(item["assumption"])
        if item.get("reason"):
            change["note"] = clean_text(item["reason"])
            reasons[fid] = change["note"]
        changes[fid] = change
    if emitter is not None:
        emitter.emit("set", "cost", _merge_cost(state, tracker), "")
    return {"changes": changes, "reasons": reasons, "usd": round(tracker.usd, 6), "model": model}


def engine_ask(state: dict, question: str, step_id: Optional[str] = None, client: Any = None, *,
               model: Optional[str] = None, emitter: Any = None, worktree: Optional[str] = None,
               budget_usd: float = 0.5, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Answer a question about the reviewed PR. Returns ``{"answer", "model", "usd"}``."""
    run = state.get("run") or {}
    model = resolve_model(model or run.get("model") or DEFAULT_MODEL)
    source = _source_from_state(state, worktree)
    tracker = CostTracker(budget_usd=budget_usd)
    llm = _state_llm(state, client, model=model, source=source, tracker=tracker, sleep=sleep)
    pr = state.get("pr") or {}
    v = state.get("verdict") or {}
    shown = [f for f in state.get("findings", []) if f.get("status") in ("confirmed", "potential", "disputed")]
    summary = "\n".join([f"PR: {pr.get('repo')} #{pr.get('number')}: {pr.get('title')}",
                         f"Verdict: {v.get('label')} ({v.get('rule')})",
                         "Findings:"] + [f"- {f['id']} {f['severity']} {f['status']}: {f['title']} at {f['file']}:{f.get('line')}. {f.get('chain', '')}"
                                         for f in shown] +
                        ["Steps:"] + [f"- {s['id']} {s['title']} ({s['file']}:{s['start_line']})" for s in state.get("steps", [])][:60])
    step = next((s for s in state.get("steps", []) if s.get("id") == step_id), None) if step_id else None
    res = llm.call(phase="ask", system=P.SYSTEM_ASK, user=P.ask_prompt(question=question, state_summary=summary, step=step),
                   output_tool=P.REPORT_ANSWER, max_turns=8, max_tokens=16000)
    answer = clean_text(res.data.get("answer", "")) if res.data else f"Could not answer: {res.error}"
    if res.data and res.data.get("evidence"):
        answer += "\n\nEvidence: " + "; ".join(str(e) for e in res.data["evidence"][:6])
    if emitter is not None:
        emitter.emit("set", "cost", _merge_cost(state, tracker), "")
    from .scripted import fake_llm_enabled
    if client is None and fake_llm_enabled():
        shown_model = f"{model} (scripted stand-in, PRTRAIL_FAKE_LLM=1)"
    elif client is None and session_backend(state)[0] == CLAUDE_CODE:
        shown_model = f"{res.model or model} via Claude Code"
    elif client is None and session_backend(state)[0] == CODEX:
        shown_model = f"{res.model or model} via Codex"
    else:
        shown_model = model
    return {"answer": answer, "model": shown_model, "usd": round(tracker.usd, 6)}
