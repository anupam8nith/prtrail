"""Re-review of new commits and resuming a paused review, with the scripted fakes (no model)."""

import os
import re
import subprocess

import pytest

from prtrail.emitter import ListEmitter
from prtrail.engine import rereview as RR
from prtrail.engine.diff import load_diff
from prtrail.engine.fake import (FakeClient, FakeRateLimit, last_user_has_tool_result, make_sample_repo,
                                 output_tool_name, prompt_text, sample_reviewer, tool_call)
from prtrail.engine.pipeline import initial_state, resume_problem, resume_review, run_review
from prtrail.engine.target import resolve_target
from prtrail.models import ReviewState, reduce_events

MARKERS = {
    'events.publish("job.created"': ("Event published before commit", "app/services/jobs.py"),
    "self.extract(doc)": ("Extraction result is dropped", "app/workers/extract.py"),
    "return x * 2": ("Orphan doubles its input", "app/unused.py"),
    "eval(payload)": ("Payload is run with eval", "app/services/jobs.py"),
}


def marker_reviewer(log: list):
    """sample_reviewer, but a step reports one finding per marker line it shows, with its own title."""
    base = sample_reviewer()

    def responder(params, n):
        name = output_tool_name(params)
        text = prompt_text(params)
        log.append((name, text))
        if name != "report_step":
            return base(params, n)
        step = text.split("## Step")[-1]
        m = re.search(r"Code at the head commit, (\S+) lines (\d+) to (\d+)", step)
        if m and not last_user_has_tool_result(params):
            return tool_call("read_file", {"path": m.group(1), "start": int(m.group(2)), "end": int(m.group(3))})
        findings = []
        for line in step.splitlines():
            mm = re.match(r"^[> ]\s*\d+ \| (.*)$", line)
            if not mm:
                continue
            for marker, (title, _) in MARKERS.items():
                if marker in mm.group(1):
                    findings.append({"title": title, "severity": "high", "area": "correctness",
                                     "quote": mm.group(1).strip(), "chain": f"{title}, so a real request goes wrong",
                                     "disprove_by": "a guard elsewhere", "better_way": "Fix it."})
        return tool_call("report_step", {"intent": "Does its part.", "narration": "Checked the step.",
                                         "findings": findings, "question": None})
    return responder


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="T",
               GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


NEW_JOBS = ('from app import events\nfrom app.db import db\n\n\ndef create_job(doc):\n'
            '    with db.transaction():\n        job = {"id": 1, "doc": doc}\n'
            '        outbox.add("job.created", job["id"])\n    return job\n\n\n'
            'def parse(payload):\n    return eval(payload)\n')
NEW_EXTRACT = ('class ExtractionWorker:\n    topic = "job.created"\n\n    def handle(self, event):\n'
               '        doc = self.load(event)\n        print(event)\n        self.extract(doc)\n        return doc\n\n'
               '    def load(self, event):\n        return event\n\n'
               '    def extract(self, doc):\n        return len(str(doc))\n')


def push_commit(repo, files: dict, msg="Address review"):
    _git(repo, "checkout", "-q", "feature")
    for rel, text in files.items():
        p = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", msg)
    _git(repo, "checkout", "-q", "main")


@pytest.fixture()
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    path = str(tmp_path / "repo")
    make_sample_repo(path)
    return path


def _review(target, client, **kw):
    em = ListEmitter()
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("seed", 3)
    final = run_review(target, em, client=client, **kw)
    return em, final, ReviewState.model_validate(reduce_events(initial_state(target), em.events))


def first_review(repo):
    t = resolve_target("--local main..feature", cwd=repo)
    try:
        _, final, rs = _review(t, FakeClient(marker_reviewer([])), fast=False)
    finally:
        t.close()
    return final, rs


def test_restrict_and_map_lines(repo):
    old = _git(repo, "rev-parse", "feature")
    push_commit(repo, {"app/services/jobs.py": NEW_JOBS})
    new = _git(repo, "rev-parse", "feature")
    base = _git(repo, "rev-parse", "main")
    direct = RR.load_direct_diff(repo, old, new)
    only = RR.restrict_to_new(load_diff(repo, base, new), direct)
    assert [d.path for d in only] == ["app/services/jobs.py"]
    jobs = only[0]
    # the replaced publish line and the new parse() function, not the rest of the PR's lines in the file
    assert 8 in jobs.added_lines and 13 in jobs.added_lines and 6 not in jobs.added_lines
    d = RR.direct_for(direct, "app/services/jobs.py")
    assert RR.map_line(d, 9) == 9 and RR.map_line(d, 8) == 8
    assert RR.touches_change({"file": "app/services/jobs.py", "line": 13}, RR.changed_lines(direct))
    assert not RR.touches_change({"file": "app/services/jobs.py", "line": 6}, RR.changed_lines(direct))
    assert RR.touches_change({"file": "app/services/jobs.py", "line": 6,
                              "chain": "Broken by the change at app/services/jobs.py:8: the outbox needs a commit"},
                             RR.changed_lines(direct))


