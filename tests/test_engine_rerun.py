"""Blind second opinion (run B) and its comparison with run A: engine/rerun.py, engine/reconcile.py, compare.py."""

import json
import re
import time

import pytest
from fastapi.testclient import TestClient

from prtrail.compare import format_compare, markdown_section
from prtrail.engine.disprove import DisproveResult
from prtrail.engine.fake import (FakeClient, make_sample_repo, output_tool_name, prompt_text, sample_reviewer,
                                 tool_call)
from prtrail.engine.pipeline import initial_state, run_review
from prtrail.engine.reconcile import match_findings, reconcile
from prtrail.engine.rerun import RerunError, check_can_rerun, fail_stale_compares, rerun_estimate, run_rerun
from prtrail.export import export_markdown
from prtrail.models import ReviewState
from prtrail.store import Store

A_TITLE = "Event published before commit"          # what run A's reviewer calls the publish bug
B_TITLE = "Job event sent inside the open transaction"
B_ONLY = "Extraction result is thrown away"


def b_reviewer(*, disprove="real"):
    """Run B: words the publish bug differently and also flags the worker's extract call (medium)."""
    base = sample_reviewer(disprove=disprove)

    def responder(params, n):
        if output_tool_name(params) != "report_step":
            return base(params, n)
        step = prompt_text(params).split("## Step")[-1]
        found = []
        for line in step.splitlines():
            mm = re.match(r"^[> ]\s*\d+ \| (.*)$", line)
            if not mm:
                continue
            code = mm.group(1).strip()
            if "events.publish" in code:
                found.append({"title": B_TITLE, "severity": "high", "area": "reliability", "quote": code,
                              "chain": "a worker can read the job before commit", "disprove_by": "a deferred publish"})
            if "self.extract(doc)" in code:
                found.append({"title": B_ONLY, "severity": "medium", "area": "correctness", "quote": code,
                              "chain": "handle() never uses the text", "disprove_by": "a caller reading it"})
        return tool_call("report_step", {"intent": "Second look.", "narration": "Looked again.", "findings": found,
                                         "carry": ""})
    return responder


def checker(verdict, evidence=("app/workers/extract.py:6",)):
    def responder(params, n):
        assert output_tool_name(params) == "report_verdict"
        return tool_call("report_verdict", {"verdict": verdict, "reason": "Checked the call sites.",
                                            "evidence": list(evidence), "searched": ["app/workers/extract.py"]})
    return responder


