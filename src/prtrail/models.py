"""Data contract for prtrail.

Everything the engine produces, the store saves, the server streams and the
browser renders is described here. A review is a list of events; applying the
events in order (see ``apply_event``) gives the ``ReviewState`` the UI draws.

Keep this file the single source of truth. The frontend mirrors these shapes
in ``frontend/src/types.ts``.
"""

from __future__ import annotations

import copy
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

SCHEMA_VERSION = 1

FileKind = Literal["logic", "test", "config", "lockfile", "generated", "docs", "migration"]
Severity = Literal["critical", "high", "medium", "low"]
FindingStatus = Literal["confirmed", "potential", "demoted", "disputed", "draft"]
BoxKind = Literal["intent", "finding", "better_way", "unknown", "evidence"]
VerdictLabel = Literal["Needs rework", "Merge after fixes", "Merge", "Can't judge", "Pending"]
Phase = Literal[
    "queued", "fetch", "triage", "entrypoints", "walk", "leftover",
    "disprove", "anchor", "whole_picture", "verdict", "done", "failed", "paused",
]


class Goal(BaseModel):
    id: str
    text: str
    status: Literal["achieved", "partly", "missed", "unknown", "pending"] = "pending"
    reason: str = ""


class PullRequest(BaseModel):
    repo: str                      # "acme/docs-api"
    number: Optional[int] = None   # None for --local reviews
    title: str
    url: str = ""
    author: str = ""
    body: str = ""
    base_ref: str = ""
    head_ref: str = ""
    base_sha: str = ""
    head_sha: str = ""
    goals: list[Goal] = Field(default_factory=list)


class RunInfo(BaseModel):
    id: str = "A"                  # run label inside a session: A, B, ...
    model: str = ""                # e.g. "claude-sonnet-5-6"
    effort: str = "medium"
    mode: Literal["fast", "full", "replay"] = "full"
    status: Literal["queued", "running", "paused", "done", "failed"] = "queued"
    phase: Phase = "queued"
    message: str = ""              # e.g. "Rate limited, retrying in 40 s. Progress is saved."
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    budget_usd: float = 5.0
    backend: str = ""              # "api" | "claude-code"; "" for replays recorded before backends existed
    manifest: dict[str, Any] = Field(default_factory=dict)
    # The estimate printed before the run, kept so `prtrail stats` can compare it with the real cost:
    # {"usd": [low, high], "seconds": [low, high], "model": ..., "deep_model": ..., "mode": ...}.
    estimate: dict[str, Any] = Field(default_factory=dict)
    # Why a paused or stopped run did not finish, so it can be resumed: "" | "budget" | "limit" |
    # "interrupted" | "failed".
    stopped: str = ""
    # Model phases that finished (whole_picture, story, scores, recheck), so a resumed run skips them.
    phases_done: list[str] = Field(default_factory=list)


class Story(BaseModel):
    headline: str = ""             # "Uploads no longer wait for extraction"
    before: str = ""
    after: str = ""
    example: str = ""              # a real request and response through the new code, plain text
    watch: str = ""                # "What to watch" paragraph


class ChangedFile(BaseModel):
    path: str
    kind: FileKind
    change: Literal["added", "modified", "deleted", "renamed"] = "modified"
    additions: int = 0
    deletions: int = 0
    review_status: Literal["queued", "analysing", "done", "skipped"] = "queued"
    findings: int = 0
    note: str = ""                 # "test pass", "418 keys diffed", "generated, skipped"


class Entrypoint(BaseModel):
    id: str
    kind: Literal["http_route", "cli", "job", "consumer", "event_handler", "export", "unknown"]
    label: str                     # "POST /documents"
    file: str
    line: int
    framework: str = ""            # "fastapi"
    input_shape: str = ""          # JSON-ish text block
    shape_source: str = ""         # "pydantic model DocumentIn" or "inferred"