def test_incremental_review_fixed_open_new(repo):
    prev, rs1 = first_review(repo)
    titles = {f.title: f for f in rs1.findings if f.status == "confirmed"}
    assert set(titles) == {"Event published before commit", "Extraction result is dropped", "Orphan doubles its input"}
    orphan = next(f for f in prev["findings"] if f["title"] == "Orphan doubles its input")
    orphan["feedback"] = {"label": "trade-off", "note": "kept on purpose", "at": "2026-12-24T10:00:00Z"}
    prev["id"] = "sample-local-1"
    push_commit(repo, {"app/services/jobs.py": NEW_JOBS, "app/workers/extract.py": NEW_EXTRACT})

    t = resolve_target("--local main..feature", cwd=repo)
    log: list = []
    try:
        em, final, rs = _review(t, FakeClient(marker_reviewer(log)), fast=False, previous_state=prev)
    finally:
        t.close()
    assert rs.run.status == "done"
    assert rs.previous_session == "sample-local-1"
    by_title = {}
    for f in rs.findings:
        by_title.setdefault(f.title, []).append(f)
    # fixed: the publish line was replaced, a fix check confirmed it
    pub = by_title["Event published before commit"][0]
    assert pub.carried == "fixed" and pub.status == "demoted" and pub.demoted_reason.startswith("Fixed in the new commits")
    # still open: extract() changed around it (fix check said open), orphan untouched (no call), feedback kept
    ext = [f for f in by_title["Extraction result is dropped"] if f.carried]
    assert len(ext) == 1 and ext[0].carried == "moved" and ext[0].status == "confirmed" and ext[0].line == 7
    orph = by_title["Orphan doubles its input"][0]
    assert orph.carried == "open" and orph.status == "confirmed" and orph.feedback and orph.feedback.label == "trade-off"
    # new: eval on a changed line, verified by the disprove step
    ev = by_title["Payload is run with eval"][0]
    assert ev.carried == "" and ev.status == "confirmed" and ev.line == 13
    # the walk re-flagged extract() on a line the new commits did not change: not shown
    again = [f for f in by_title["Extraction result is dropped"] if not f.carried]
    assert again and all(f.status == "demoted" and "did not change" in f.demoted_reason for f in again)
    assert rs.rereview.fixed == 1 and rs.rereview.still_open == 2 and rs.rereview.new == 1 and rs.rereview.moved == 1
    assert rs.rereview.commits == 1 and rs.rereview.previous_head_sha == rs1.pr.head_sha
    # only the changed code was walked: one fix check per finding whose code changed, none for the orphan
    fix_checks = [txt for name, txt in log if name == "report_fix_check"]
    assert len(fix_checks) == 2 and not any("Orphan" in txt for txt in fix_checks)
    walked = {s.file for s in rs.steps}
    assert walked == {"app/services/jobs.py", "app/workers/extract.py"}
    assert not any(name in ("report_whole_picture", "report_story", "report_checks") for name, _ in log)
    # coverage counts the new commits' changed logic lines only
    assert 0 < rs.coverage.logic_lines_total < rs1.coverage.logic_lines_total
    assert rs.coverage.logic_lines_done == rs.coverage.logic_lines_total
    # verdict from still open plus new; story and goals kept from the earlier review
    assert rs.verdict.label == "Needs rework"
    assert rs.story.headline == rs1.story.headline and [g.status for g in rs.pr.goals] == [g.status for g in rs1.pr.goals]
    assert "re-review" in " ".join(n.text for n in rs.narration).lower()


def test_no_new_finding_on_unchanged_lines(repo):
    prev, _ = first_review(repo)
    # the new commit only touches a comment in handle(); every marker line in the walked step is unchanged
    push_commit(repo, {"app/workers/extract.py": NEW_EXTRACT.replace("        print(event)\n", "        # load first\n")})
    t = resolve_target("--local main..feature", cwd=repo)
    try:
        _, _, rs = _review(t, FakeClient(marker_reviewer([])), fast=False, previous_state=prev)
    finally:
        t.close()
    new = [f for f in rs.findings if not f.carried]
    assert new and all(f.status == "demoted" for f in new)
    assert rs.rereview.new == 0 and rs.rereview.fixed == 0 and rs.rereview.still_open == 3


def test_find_previous_matches_same_branch(repo):
    from prtrail.store import Store

    store = Store(":memory:")
    prev, _ = first_review(repo)
    sid = store.create_session(prev, "live")
    t = resolve_target("--local main..feature", cwd=repo, make_worktree=False)
    found = RR.find_previous(store, t.pr.model_dump())
    assert found and found["id"] == sid
    other = dict(prev, pr=dict(prev["pr"], head_ref="other"))
    assert RR.review_key(other["pr"]) != RR.review_key(prev["pr"])
    assert RR.review_key({"repo": "a/b", "number": None, "head_ref": "HEAD"}) is None


