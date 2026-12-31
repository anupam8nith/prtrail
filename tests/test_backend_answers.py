"""Answering a review question: options map to effects, findings and the verdict follow."""

import time

import pytest
from fastapi.testclient import TestClient

from prtrail.replay import load_fixture, play
from prtrail.server import AnswerBody, apply_answer, create_app, match_option
from prtrail.store import Store

Q1 = "q1"


@pytest.fixture()
def demo(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    store = Store()
    fx = load_fixture("acme_docs_api_412")
    sid = store.create_session(fx["initial"], "replay")
    play(store, sid, fx, instant=True)
    yield store, sid
    store.close()


def _f(state, fid):
    return next(f for f in state["findings"] if f["id"] == fid)


def test_fixture_question_carries_effects(demo):
    store, sid = demo
    q = store.get_state(sid)["questions"][0]
    assert set(q["effects"]) == {"Yes, retry", "No, fail once", "Don't know"}
    assert q["effects"]["No, fail once"]["f2"]["severity"] == "medium"
    v = store.get_state(sid)["verdict"]
    assert v["label"] == "Needs rework" and v["provisional"] and v["waiting_on"] == [Q1]


@pytest.mark.parametrize("answer,severity,label,impl_cap", [
    ("No, fail once", "medium", "Merge after fixes", None),
    ("no, a failed document fails once", "medium", "Merge after fixes", None),
    ("Yes, retry", "high", "Needs rework", 60),
    ("YES", "high", "Needs rework", 60),
    ("Don't know", "high", "Needs rework", 60),
    ("not sure", "high", "Needs rework", 60),
])
def test_each_option_sets_severity_and_verdict(demo, answer, severity, label, impl_cap):
    store, sid = demo
    before = store.get_state(sid)
    res = apply_answer(store, sid, Q1, AnswerBody(answer=answer))
    state = store.get_state(sid)
    assert _f(state, "f2")["severity"] == severity
    v = state["verdict"]
    assert res["verdict"]["label"] == v["label"] == label
    assert v["provisional"] is False and v["waiting_on"] == []
    assert state["scores"]["implementation"]["cap"] == impl_cap
    box = next(b for s in state["steps"] for b in s["boxes"] if b.get("finding_id") == "f2" and b["kind"] == "finding")
    assert box["severity"] == severity and severity in box["title"]
    if label == before["verdict"]["label"]:
        # nothing about the outcome changed: same rule text and history, only finality added
        assert v["rule"] == before["verdict"]["rule"]
        assert v["previous"] == before["verdict"]["previous"]
        assert v["change_reason"].startswith(before["verdict"]["change_reason"])
        assert "now final" in v["change_reason"]
    else:
        assert v["previous"] == "Needs rework"
        assert "Finding 2 moved from high to medium" in v["change_reason"]
        assert "No confirmed high" in v["rule"] or "no confirmed high" in v["rule"]


def test_no_spurious_verdict_event(demo):
    store, sid = demo
    apply_answer(store, sid, Q1, AnswerBody(answer="Yes, retry"))
    v1 = store.get_state(sid)["verdict"]
    seq = store.last_seq(sid)
    # answering the same way again changes nothing: no finding or verdict event
    apply_answer(store, sid, Q1, AnswerBody(answer="Yes, retry"))
    import json
    paths = [json.loads(n.data)["event"]["path"] for n in store.history_after(sid, seq)]
    assert "verdict" not in paths and "findings" not in paths
    assert store.get_state(sid)["verdict"] == v1


def test_changing_the_answer_goes_back(demo):
    store, sid = demo
    apply_answer(store, sid, Q1, AnswerBody(answer="No, fail once"))
    assert store.get_state(sid)["verdict"]["label"] == "Merge after fixes"
    apply_answer(store, sid, Q1, AnswerBody(answer="Yes, retry"))
    state = store.get_state(sid)
    assert _f(state, "f2")["severity"] == "high"
    assert state["verdict"]["label"] == "Needs rework" and state["verdict"]["previous"] == "Merge after fixes"
    assert state["scores"]["implementation"]["cap"] == 60


def test_unmatched_free_text_keeps_the_assumption(demo):
    store, sid = demo
    before = store.get_state(sid)
    apply_answer(store, sid, Q1, AnswerBody(answer="It depends on the customer"))
    state = store.get_state(sid)
    assert _f(state, "f2") == _f(before, "f2")
    assert state["verdict"]["rule"] == before["verdict"]["rule"]
    assert state["verdict"]["provisional"] is False
    assert any("did not match" in n["text"] and "assumption stands" in n["text"] for n in state["narration"])


def test_skip_keeps_rule_and_says_why(demo):
    store, sid = demo
    before = store.get_state(sid)
    apply_answer(store, sid, Q1, AnswerBody(skip=True))
    v = store.get_state(sid)["verdict"]
    assert v["label"] == "Needs rework" and v["rule"] == before["verdict"]["rule"]
    assert "skipped" in v["change_reason"] and v["provisional"] is False


def test_match_option():
    q = {"options": ["Yes, retry", "No, fail once", "Don't know"]}
    assert match_option(q, "yes, RETRY!") == "Yes, retry"
    assert match_option(q, "Nope") == "No, fail once"
    assert match_option(q, "I don\u2019t know") is None
    assert match_option(q, "dont know") == "Don't know"
    assert match_option(q, "maybe") is None
    assert match_option({"options": []}, "yes") is None


def test_http_answer_with_live_engine_hook(tmp_path, monkeypatch):
    """A live session with an engine re-checks through the hook; a failing hook falls back to effects."""
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    store = Store()
    fx = load_fixture("acme_docs_api_412")
    sid = store.create_session(fx["initial"], "live")
    play(store, sid, fx, instant=True)

    calls = []

    class Hooks:
        def answer(self, state, qid, answer, option, emitter=None):
            calls.append((qid, answer, option))
            return {"changes": {"f2": {"severity": "low", "assumption": "Model says rare.", "note": "checked"}}}

    app = create_app(store, engine_factory=Hooks, web_dir=tmp_path / "noweb")
    with TestClient(app) as client:
        r = client.post(f"/api/sessions/{sid}/questions/q1", json={"answer": "No, fail once"})
        assert r.status_code == 200 and r.json()["rechecking"] is True
        deadline = time.time() + 5
        while time.time() < deadline and store.get_state(sid)["verdict"]["label"] != "Merge after fixes":
            time.sleep(0.05)
    state = store.get_state(sid)
    assert calls == [("q1", "No, fail once", "No, fail once")]
    assert _f(state, "f2")["severity"] == "low"
    assert state["verdict"]["label"] == "Merge after fixes" and not state["verdict"]["provisional"]
    store.close()

    class Broken:
        def answer(self, *a, **k):
            raise RuntimeError("provider down")

    store = Store()
    sid = store.create_session(fx["initial"], "live")
    play(store, sid, fx, instant=True)
    app = create_app(store, engine_factory=Broken, web_dir=tmp_path / "noweb")
    with TestClient(app) as client:
        client.post(f"/api/sessions/{sid}/questions/q1", json={"answer": "No, fail once"})
        deadline = time.time() + 5
        while time.time() < deadline and store.get_state(sid)["verdict"]["label"] != "Merge after fixes":
            time.sleep(0.05)
    state = store.get_state(sid)
    assert _f(state, "f2")["severity"] == "medium"
    assert any("re-check after your answer failed" in n["text"] for n in state["narration"])
    store.close()


def test_remembered_answer_goes_to_learnings(demo, tmp_path):
    store, sid = demo
    apply_answer(store, sid, Q1, AnswerBody(answer="No, fail once", remember=True))
    from prtrail.engine.learnings import collect, load_learnings

    doc = load_learnings(tmp_path / "learnings.toml")   # replay session: user file, tagged with the repo
    assert doc["answers"][0]["answer"] == "No, fail once" and doc["answers"][0]["repo"] == "acme/docs-api"
    assert [a for _, a in collect(None, "acme/docs-api").answers] == ["No, fail once"]
    assert collect(None, "other/repo").answers == []


def test_remembered_answer_in_a_live_session_goes_to_the_repo(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    repo = tmp_path / "repo"
    repo.mkdir()
    store = Store()
    fx = load_fixture("acme_docs_api_412")
    init = fx["initial"]
    init.setdefault("run", {}).setdefault("manifest", {})["repo_dir"] = str(repo)
    sid = store.create_session(init, "live")
    play(store, sid, fx, instant=True)
    state = store.get_state(sid)
    state["run"]["manifest"]["repo_dir"] = str(repo)
    store.emitter(sid).emit("merge", "run", {"manifest": state["run"]["manifest"]}, "")
    apply_answer(store, sid, Q1, AnswerBody(answer="Yes, retry", remember=True))
    text = (repo / ".prtrail" / "learnings.toml").read_text()
    assert 'answer = "Yes, retry"' in text and "repo =" not in text
    store.close()