class FlowNode(BaseModel):
    id: str
    label: str                     # "create_job()"
    file: str = ""
    line: Optional[int] = None
    kind: Literal["entry", "changed", "context", "external", "data"] = "changed"
    inferred: bool = False         # link found by the model, not in code
    step_id: Optional[str] = None
    finding_ids: list[str] = Field(default_factory=list)
    status: Literal["pending", "visiting", "done"] = "pending"


class FlowEdge(BaseModel):
    id: Optional[str] = None       # optional, lets a producer replace an edge later
    source: str
    target: str
    label: str = ""
    inferred: bool = False


class Flow(BaseModel):
    nodes: list[FlowNode] = Field(default_factory=list)
    edges: list[FlowEdge] = Field(default_factory=list)


class Box(BaseModel):
    kind: BoxKind
    title: str = ""                # "Finding · high"
    body: str = ""                 # short markdown: `code`, **bold**, line breaks
    finding_id: Optional[str] = None
    severity: Optional[Severity] = None


class Step(BaseModel):
    id: str
    index: int                     # 1-based, call order
    title: str                     # "publish(\"job.created\")"
    entrypoint_id: Optional[str] = None
    node_id: Optional[str] = None
    file: str
    start_line: int
    end_line: int
    code: str                      # the lines start_line..end_line from the head commit
    highlight_lines: list[int] = Field(default_factory=list)
    status: Literal["draft", "checked"] = "draft"
    narration: str = ""
    boxes: list[Box] = Field(default_factory=list)
    error: str = ""                # set when the step could not be reviewed; a resumed run walks it again


FeedbackLabel = Literal["useful", "not-useful", "trade-off", "nit"]
FEEDBACK_LABELS: tuple[str, ...] = ("useful", "not-useful", "trade-off", "nit")
FEEDBACK_NAMES = {"useful": "Useful", "not-useful": "Not useful", "trade-off": "Intended trade-off", "nit": "Nit"}


class Feedback(BaseModel):
    """The user's mark on one finding. A measurement signal only: it never changes the verdict."""

    label: FeedbackLabel
    note: str = ""
    at: str = ""                   # ISO time it was given


class Finding(BaseModel):
    id: str
    n: int                         # display number among shown findings
    title: str
    severity: Severity
    status: FindingStatus
    area: Literal["correctness", "integration", "reliability", "security", "tests", "goal"] = "correctness"
    confidence: float = 0.0        # computed from signals, 0..1
    band: Literal["high", "medium", "low"] = "medium"
    file: str
    line: Optional[int] = None     # None = unanchored
    end_line: Optional[int] = None
    anchored: bool = True
    quote: str = ""                # code quoted by the model, matched to compute line
    chain: str = ""                # input -> consequence
    disprove_by: str = ""          # what would prove it wrong
    better_way: str = ""
    evidence: list[str] = Field(default_factory=list)
    checks_passed: list[str] = Field(default_factory=list)  # "Disprove step", "3 of 3 passes"
    step_id: Optional[str] = None
    demoted_reason: str = ""
    disputed_reason: str = ""      # the user's rebut reason, if any
    model: str = ""
    assumption: str = ""           # "Assumed retries are intended"
    feedback: Optional[Feedback] = None  # set by the user, see prtrail/feedback.py
    # On a re-review: "open" (code unchanged or the claim still holds), "moved" (still open, now at
    # another line or file), "fixed" (the anchored code changed and the claim no longer holds; shown
    # as demoted). "" for a finding raised in this review.
    carried: Literal["", "open", "moved", "fixed"] = ""
    previous_line: Optional[int] = None  # the line in the earlier review, for "moved"


