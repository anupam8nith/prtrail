import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from prtrail.replay import load_fixture, play
from prtrail.server import create_app, fallback_recompute_verdict
from prtrail.store import Store

FIXTURE = Path(__file__).parent / "backend_tiny_fixture.json"


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    store = Store()
    fx = load_fixture(FIXTURE)
    sid = store.create_session(fx["initial"], "replay")
    play(store, sid, fx, instant=True)
    app = create_app(store, web_dir=tmp_path / "noweb", ping_seconds=0.2)
    with TestClient(app) as client:
        yield client, store, sid, tmp_path
    store.close()


def _sse_messages(text):
    msgs = []
    for block in text.split("\n\n"):
        if not block.strip() or block.startswith(":"):
            continue
        item = {}
        for line in block.splitlines():
            k, _, v = line.partition(": ")
            item[k] = v
        msgs.append(item)
    return msgs


def test_health_and_list(env):
    client, store, sid, _ = env
    assert client.get("/api/health").json()["ok"] is True
    items = client.get("/api/sessions").json()
    assert items[0]["id"] == sid and items[0]["verdict"] == "Needs rework"
    state = client.get(f"/api/sessions/{sid}").json()
    assert state["_meta"]["seq"] == store.last_seq(sid)
    assert state["pr"]["repo"] == "tiny/api"
    assert client.get("/api/sessions/nope").status_code == 404
    assert client.get("/api/nothing").status_code == 404


def test_sse_backlog_and_done(env):
    client, store, sid, _ = env
    r = client.get(f"/api/sessions/{sid}/events?after=0&once=1")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/event-stream")
    msgs = _sse_messages(r.text)
    data = [json.loads(m["data"]) for m in msgs if "data" in m and m.get("event") != "done"]
    assert len(data) == store.last_seq(sid)
    assert data[0]["event"]["seq"] == 1 and "state" in data[0]
    assert data[-1]["state"]["verdict"]["label"] == "Needs rework"
    assert msgs[-1].get("event") == "done"
    r2 = client.get(f"/api/sessions/{sid}/events?after={store.last_seq(sid) - 2}&once=1")
    data2 = [json.loads(m["data"]) for m in _sse_messages(r2.text) if m.get("event") != "done" and "data" in m]
    assert [d["event"]["seq"] for d in data2] == [store.last_seq(sid) - 1, store.last_seq(sid)]


