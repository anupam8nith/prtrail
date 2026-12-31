"""End-to-end ``run_review`` with a scripted fake client, plus target, rebut and ask."""

import pytest

from prtrail.emitter import ListEmitter
from prtrail.engine.fake import FakeClient, make_sample_repo, sample_reviewer, text_reply
from prtrail.engine.pipeline import engine_ask, engine_rebut, initial_state, run_review
from prtrail.engine.target import extract_goals, resolve_target
from prtrail.models import ReviewState, reduce_events


@pytest.fixture()
def target(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    make_sample_repo(str(tmp_path / "repo"))
    t = resolve_target("--local main..feature", cwd=str(tmp_path / "repo"))
    yield t
    t.close()


def _run(target, client, **kw):
    em = ListEmitter()
    kw.setdefault("sleep", lambda s: None)
    kw.setdefault("seed", 7)
    final = run_review(target, em, client=client, **kw)
    state = reduce_events(initial_state(target), em.events)
    return em, final, ReviewState.model_validate(state)


def test_resolve_local_target_and_goals(target):
    assert target.pr.number is None and target.pr.title == "Process documents asynchronously"
    assert [g.text for g in target.pr.goals] == ["uploads return at once with a job id",
                                                "a worker extracts text in the background"]
    assert target.worktree_path and target.base_sha != target.head_sha
    goals = extract_goals("Fix login", "## Summary\n- Add retry to token refresh\n- Tests: added\n\nCloses #3",
                          [{"number": 3, "title": "Login fails after an hour"}])
    assert [g.text for g in goals] == ["Add retry to token refresh", "Login fails after an hour (issue #3)"]
    assert [g.text for g in extract_goals("Bump deps", "")] == ["Bump deps"]


def test_full_review_end_to_end(target):
    client = FakeClient(sample_reviewer(rate_limit_on=(2,)))
    em, final, rs = _run(target, client, fast=False, budget_usd=5.0)
    # the final reduced state is a valid ReviewState and matches the engine's own mirror
    assert ReviewState.model_validate(final).verdict.label == rs.verdict.label
    assert rs.run.status == "done" and rs.run.phase == "done" and rs.run.mode == "full"
    assert rs.run.manifest["rubric"] == "v1" and rs.run.manifest["head_sha"] == target.head_sha
    # entrypoints, flow and steps in call order
    assert [e.label for e in rs.entrypoints][0] == "POST /v1/documents"
    assert rs.entrypoints[0].shape_source == "pydantic model DocumentIn"
    titles = [s.title for s in rs.steps]
    assert titles[:2] == ["create_document()", "create_job()"]
    assert "orphan()" in titles
    assert all(s.status == "checked" for s in rs.steps)
    assert any(n.kind == "data" for n in rs.flow.nodes) and any(e.inferred for e in rs.flow.edges)
    # one finding, verified, anchored to the real line, pinned to its node
    shown = [f for f in rs.findings if f.status in ("confirmed", "potential")]
    assert len(shown) == 1
    f = shown[0]
    assert f.status == "confirmed" and f.file == "app/services/jobs.py" and f.line == 8 and f.anchored
    assert f.n == 1 and f.band == "high" and any("disprove" in c for c in f.checks_passed)
    assert any(f.id in n.finding_ids for n in rs.flow.nodes)
    step = next(s for s in rs.steps if s.title == "create_job()")
    assert [b.kind for b in step.boxes] == ["intent", "finding", "better_way", "unknown", "evidence"]
    # question parked, verdict provisional on it
    assert [q.id for q in rs.questions] == ["q1"] and rs.questions[0].affects == [f.id]
    assert rs.verdict.label == "Needs rework" and rs.verdict.provisional and rs.verdict.waiting_on == ["q1"]
    # coverage from the tool log: every changed logic line was loaded by a finished step
    assert rs.coverage.logic_lines_total > 0
    assert rs.coverage.logic_lines_done == rs.coverage.logic_lines_total
    kinds = {r.kind: r for r in rs.coverage.rows}
    assert kinds["Tests"].lines_done == kinds["Tests"].lines_total > 0
    assert "Config and data" in kinds
    # scores: capped by the confirmed high; a "no" without evidence is not counted
    impl = rs.scores.implementation
    assert impl.value is not None and impl.value <= 60 and impl.cap == 60
    assert next(c for c in impl.checks if c.id == "retries_safe").passed is None
    assert rs.scores.simplicity.value is not None
    # goals judged, story written, costs recorded per phase
    assert [g.status for g in rs.pr.goals] == ["achieved", "partly"]
    assert rs.story.headline == "Uploads no longer wait for extraction"
    phases = {p.phase for p in rs.cost.by_phase}
    assert {"walk", "disprove", "whole_picture", "story", "checks"} <= phases and rs.cost.usd > 0
    # the rate limit was shown and then cleared
    msgs = [e.value.get("message") for e in em.events if e.path == "run" and "message" in e.value]
    assert any(m and m.startswith("Rate limited by provider, retrying in") for m in msgs)
    assert rs.run.message == ""
    # read-only tool calls went through the tool log, caching markers are on every request
    req = client.requests[0]
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert req["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    assert req["model"] == "claude-sonnet-5-6" and req["output_config"] == {"effort": "medium"}
    assert req["thinking"]["type"] == "adaptive" and req["tool_choice"] == {"type": "auto"}
    disprove_reqs = [r for r in client.requests if r["tools"][-1]["name"] == "report_verdict"]
    assert disprove_reqs and all("Process documents" not in str(r["messages"][0]) for r in disprove_reqs)


def test_disproved_finding_is_demoted_and_verdict_is_merge(target):
    _, _, rs = _run(target, FakeClient(sample_reviewer(disprove="not_real")), fast=False)
    f = rs.findings[0]
    assert f.status == "demoted" and f.demoted_reason.startswith("Disproved")
    assert rs.verdict.label == "Merge"


def test_budget_stop_reports_cant_judge(target):
    client = FakeClient(sample_reviewer())
    _, _, rs = _run(target, client, fast=False, budget_usd=0.004)
    assert rs.run.status == "done" and "Budget" in rs.run.message
    assert rs.coverage.logic_lines_done < rs.coverage.logic_lines_total
    assert rs.coverage.gaps and any("Budget" in g.reason for g in rs.coverage.gaps)
    assert rs.verdict.label == "Can't judge"


def test_fast_path_single_pass(target):
    client = FakeClient(sample_reviewer())
    _, _, rs = _run(target, client, fast=True)
    assert rs.run.mode == "fast"
    walk = [r for r in client.requests if r["tools"][-1]["name"] in ("report_review", "report_step")]
    assert len(walk) == 1 and walk[0]["tools"][-1]["name"] == "report_review"
    assert rs.coverage.logic_lines_done == rs.coverage.logic_lines_total
    assert rs.verdict.label == "Merge"


def test_model_that_never_reports_leaves_gaps(target):
    _, _, rs = _run(target, FakeClient(lambda p, n: text_reply("I think it is fine.")), fast=False)
    assert all(s.status == "draft" for s in rs.steps)
    assert rs.coverage.logic_lines_done == 0 and rs.verdict.label == "Can't judge"


def test_rebut_and_ask(target):
    client = FakeClient(sample_reviewer())
    _, final, rs = _run(target, client, fast=False)
    fid = next(f.id for f in rs.findings if f.status == "confirmed")
    em = ListEmitter()
    kept = engine_rebut(final, fid, "Retries are fine here", FakeClient(sample_reviewer()), emitter=em)
    assert kept["finding"]["status"] == "disputed" and kept["finding"]["disputed_reason"] == "Retries are fine here"
    assert kept["verdict"]["label"] == "Merge after fixes"
    assert [e.path for e in em.events] == ["findings", "verdict", "cost"]
    dropped = engine_rebut(final, fid, "publish is deferred until commit by events", FakeClient(sample_reviewer()))
    assert dropped["finding"]["status"] == "demoted" and dropped["verdict"]["label"] == "Merge"
    ans = engine_ask(final, "Why is publish flagged?", "s2", FakeClient(sample_reviewer()))
    assert "transaction" in ans["answer"] and ans["model"] == "claude-sonnet-5-6" and ans["usd"] > 0


def test_resume_keeps_finished_steps(target):
    client = FakeClient(sample_reviewer())
    _, final, rs = _run(target, client, fast=False)
    n_first = len(client.requests)
    client2 = FakeClient(sample_reviewer())
    _, _, rs2 = _run(target, client2, fast=False, resume_state=final)
    walk2 = [r for r in client2.requests if r["tools"][-1]["name"] == "report_step"]
    assert not walk2 and len(client2.requests) < n_first
    assert rs2.coverage.logic_lines_done == rs2.coverage.logic_lines_total
    assert rs2.verdict.label == rs.verdict.label


def test_acme_fixture_full_run_with_fake_reviewer(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from pathlib import Path

    path = "/tmp/acme-docs-api"
    maker = Path(__file__).resolve().parents[1] / "examples" / "make_acme_repo.py"
    if not os.path.isdir(path):
        if not maker.exists():
            pytest.skip("acme fixture generator not present")
        subprocess.run([sys.executable, str(maker), path], check=True, capture_output=True)
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    t = resolve_target("--local main..feature/async-extraction", cwd=path)
    try:
        client = FakeClient(sample_reviewer(flag='events.publish("job.created"'))
        _, _, rs = _run(t, client)
    finally:
        t.close()
    assert "POST /documents" in [e.label for e in rs.entrypoints]
    lane = [s.file for s in rs.steps if s.entrypoint_id == "ep-post-documents"]
    assert lane.index("services/jobs.py") < lane.index("workers/extract.py")
    f = next(x for x in rs.findings if x.status == "confirmed")
    assert (f.file, f.line) == ("services/jobs.py", 58)
    assert rs.coverage.logic_lines_done == rs.coverage.logic_lines_total
    kinds = {fl.path: fl.kind for fl in rs.files}
    assert kinds["api_client/generated.py"] == "generated" and kinds["poetry.lock"] == "lockfile"
    assert kinds["migrations/0042_jobs.py"] == "migration" and kinds["locales/en.json"] == "config"
    assert rs.verdict.label == "Needs rework"


def test_clean_text_removes_dashes():
    from prtrail.engine.pipeline import clean_text
    assert clean_text("a \u2014 b\u2013c") == "a, b-c"