class Question(BaseModel):
    id: str
    text: str
    why: str = ""                  # why asked, what it affects
    affects: list[str] = Field(default_factory=list)  # finding ids
    options: list[str] = Field(default_factory=list)
    assumption: str = ""           # used if unanswered
    status: Literal["open", "answered", "skipped"] = "open"
    answer: str = ""
    answered_by: Literal["", "you", "your AI"] = ""
    # What each answer does to the findings it affects:
    # answer option -> finding id -> field changes, for example
    # {"No, fail once": {"f2": {"severity": "medium", "assumption": "..."}}}.
    # Values are absolute, so answering again with another option is safe.
    effects: dict[str, dict[str, dict[str, Any]]] = Field(default_factory=dict)


class Unknown(BaseModel):
    id: str
    question: str
    status: Literal["answered", "open", "not_asked"]
    why_unknown: str = ""
    assumed: str = ""
    impact: str = ""
    sources: list[str] = Field(default_factory=list)
    answer: str = ""


class CoverageRow(BaseModel):
    kind: str                      # "Core logic", "Tests", ...
    files_done: int
    files_total: int
    lines_done: int
    lines_total: int
    how: str = ""


class CoverageGap(BaseModel):
    path: str
    lines: str                     # "210 to 288"
    count: int = 0
    reason: str = ""


class Coverage(BaseModel):
    logic_lines_done: int = 0
    logic_lines_total: int = 0
    logic_files_done: int = 0
    logic_files_total: int = 0
    threshold: float = 0.9
    rows: list[CoverageRow] = Field(default_factory=list)
    gaps: list[CoverageGap] = Field(default_factory=list)
    context_units: int = 0
    context_lines: int = 0

    @property
    def logic_ratio(self) -> float:
        if not self.logic_lines_total:
            return 1.0
        return self.logic_lines_done / self.logic_lines_total


class Verdict(BaseModel):
    label: VerdictLabel = "Pending"
    rule: str = ""                 # the rule that fired, in words
    provisional: bool = False
    waiting_on: list[str] = Field(default_factory=list)  # question ids
    previous: Optional[str] = None  # set when the verdict changed while reading
    change_reason: str = ""


class Check(BaseModel):
    id: str
    text: str                      # "Retries are safe"
    passed: Optional[bool] = None  # None = not applicable / not checked
    weight: int = 4
    evidence: str = ""             # "workers/extract.py:22"
    finding_id: Optional[str] = None


class Deduction(BaseModel):
    text: str
    points: int


class Score(BaseModel):
    value: Optional[int] = None
    cap: Optional[int] = None
    cap_reason: str = ""
    confidence: Optional[float] = None
    range_note: str = ""           # "58, or 46 if the assumption is wrong"
    summary: str = ""              # "complexity +4 across 6 functions"
    checks: list[Check] = Field(default_factory=list)
    deductions: list[Deduction] = Field(default_factory=list)
    metrics: dict[str, Any] = Field(default_factory=dict)


class Scores(BaseModel):
    implementation: Score = Field(default_factory=Score)
    simplicity: Score = Field(default_factory=Score)


class PhaseCost(BaseModel):
    phase: str
    usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    seconds: float = 0.0
    model: str = ""


class Cost(BaseModel):
    usd: float = 0.0
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0
    seconds: float = 0.0
    by_phase: list[PhaseCost] = Field(default_factory=list)
    source: str = ""               # "" = priced from the table; "estimated, from Claude Code" on that backend


class Narration(BaseModel):
    seq: int
    phase: str
    text: str
    kind: Literal["info", "finding", "warning", "thinking"] = "info"


class ReReview(BaseModel):
    """A review of only the commits pushed since an earlier finished review of the same PR."""

    previous_session: str
    previous_head_sha: str = ""
    head_sha: str = ""
    commits: int = 0               # new commits since the earlier head
    fixed: int = 0
    still_open: int = 0            # includes moved
    moved: int = 0
    new: int = 0
    note: str = ""                 # e.g. "Goals and the story are kept from the earlier review."


CompareGroup = Literal["both", "only_a", "only_b", "settled"]