def test_sse_live_events(tmp_path, monkeypatch):
    """Run a real server and read live events while a replay plays."""
    import threading
    import time

    import httpx
    import uvicorn

    from prtrail.cli import pick_port
    from prtrail.replay import play_in_thread

    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    store = Store()
    fx = load_fixture(FIXTURE)
    sid = store.create_session(fx["initial"], "replay")
    port = pick_port("127.0.0.1", 18765)
    server = uvicorn.Server(uvicorn.Config(create_app(store, ping_seconds=0.3), host="127.0.0.1",
                                           port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    for _ in range(50):
        if server.started:
            break
        time.sleep(0.1)
    try:
        seqs, done = [], False
        with httpx.stream("GET", f"http://127.0.0.1:{port}/api/sessions/{sid}/events?after=0", timeout=10) as r:
            play_in_thread(store, sid, fx, speed=10.0)
            event_name = None
            for line in r.iter_lines():
                if line.startswith("event: "):
                    event_name = line[7:]
                elif line.startswith("data: "):
                    if event_name == "done":
                        done = True
                        break
                    seqs.append(json.loads(line[6:])["event"]["seq"])
                elif line == "":
                    event_name = None
        assert done
        assert seqs == list(range(1, len(fx["events"]) + 1))
    finally:
        server.should_exit = True
        th.join(timeout=5)
        store.close()


def test_answer_question_recomputes_verdict(env):
    client, store, sid, _ = env
    r = client.post(f"/api/sessions/{sid}/questions/q1", json={"answer": "Yes, retry.", "by": "you"})
    assert r.status_code == 200, r.text
    state = client.get(f"/api/sessions/{sid}").json()
    q = state["questions"][0]
    assert q["status"] == "answered" and q["answer"] == "Yes, retry." and q["answered_by"] == "you"
    assert state["unknowns"][0]["status"] == "answered"
    assert state["verdict"]["label"] == "Needs rework"
    assert state["verdict"]["provisional"] is False
    assert state["verdict"]["waiting_on"] == []
    assert any("answered" in n["text"] for n in state["narration"])
    assert client.post(f"/api/sessions/{sid}/questions/q9", json={"answer": "x"}).status_code == 404


def test_skip_question(env):
    client, store, sid, _ = env
    r = client.post(f"/api/sessions/{sid}/questions/1", json={"skip": True})
    assert r.status_code == 200
    state = store.get_state(sid)
    assert state["questions"][0]["status"] == "skipped"
    assert state["verdict"]["provisional"] is False


def test_fallback_verdict_rules():
    base = {"coverage": {"logic_lines_done": 95, "logic_lines_total": 100, "threshold": 0.9},
            "run": {"status": "done", "phase": "done"}, "questions": []}
    assert fallback_recompute_verdict({**base, "findings": []})["label"] == "Merge"
    med = [{"id": "a", "severity": "medium", "status": "confirmed"}]
    assert fallback_recompute_verdict({**base, "findings": med})["label"] == "Merge after fixes"
    pot = [{"id": "a", "severity": "high", "status": "potential"}]
    assert fallback_recompute_verdict({**base, "findings": pot})["label"] == "Merge after fixes"
    high = [{"id": "a", "severity": "high", "status": "confirmed"}]
    assert fallback_recompute_verdict({**base, "findings": high})["label"] == "Needs rework"
    dem = [{"id": "a", "severity": "high", "status": "demoted"}]
    assert fallback_recompute_verdict({**base, "findings": dem})["label"] == "Merge"
    low_cov = {**base, "coverage": {"logic_lines_done": 50, "logic_lines_total": 100}, "findings": high}
    assert fallback_recompute_verdict(low_cov)["label"] == "Can't judge"
    q = [{"id": "q1", "status": "open", "affects": ["a"]}]
    v = fallback_recompute_verdict({**base, "findings": high, "questions": q})
    assert v["provisional"] is True and v["waiting_on"] == ["q1"]


def test_rebut_marks_disputed(env):
    client, store, sid, _ = env
    r = client.post(f"/api/sessions/{sid}/findings/f1/rebut", json={"reason": "The queue dedupes by id."})
    assert r.status_code == 200 and r.json()["status"] == "disputed"
    f = store.get_state(sid)["findings"][0]
    assert f["status"] == "disputed" and f["disputed_reason"] == "The queue dedupes by id."
    assert client.post(f"/api/sessions/{sid}/findings/zz/rebut", json={"reason": "x"}).status_code == 404


def test_teach_ask_position_brief_export(env):
    client, store, sid, tmp = env
    r = client.post(f"/api/sessions/{sid}/teach", json={"rule": "We use Celery retries"})
    assert r.status_code == 200
    assert "Celery" in (tmp / "learnings.toml").read_text()
    a = client.post(f"/api/sessions/{sid}/ask", json={"question": "why is idempotency flagged on redelivered events?"}).json()
    assert a["usd"] == 0.0 and "no model call" in a["answer"] and "idempotency" in a["answer"].lower()
    assert client.post(f"/api/sessions/{sid}/position", json={"step": 1}).json()["ok"]
    assert store.get_meta(sid)["position"] == 1
    b = client.get(f"/api/sessions/{sid}/brief?findings=f1&agent=claude-code")
    assert b.status_code == 200 and b.text.startswith("For Claude Code:")
    assert "We use Celery retries" in b.text
    bj = client.get(f"/api/sessions/{sid}/brief?format=json").json()
    assert [f["id"] for f in bj["findings"]] == ["f1", "f2"]
    md = client.get(f"/api/sessions/{sid}/export?format=md")
    assert md.status_code == 200 and "## Verdict" in md.text
    js = client.get(f"/api/sessions/{sid}/export?format=json").json()
    assert js["id"] == sid


def test_spa_placeholder_and_static(env, tmp_path):
    client, store, sid, _ = env
    r = client.get(f"/s/{sid}")
    assert r.status_code == 200 and "prtrail" in r.text
    web = tmp_path / "web"
    web.mkdir()
    (web / "index.html").write_text("<html>APP</html>")
    (web / "app.js").write_text("console.log(1)")
    with TestClient(create_app(store, web_dir=web)) as c2:
        assert c2.get("/s/anything").text == "<html>APP</html>"
        assert "console" in c2.get("/app.js").text
        assert c2.get("/../../etc/passwd").status_code in (200, 404)
        assert "root:" not in c2.get("/..%2f..%2fetc/passwd").text
