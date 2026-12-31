import json
import threading
from pathlib import Path

import pytest

from prtrail.models import ReviewState, reduce_events
from prtrail.replay import load_fixture, play, play_in_thread
from prtrail.store import Store

FIXTURE = Path(__file__).parent / "backend_tiny_fixture.json"


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    s = Store()
    yield s
    s.close()


def test_store_round_trip(store):
    fx = load_fixture(FIXTURE)
    sid = store.create_session(fx["initial"], "replay")
    assert sid == "tiny-api-7"
    em = store.emitter(sid)
    ev = em.emit("merge", "run", {"status": "running"}, "go")
    assert ev.seq == 1
    em.emit("append", "narration", {"seq": 2, "phase": "walk", "text": "hi"})
    state = store.get_state(sid)
    assert state["run"]["status"] == "running"
    assert state["narration"][0]["text"] == "hi"
    assert [e["seq"] for e in store.events_after(sid, 0)] == [1, 2]
    assert [e["seq"] for e in store.events_after(sid, 1)] == [2]
    store.set_position(sid, 3)
    meta = store.get_meta(sid)
    assert meta["position"] == 3 and meta["seq"] == 2 and meta["source"] == "replay"
    # a fresh Store on the same file sees the same data
    other = Store(store.path)
    assert other.get_state(sid)["run"]["status"] == "running"
    assert other.last_seq(sid) == 2
    assert store.delete(sid)
    assert store.list_sessions() == []


def test_replay_instant_matches_reduce(store):
    fx = load_fixture(FIXTURE)
    sid = store.create_session(fx["initial"], "replay")
    n = play(store, sid, fx, instant=True)
    assert n == len(fx["events"])
    state = store.get_state(sid)
    expected = reduce_events(dict(fx["initial"]), fx["events"])
    assert state["findings"] == expected["findings"]
    assert state["verdict"]["label"] == "Needs rework"
    ReviewState.model_validate(state)
    row = store.list_sessions()[0]
    assert row["verdict"] == "Needs rework" and row["status"] == "done" and row["steps_total"] == 1


def test_replay_twice_gets_fresh_id_or_overwrites(store):
    fx = load_fixture(FIXTURE)
    a = store.create_session(fx["initial"], "replay")
    b = store.create_session(fx["initial"], "replay")
    assert (a, b) == ("tiny-api-7", "tiny-api-7-2")
    assert store.get_state(b)["id"] == "tiny-api-7-2"
    play(store, a, fx, instant=True)
    c = store.create_session(fx["initial"], "replay", overwrite=True)
    assert c == "tiny-api-7"
    assert store.last_seq(c) == 0


def test_replay_in_thread_with_pacing(store):
    fx = load_fixture(FIXTURE)
    sid = store.create_session(fx["initial"], "replay")
    t = play_in_thread(store, sid, fx, speed=20.0)
    t.join(timeout=10)
    assert not t.is_alive()
    assert store.last_seq(sid) == len(fx["events"])


def test_concurrent_emitters_keep_seq_order(store):
    sid = store.create_session({"id": "c", "pr": {"repo": "x/y", "title": "t"}}, "live")
    em = store.emitter(sid)

    def work(k):
        for i in range(25):
            em.emit("append", "narration", {"seq": 0, "phase": "walk", "text": f"{k}-{i}"})

    threads = [threading.Thread(target=work, args=(k,)) for k in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    seqs = [e["seq"] for e in store.events_after(sid)]
    assert seqs == list(range(1, 101))
    assert len(store.get_state(sid)["narration"]) == 100