class CrossCheck(BaseModel):
    """A fresh check of a finding only one run made, by the other run's model. Sees only the claim and code."""

    model: str = ""
    checked_run: str = ""          # the run whose finding was checked: "A" or "B"
    verdict: str = ""              # real | likely_real | not_real | unchecked
    reason: str = ""
    evidence: list[str] = Field(default_factory=list)


class CompareItem(BaseModel):
    """One problem in the comparison: found by both runs, by one, or settled by a cross-check."""

    id: str                        # "c1"
    group: CompareGroup
    title: str
    severity: Severity
    area: str = "correctness"
    file: str = ""
    line: Optional[int] = None
    a: Optional[str] = None        # finding id in run A (``findings``)
    b: Optional[str] = None        # finding id in run B (``other_runs.B.findings``)
    status: FindingStatus = "potential"   # reconciled status, what the reconciled verdict counts
    confidence: float = 0.0
    band: Literal["high", "medium", "low"] = "medium"
    note: str = ""                 # one plain line on what happened
    cross_check: Optional[CrossCheck] = None


class CompareRun(BaseModel):
    """One run's headline numbers, for a column of the Compare screen."""

    id: str
    model: str = ""
    effort: str = ""
    backend: str = ""
    status: str = ""
    verdict: Verdict = Field(default_factory=Verdict)
    implementation: Optional[int] = None
    simplicity: Optional[int] = None
    logic_lines_done: int = 0
    logic_lines_total: int = 0
    usd: float = 0.0
    seconds: float = 0.0
    cost_source: str = ""
    shown: int = 0                 # findings shown by that run on its own


class CheckChange(BaseModel):
    id: str
    text: str
    a: Optional[bool] = None
    b: Optional[bool] = None


class Compare(BaseModel):
    """A blind second review (run B) set against run A. See engine/rerun.py and engine/reconcile.py."""

    status: Literal["running", "reconciling", "done", "failed"] = "running"
    message: str = ""
    a: str = "A"
    b: str = "B"
    runs: list[CompareRun] = Field(default_factory=list)
    items: list[CompareItem] = Field(default_factory=list)
    verdict: Verdict = Field(default_factory=Verdict)   # reconciled verdict, by the usual rules
    check_changes: list[CheckChange] = Field(default_factory=list)
    counts: dict[str, int] = Field(default_factory=dict)  # both, only_a, only_b, settled
    cost: Cost = Field(default_factory=Cost)               # the cross-checks only
    estimate: dict[str, Any] = Field(default_factory=dict)
    started_at: Optional[str] = None
    finished_at: Optional[str] = None
    pid: Optional[int] = None      # the process running it, so an interrupted one can be marked failed


class GitHubPost(BaseModel):
    """A draft (pending) review posted to the PR on GitHub from this session, on the user's action."""

    review_id: Optional[int] = None
    html_url: str = ""
    state: str = "PENDING"
    at: str = ""
    head_sha: str = ""
    findings: list[str] = Field(default_factory=list)   # finding ids posted as inline comments
    comments: int = 0


class Sitting(BaseModel):
    """One reading sitting of a large PR: one or more entrypoint lanes, or the leftover pass."""

    label: str                     # "POST /documents" or "POST /documents, GET /jobs/{id}" or "leftover"
    lines: int = 0                 # changed logic lines, about
    lanes: list[str] = Field(default_factory=list)   # entrypoint ids, or ["leftover"]


class SizeNotice(BaseModel):
    """A calm notice when a PR is larger than people review well in one sitting. Computed locally, no model."""

    logic_lines: int = 0
    logic_files: int = 0
    over_lines: bool = False       # more than about 400 changed logic lines
    over_files: bool = False       # more than 20 logic files
    stacked: bool = False          # more than 20,000 changed logic lines: propose stacked PRs
    headline: str = ""             # "1,240 changed logic lines in 24 files"
    why: str = ""                  # one line on why size matters
    proposal: str = ""             # "Read in 3 sittings: 1) POST /documents (240 lines), ..."
    sittings: list[Sitting] = Field(default_factory=list)