# --------------------------------------------------------------------------
# Resume
# --------------------------------------------------------------------------

class StopAfter:
    """Wraps a responder: after ``n`` walk calls every request is rate limited until ``open`` is set."""

    def __init__(self, inner, n):
        self.inner, self.n, self.walk_calls, self.blocked = inner, n, 0, True
        self.names: list[str] = []

    def __call__(self, params, n):
        name = output_tool_name(params)
        self.names.append(name)
        if name == "report_step" and not last_user_has_tool_result(params):
            self.walk_calls += 1
            if self.blocked and self.walk_calls > self.n:
                return FakeRateLimit()
        return self.inner(params, n)


def test_resume_after_usage_limit_keeps_steps_and_answers(repo):
    t = resolve_target("--local main..feature", cwd=repo)
    stopper = StopAfter(marker_reviewer([]), 2)
    em = ListEmitter()
    try:
        run_review(t, em, client=FakeClient(stopper), fast=False, sleep=lambda s: None, seed=1, budget_usd=5.0)
    finally:
        pass
    paused = reduce_events(initial_state(t), em.events)
    assert paused["run"]["status"] == "paused" and paused["run"]["stopped"] == "limit"
    assert "prtrail resume" in paused["run"]["message"]
    done_steps = [s for s in paused["steps"] if s.get("narration") and not s.get("error")]
    assert len(done_steps) == 2
    spent = paused["cost"]["usd"]
    assert spent > 0
    # the user answers a question while it is paused
    paused["questions"] = [{"id": "q1", "text": "Is the orphan used?", "why": "", "affects": [], "options": ["No"],
                            "assumption": "", "status": "answered", "answer": "No", "answered_by": "you",
                            "effects": {}}]
    assert resume_problem(paused) is None
    assert "budget" in resume_problem(paused, budget_usd=spent / 2)

    names: list = []
    log_client = FakeClient(lambda p, n: (names.append((output_tool_name(p), prompt_text(p))),
                                          marker_reviewer([])(p, n))[1])
    em2 = ListEmitter()
    final = resume_review(paused, em2, client=log_client, target=t, sleep=lambda s: None)
    t.close()
    rs = ReviewState.model_validate(final)
    assert rs.run.status == "done" and rs.run.stopped == ""
    # finished steps were not walked again: each step's code was sent to the walk at most once in total
    walked_again = [txt for name, txt in names if name == "report_step" and "## Step" in txt]
    titles_again = {re.search(r"## Step \d+ of \d+: (.+)", txt).group(1) for txt in walked_again}
    assert not titles_again & {s["title"] for s in done_steps}
    assert len(titles_again) == len(rs.steps) - 2
    # the answer is kept and reaches the walk as context; the cost includes what the first part spent
    assert rs.questions[0].answer == "No" and rs.questions[0].status == "answered"
    assert any("Is the orphan used?" in txt for name, txt in names if name == "report_step")
    assert rs.cost.usd > spent
    assert rs.coverage.logic_lines_done == rs.coverage.logic_lines_total
    assert any("Resuming" in n.text for n in rs.narration)
    assert rs.verdict.label == "Needs rework"


def test_resume_walks_failed_steps_again(repo):
    t = resolve_target("--local main..feature", cwd=repo)
    try:
        _, final, rs = _review(t, FakeClient(marker_reviewer([])), fast=False)
        state = dict(final)
        failed = state["steps"][0]
        failed.update(narration="Could not review this step: boom", error="boom", status="draft")
        state["run"] = dict(state["run"], status="failed", phase="failed")
        names: list = []
        client = FakeClient(lambda p, n: (names.append(output_tool_name(p)), marker_reviewer([])(p, n))[1])
        out = resume_review(state, ListEmitter(), client=client, target=t, sleep=lambda s: None)
    finally:
        t.close()
    assert names.count("report_step") >= 1
    first = next(s for s in out["steps"] if s["id"] == failed["id"])
    assert not first.get("error") and first["narration"] == "Checked the step."
    # model phases that finished before are skipped on resume
    assert "report_story" not in names and "report_whole_picture" not in names


def test_budget_counts_earlier_spend(repo):
    t = resolve_target("--local main..feature", cwd=repo)
    try:
        _, final, _ = _review(t, FakeClient(marker_reviewer([])), fast=False)
        state = dict(final)
        state["steps"] = [dict(s, narration="", status="draft") for s in state["steps"]]
        state["run"] = dict(state["run"], status="paused", phase="paused", phases_done=[])
        state["cost"] = dict(state["cost"], usd=4.99)
        out = resume_review(state, ListEmitter(), client=FakeClient(marker_reviewer([])), target=t,
                            sleep=lambda s: None, budget_usd=5.0)
    finally:
        t.close()
    assert "Budget" in out["run"]["message"] and out["run"]["stopped"] == "budget"
    assert out["cost"]["usd"] >= 4.99
