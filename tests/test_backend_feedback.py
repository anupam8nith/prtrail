"""Per-finding feedback: the endpoint, the CLI, replay, and that it never changes the verdict."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from prtrail.cli import main
from prtrail.feedback import FeedbackError, normalize_label, resolve_finding, teach_suggestion
from prtrail.models import ReviewState, reduce_events
from prtrail.replay import load_fixture, play
from prtrail.server import create_app
from prtrail.store import Store

FIXTURE = Path(__file__).parent / "backend_tiny_fixture.json"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    return tmp_path


def _seed(store, source="replay"):
    fx = load_fixture(FIXTURE)
    sid = store.create_session(json.loads(json.dumps(fx["initial"])), source)
    play(store, sid, fx, instant=True)
    return sid


@pytest.fixture()
def env(home):
    store = Store()
    sid = _seed(store)
    app = create_app(store, web_dir=home / "noweb", ping_seconds=0.2)
    with TestClient(app) as client:
        yield client, store, sid
    store.close()


def test_feedback_endpoint_sets_and_clears_without_touching_the_verdict(env):
    client, store, sid = env
    before = store.get_state(sid)
    seq0 = store.last_seq(sid)
    r = client.post(f"/api/sessions/{sid}/findings/f1/feedback", json={"label": "trade-off", "note": " on purpose "})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] and body["finding_id"] == "f1" and body["feedback"]["label"] == "trade-off"
    assert body["feedback"]["note"] == "on purpose" and body["feedback"]["at"]
    after = store.get_state(sid)
    f1 = next(f for f in after["findings"] if f["id"] == "f1")
    assert f1["feedback"]["label"] == "trade-off"
    # A measurement signal only: one event, same verdict, same status and severity.
    assert store.last_seq(sid) == seq0 + 1
    assert after["verdict"] == before["verdict"]
    old = next(f for f in before["findings"] if f["id"] == "f1")
    assert (f1["status"], f1["severity"]) == (old["status"], old["severity"])
    ev = store.events_after(sid, seq0)[0]
    assert ev["op"] == "upsert" and ev["path"] == "findings" and set(ev["value"]) == {"id", "feedback"}
    assert ev["label"] == "You marked finding 1 as Intended trade-off"
    ReviewState.model_validate(after)

    # by display number, on a demoted finding, and the "not_useful" spelling
    r = client.post(f"/api/sessions/{sid}/findings/3/feedback", json={"label": "not_useful"})
    assert r.status_code == 200 and r.json()["feedback"]["label"] == "not-useful"

    r = client.post(f"/api/sessions/{sid}/findings/f1/feedback", json={"label": None})
    assert r.status_code == 200 and r.json()["feedback"] is None
    assert next(f for f in store.get_state(sid)["findings"] if f["id"] == "f1")["feedback"] is None
    assert store.get_state(sid)["verdict"] == before["verdict"]

    # replay from events gives the same feedback
    replayed = reduce_events(store.get_initial(sid), store.events_after(sid, 0))
    assert next(f for f in replayed["findings"] if f["id"] == "f3")["feedback"]["label"] == "not-useful"


def test_feedback_endpoint_errors(env):
    client, _, sid = env
    assert client.post(f"/api/sessions/{sid}/findings/f1/feedback", json={"label": "great"}).status_code == 422
    assert client.post(f"/api/sessions/{sid}/findings/f9/feedback", json={"label": "nit"}).status_code == 404
    assert client.post(f"/api/sessions/nope/findings/f1/feedback", json={"label": "nit"}).status_code == 404
    r = client.post(f"/api/sessions/{sid}/findings/f1/feedback", json={"label": None, "note": "x"})
    assert r.status_code == 422


def test_feedback_helpers():
    assert normalize_label("Not useful") == "not-useful"
    assert normalize_label("Intended trade-off") == "trade-off"
    assert normalize_label("tradeoff") == "trade-off"
    assert normalize_label("") is None and normalize_label(None) is None and normalize_label("clear") is None
    with pytest.raises(FeedbackError):
        normalize_label("meh")
    state = {"findings": [{"id": "f9", "n": 1, "status": "demoted"}, {"id": "f2", "n": 1, "status": "confirmed"}]}
    assert resolve_finding(state, "1")["id"] == "f2"  # shown wins over demoted with the same number
    assert resolve_finding(state, "f9")["id"] == "f9"
    assert resolve_finding(state, "7") is None
    rule = teach_suggestion({"title": "Retries forever.", "file": "a.py", "feedback": {"note": "queue caps it"}})
    assert rule == "Don't flag \"Retries forever\" in a.py: queue caps it."


def test_feedback_cli(home, capsys):
    store = Store()
    sid = _seed(store)
    verdict = store.get_state(sid)["verdict"]
    store.close()
    assert main(["feedback", sid, "2", "trade-off", "--note", "kept on purpose"]) == 0
    out = capsys.readouterr().out
    assert "finding 2 is Intended trade-off" in out and "Remembered as an intended trade-off" in out
    assert main(["feedback", "7", "1", "useful"]) == 0  # session by PR number
    assert "teach" not in capsys.readouterr().out
    store = Store()
    st = store.get_state(sid)
    labels = {f["id"]: (f.get("feedback") or {}).get("label") for f in st["findings"]}
    assert labels == {"f1": "useful", "f2": "trade-off", "f3": None}
    assert {k: st["verdict"].get(k) for k in verdict} == verdict
    store.close()
    assert main(["feedback", sid, "2", "not-useful"]) == 0  # a new label keeps the earlier note
    store = Store()
    assert next(f for f in store.get_state(sid)["findings"] if f["id"] == "f2")["feedback"]["note"] == "kept on purpose"
    store.close()
    capsys.readouterr()
    assert main(["feedback", sid, "2", "clear"]) == 0
    assert "Cleared" in capsys.readouterr().out
    assert main(["feedback", sid, "9", "nit"]) == 1
    assert "No finding 9" in capsys.readouterr().err




def test_trade_off_with_a_reason_is_remembered_in_learnings(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    from prtrail.engine.learnings import collect
    from prtrail.feedback import remember_tradeoff

    repo = tmp_path / "repo"
    repo.mkdir()
    state = {"pr": {"repo": "acme/docs-api"}, "findings": [
        {"id": "f1", "title": "Retries are not capped", "file": "svc/jobs.py", "area": "reliability",
         "feedback": {"label": "trade-off", "note": "capped by the queue", "at": "2026-12-24T00:00:00Z"}},
        {"id": "f2", "title": "x", "file": "a.py", "feedback": {"label": "trade-off", "note": ""}},
        {"id": "f3", "title": "y", "file": "b.py", "feedback": {"label": "useful", "note": "good"}},
    ]}
    path = remember_tradeoff(state, "f1", str(repo), "s1")
    assert path and path.endswith("learnings.toml") and (repo / ".prtrail" / "learnings.toml").is_file()
    assert remember_tradeoff(state, "f2", str(repo), "s1") is None  # no reason, nothing saved
    assert remember_tradeoff(state, "f3", str(repo), "s1") is None
    learned = collect(str(repo), "acme/docs-api")
    assert [t["title"] for t in learned.tradeoffs] == ["Retries are not capped"]