class ReviewState(BaseModel):
    schema_version: int = SCHEMA_VERSION
    id: str
    created_at: str
    pr: PullRequest
    run: RunInfo = Field(default_factory=RunInfo)
    story: Story = Field(default_factory=Story)
    files: list[ChangedFile] = Field(default_factory=list)
    entrypoints: list[Entrypoint] = Field(default_factory=list)
    flow: Flow = Field(default_factory=Flow)
    steps: list[Step] = Field(default_factory=list)
    findings: list[Finding] = Field(default_factory=list)
    questions: list[Question] = Field(default_factory=list)
    unknowns: list[Unknown] = Field(default_factory=list)
    coverage: Coverage = Field(default_factory=Coverage)
    verdict: Verdict = Field(default_factory=Verdict)
    scores: Scores = Field(default_factory=Scores)
    cost: Cost = Field(default_factory=Cost)
    narration: list[Narration] = Field(default_factory=list)
    finding_budget: int = 7
    question_cap: int = 3
    previous_session: Optional[str] = None   # set on a re-review: the earlier session it builds on
    rereview: Optional[ReReview] = None
    # Runs after the first, keyed by run id ("B"): each is a full ReviewState-shaped dict written by a blind
    # second review (``prtrail rerun``). The top-level fields above stay run A, the review you read.
    other_runs: dict[str, dict[str, Any]] = Field(default_factory=dict)
    compare: Optional[Compare] = None
    # Draft reviews posted to GitHub from this session (``prtrail post`` or the Findings screen).
    github_posts: list[GitHubPost] = Field(default_factory=list)
    # Set when the PR is past the size people review well in one sitting (see engine/split.py).
    size: Optional[SizeNotice] = None


# --------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------
#
# An event changes one part of the state with one of four operations:
#   set     path="verdict"          value=<whole object>   replace a top-level key
#                                                            (dotted paths allowed: "run.phase")
#   upsert  path="findings"         value=<object with id>  insert or replace by "id"
#                                                            (flow nodes: path="flow.nodes")
#                                                            (files: matched by "path")
#   append  path="narration"        value=<object>          append to a list
#   merge   path="run"              value=<partial object>  shallow-merge into an object
#
# "label" is a short human line for the live feed. "seq" is assigned by the store.

Op = Literal["set", "upsert", "append", "merge"]


class Event(BaseModel):
    seq: int = 0
    op: Op
    path: str
    value: Any
    label: str = ""
    delay_ms: int = 0              # replay pacing hint only


_KEY_FOR = {"files": "path"}


def _get_parent(doc: dict, path: str) -> tuple[dict, str]:
    parts = path.split(".")
    cur = doc
    for p in parts[:-1]:
        cur = cur.setdefault(p, {})
    return cur, parts[-1]


def apply_event(state: dict, event: Event | dict) -> dict:
    """Apply one event to a state dict in place and return it."""
    ev = event if isinstance(event, Event) else Event.model_validate(event)
    parent, key = _get_parent(state, ev.path)
    value = copy.deepcopy(ev.value)
    if ev.op == "set":
        parent[key] = value
    elif ev.op == "merge":
        target = parent.setdefault(key, {})
        target.update(value)
    elif ev.op == "append":
        parent.setdefault(key, []).append(value)
    elif ev.op == "upsert":
        items = parent.setdefault(key, [])
        id_key = _KEY_FOR.get(key, "id")
        for i, item in enumerate(items):
            if item.get(id_key) == value.get(id_key):
                merged = dict(item)
                merged.update(value)
                items[i] = merged
                break
        else:
            items.append(value)
    return state


def reduce_events(initial: dict, events: list[Event | dict]) -> dict:
    state = copy.deepcopy(initial)
    for ev in events:
        apply_event(state, ev)
    return state