@pytest.fixture()
def session(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PRTRAIL_FAKE_LLM", raising=False)
    from prtrail.engine.target import resolve_target

    make_sample_repo(str(tmp_path / "repo"))
    t = resolve_target("--local main..feature", cwd=str(tmp_path / "repo"))
    store = Store(tmp_path / "s.db")
    sid = store.create_session(initial_state(t), "live")
    run_review(t, store.emitter(sid), client=FakeClient(sample_reviewer()), sleep=lambda s: None, seed=3, fast=False)
    yield store, sid
    t.close()
    store.close()


def _rerun(store, sid, *, b=None, check=None, **kw):
    bc = FakeClient(b or b_reviewer())
    cc = FakeClient(check or checker("real"))
    final = run_rerun(store, sid, model="opus", effort="high", client=bc, check_client=cc,
                      sleep=lambda s: None, seed=3, **kw)
    return final, bc, cc


def test_run_b_is_blind_to_run_a(session):
    store, sid = session
    a = store.get_state(sid)
    assert any(f["title"] == A_TITLE for f in a["findings"])
    _, bc, _ = _rerun(store, sid)
    # everything sent except the output tool schemas (whose example title happens to be run A's title here)
    sent = [json.dumps({k: v for k, v in r.items() if k != "tools"}, default=str) for r in bc.requests]
    assert sent, "run B made no model calls"
    # nothing run A wrote reaches any prompt of run B: finding titles, verdict rule, question, narration, goals
    secrets = [f["title"] for f in a["findings"]] + [a["verdict"]["rule"], a["questions"][0]["text"],
                                                       "The async path works but publishes too early."]
    secrets += [g["reason"] for g in a["pr"]["goals"] if g.get("reason")]
    for text in secrets:
        assert text and not any(text in s for s in sent), f"run B saw run A's {text!r}"
    assert all(r.get("model") in ("claude-opus-5-6",) for r in bc.requests)


def test_one_session_two_runs_and_same_steps(session):
    store, sid = session
    a_before = store.get_state(sid)
    final, _, _ = _rerun(store, sid)
    ReviewState.model_validate(final)
    assert len(store.list_sessions()) == 1 and store.list_sessions()[0]["runs"] == 2
    assert store.get_meta(sid)["runs"] == ["A", "B"]
    b = final["other_runs"]["B"]
    assert b["run"]["id"] == "B" and b["run"]["status"] == "done" and b["run"]["model"] == "claude-opus-5-6"
    assert [(s["id"], s["title"]) for s in b["steps"]] == [(s["id"], s["title"]) for s in a_before["steps"]]
    assert b["run"]["manifest"]["same_steps_as_a"] is True
    assert any("same" in n["text"] and "steps as run A" in n["text"] for n in b["narration"])
    assert b["questions"] == []  # run B writes assumptions instead of asking
    # run A, the review you read, is unchanged apart from one narration line
    for key in ("findings", "verdict", "scores", "coverage", "steps", "questions", "cost"):
        assert final[key] == a_before[key], key
    assert final["narration"][-1]["text"].startswith("Second opinion by claude-opus-5-6")


def test_reconcile_groups_and_cross_check_settles(session):
    store, sid = session
    final, _, cc = _rerun(store, sid)
    c = final["compare"]
    assert c["status"] == "done" and c["counts"] == {"both": 1, "only_a": 0, "only_b": 0, "settled": 1}
    both = next(i for i in c["items"] if i["group"] == "both")
    a_f = next(f for f in final["findings"] if f["id"] == both["a"])
    b_f = next(f for f in final["other_runs"]["B"]["findings"] if f["id"] == both["b"])
    assert a_f["title"] == A_TITLE and b_f["title"] == B_TITLE  # matched by file, line and quote, not title
    assert both["confidence"] > max(a_f["confidence"], b_f["confidence"]) - 1e-9
    settled = next(i for i in c["items"] if i["group"] == "settled")
    assert settled["b"] and settled["a"] is None and settled["status"] == "confirmed"
    assert settled["cross_check"]["checked_run"] == "B" and settled["cross_check"]["verdict"] == "real"
    assert settled["cross_check"]["model"] == final["run"]["manifest"]["models"]["deep"]
    # the cross-check ran on run A's model and saw only the claim: no run names, statuses or reasoning
    assert len(cc.requests) == 1 and cc.requests[0]["model"] == final["run"]["manifest"]["models"]["deep"]
    text = prompt_text(cc.requests[0])
    assert B_ONLY in text and "run B" not in text and "Looked again." not in text
    assert c["runs"][0]["id"] == "A" and c["runs"][1]["model"] == "claude-opus-5-6"
    assert c["verdict"]["label"] == "Needs rework"
    assert c["cost"]["usd"] > 0 and c["pid"] is None


def test_disproved_with_code_is_settled_and_without_code_stays_a_disagreement(session):
    store, sid = session
    final, _, _ = _rerun(store, sid, check=checker("not_real"))
    it = next(i for i in final["compare"]["items"] if i["b"] and not i["a"])
    assert it["group"] == "settled" and it["status"] == "demoted" and it["band"] == "low"
    final, _, _ = _rerun(store, sid, check=checker("not_real", evidence=()))
    it = next(i for i in final["compare"]["items"] if i["b"] and not i["a"])
    assert it["group"] == "only_b" and it["status"] == "potential" and "Real disagreement" in it["note"]


def test_failed_cross_check_is_shown_as_open(session):
    store, sid = session

    def broken(params, n):
        raise RuntimeError("boom")
    final, _, _ = _rerun(store, sid, check=broken)
    it = next(i for i in final["compare"]["items"] if i["b"] and not i["a"])
    assert it["group"] == "only_b" and it["cross_check"]["verdict"] == "unchecked"


def test_estimate_says_it_doubles(session):
    store, sid = session
    state = store.get_state(sid)
    est = rerun_estimate(state, model="opus", effort="high", backend="api", budget_usd=5)
    assert "roughly doubles this review's cost" in est["doubles"] and est["usd"][1] > est["usd"][0] >= 0
    assert est["cross_checks"]["max"] >= 2 and est["model"] == "claude-opus-5-6"
    cc = rerun_estimate(state, model="opus", effort="high", backend="claude-code")
    assert "roughly doubles this review's plan usage" in cc["doubles"]


def test_rerun_refuses_replays_and_unfinished_runs(session):
    store, sid = session
    state = store.get_state(sid)
    with pytest.raises(RerunError, match="replayed sample"):
        check_can_rerun(state, "replay")
    running = dict(state, run=dict(state["run"], status="running"))
    with pytest.raises(RerunError, match="still running"):
        check_can_rerun(running, "live")


def test_stale_running_compare_is_marked_failed(session):
    store, sid = session
    store.emitter(sid, run_id="B").emit("set", "compare", {"status": "running", "pid": 999999999}, "")
    assert fail_stale_compares(store) == [sid]
    assert store.get_state(sid)["compare"]["status"] == "failed"


def test_compare_text_and_export(session):
    store, sid = session
    final, _, _ = _rerun(store, sid)
    text = format_compare(final)
    assert "Both found (1)" in text and "Settled by a cross-check (1)" in text and "Reconciled verdict" in text
    assert "\u2014" not in text
    md = export_markdown(final)
    assert "## Second opinion" in md and "Reconciled verdict" in md
    assert markdown_section(store.get_state(sid))
    empty = dict(final, compare=None)
    assert "No second opinion yet" in format_compare(empty) and markdown_section(empty) == []


def test_matching_is_one_to_one_and_needs_the_same_place():
    a = [{"id": "f1", "title": "Missing null check", "file": "x.py", "line": 10, "quote": "v = d['k']"},
         {"id": "f2", "title": "Retry loop is unbounded", "file": "y.py", "line": 4, "quote": "while True:"}]
    b = [{"id": "f1", "title": "Null check missing on lookup", "file": "x.py", "line": 11, "quote": "v = d['k']"},
         {"id": "f2", "title": "Missing null check", "file": "z.py", "line": 10, "quote": "w = e['k']"}]
    pairs, only_a, only_b = match_findings(a, b)
    assert [(x["id"], y["id"]) for x, y in pairs] == [("f1", "f1")]
    assert [f["id"] for f in only_a] == ["f2"] and [f["id"] for f in only_b] == ["f2"]


def test_low_severity_and_own_check_drops_need_no_cross_check():
    def st(findings, model):
        return {"findings": findings, "coverage": {"logic_lines_done": 10, "logic_lines_total": 10},
                "run": {"model": model, "manifest": {"models": {"deep": model}}}, "questions": []}
    a = st([{"id": "f1", "title": "Typo in log text", "severity": "low", "status": "potential", "file": "a.py",
             "line": 3, "quote": "log('recieved')", "confidence": 0.6, "band": "medium"},
            {"id": "f2", "title": "Unbounded retry loop", "severity": "medium", "status": "confirmed", "file": "b.py",
             "line": 9, "quote": "while True: retry()", "confidence": 0.85, "band": "high"}], "m-a")
    b = st([{"id": "f1", "title": "Unbounded retry loop", "severity": "medium", "status": "demoted", "file": "b.py",
             "line": 9, "quote": "while True: retry()", "demoted_reason": "Disproved: max_retries=3 stops it"}], "m-b")
    calls = []
    out = reconcile(a, b, lambda f, run: calls.append(f["id"]))
    assert calls == []
    by = {i["a"]: i for i in out["items"]}
    assert "Low severity" in by["f1"]["note"]
    assert by["f2"]["group"] == "only_a" and "own check dropped it" in by["f2"]["note"]
    assert by["f2"]["status"] == "potential" and by["f2"]["cross_check"]["model"] == "m-b"
    assert out["verdict"]["label"] == "Merge"  # no confirmed medium left after the disagreement


def test_reconciled_verdict_names_findings_by_the_numbers_the_reader_sees():
    from prtrail.engine.reconcile import reconciled_findings
    a = {"findings": [{"id": "f3", "n": 1, "title": "No idempotency"}, {"id": "f2", "n": 2, "title": "Publish early"}]}
    b = {"findings": [{"id": "f9", "n": 4, "title": "Own finding"}]}
    items = [{"a": "f2", "b": None, "title": "Publish early", "severity": "high", "status": "potential",
              "confidence": 0.8, "band": "high", "file": "x.py", "line": 1},
             {"a": "f3", "b": "f1", "title": "No idempotency", "severity": "high", "status": "confirmed",
              "confidence": 0.9, "band": "high", "file": "y.py", "line": 2},
             {"a": None, "b": "f9", "title": "Own finding", "severity": "medium", "status": "potential",
              "confidence": 0.6, "band": "medium", "file": "z.py", "line": 3}]
    out = reconciled_findings(a, b, items)
    assert [f["n"] for f in out] == [2, 1, "4 of run B"]


def test_server_estimate_and_start(session, monkeypatch, tmp_path):
    from prtrail.server import create_app

    store, sid = session

    class Hooks:
        def backend_problem(self, backend):
            return None

        def rerun(self, store, session_id, **kw):
            return run_rerun(store, session_id, client=FakeClient(b_reviewer()),
                             check_client=FakeClient(checker("real")), sleep=lambda s: None, seed=3, **kw)

    app = create_app(store, engine_factory=Hooks, web_dir=tmp_path / "noweb")
    with TestClient(app) as client:
        plan = client.get(f"/api/sessions/{sid}/rerun?model=opus&effort=high").json()
        assert plan["can_run"] is True and plan["defaults"]["model"] == "claude-opus-5-6"
        assert "roughly doubles" in plan["estimate"]["doubles"] and "record" not in plan
        assert client.get(f"/api/sessions/{sid}/rerun?effort=huge").status_code == 422
        r = client.post(f"/api/sessions/{sid}/rerun", json={"model": "opus", "effort": "high"})
        assert r.status_code == 200 and r.json()["started"] is True
        deadline = time.time() + 30
        while time.time() < deadline and (store.get_state(sid).get("compare") or {}).get("status") != "done":
            time.sleep(0.05)
        assert store.get_state(sid)["compare"]["status"] == "done"
        assert "## Second opinion" in client.get(f"/api/sessions/{sid}/export").text
    no_engine = create_app(store, web_dir=tmp_path / "noweb")
    with TestClient(no_engine) as client:
        plan = client.get(f"/api/sessions/{sid}/rerun").json()
        assert plan["can_run"] is False and "No model is available" in plan["problem"]
        assert client.post(f"/api/sessions/{sid}/rerun", json={}).status_code == 409


def test_two_processes_writing_one_session_do_not_clash(tmp_path):
    # `prtrail rerun` in a terminal while `prtrail open` serves the same database
    one = Store(tmp_path / "x.db")
    sid = one.create_session({"id": "s", "pr": {"repo": "o/r", "title": "t"}}, "live")
    one.emitter(sid).emit("merge", "run", {"phase": "fetch"}, "")
    two = Store(tmp_path / "x.db")
    two.emitter(sid, run_id="B").emit("set", "compare", {"status": "running"}, "")
    one.emitter(sid).emit("merge", "run", {"phase": "triage"}, "")
    state = one.get_state(sid)
    assert state["compare"]["status"] == "running" and state["run"]["phase"] == "triage"
    assert [e["seq"] for e in one.events_after(sid)] == [1, 2, 3]


def test_server_plan_offers_codex_only_when_installed(session, fake_codex, monkeypatch, tmp_path):
    from prtrail.server import create_app

    store, sid = session

    class Hooks:
        def backend_problem(self, backend):
            return None

        def rerun(self, store, session_id, **kw):  # pragma: no cover - not started here
            raise AssertionError

    app = create_app(store, engine_factory=Hooks, web_dir=tmp_path / "noweb")
    with TestClient(app) as client:
        plan = client.get(f"/api/sessions/{sid}/rerun").json()
        assert plan["backends"] == ["api", "claude-code", "codex"]
        assert plan["defaults"]["model"] == "claude-opus-5-6"           # the default is unchanged
        assert plan["default_model_by_backend"]["codex"] == "gpt-6.2-sol"
        assert "gpt-6.2-sol" not in plan["models"] and "--backend codex" in plan["hint"]
        # switching to Codex with a Claude model still in the form prices the Codex default
        plan = client.get(f"/api/sessions/{sid}/rerun?backend=codex&model=claude-opus-5-6").json()
        assert plan["estimate"]["model"] == "gpt-6.2-sol" and plan["estimate"]["backend"] == "codex"
        assert plan["models"][0] == "gpt-6.2-sol" and plan["hint"] == ""
        monkeypatch.setenv("PRTRAIL_CODEX_BIN", "/nowhere/codex")
        plan = client.get(f"/api/sessions/{sid}/rerun").json()
        assert plan["backends"] == ["api", "claude-code"] and plan["hint"] == ""
