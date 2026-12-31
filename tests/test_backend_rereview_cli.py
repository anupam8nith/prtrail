"""`prtrail review --update`, `prtrail resume` and POST /api/sessions/{sid}/resume, with the scripted model."""

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from prtrail import cli
from prtrail.models import ReviewState
from prtrail.store import Store

ROOT = Path(__file__).resolve().parents[1]
BRANCH = "feature/async-extraction"


@pytest.fixture()
def acme(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    monkeypatch.setenv("PRTRAIL_FAKE_LLM_DELAY", "0")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    path = tmp_path / "docs-api"
    subprocess.run([sys.executable, str(ROOT / "examples" / "make_acme_repo.py"), str(path)], check=True,
                   capture_output=True)
    monkeypatch.chdir(path)
    return path


def _git(repo, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="T",
               GIT_COMMITTER_EMAIL="t@example.com")
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=repo, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def _wait(store, sid, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = store.get_state(sid).get("run") or {}
        if run.get("status") in ("done", "failed", "paused"):
            return run
        time.sleep(0.1)
    raise AssertionError("review did not finish")


@pytest.fixture()
def served(monkeypatch):
    seen = {}

    def fake_serve(store, *, port, path="/", open_browser=True, engine_factory=None, on_stop=None, **kw):
        sid = path.rsplit("/", 1)[-1]
        seen["sid"] = sid
        seen["run"] = _wait(store, sid)
        seen["state"] = store.get_state(sid)
        return 0

    monkeypatch.setattr(cli, "serve", fake_serve)
    return seen


def push_fix(repo):
    _git(repo, "checkout", "-q", BRANCH)
    p = Path(repo) / "services" / "jobs.py"
    text = p.read_text().replace('        events.publish("job.created", job.id)\n    return job\n',
                                 '    events.publish_after_commit("job.created", job.id)\n    return job\n')
    p.write_text(text)
    _git(repo, "commit", "-qam", "Publish job.created after the commit")
    _git(repo, "checkout", "-q", "main")


def test_update_reviews_only_new_commits_and_rechecks(acme, served, capsys):
    assert cli.main(["review", "--local", f"main..{BRANCH}", "--no-open"]) == 0
    first = ReviewState.model_validate(served["state"])
    assert first.run.status == "done"
    shown_before = [f for f in first.findings if f.status in ("confirmed", "potential", "disputed")]
    assert any(f.file == "services/jobs.py" for f in shown_before)
    push_fix(acme)
    capsys.readouterr()

    assert cli.main(["review", "--local", f"main..{BRANCH}", "--no-open", "--update"]) == 0
    out = capsys.readouterr().out
    assert "Re-review: only the 1 commit since the earlier review is walked" in out
    assert "Re-reviewing the new commits as session" in out
    st = ReviewState.model_validate(served["state"])
    assert st.run.status == "done" and st.previous_session == first.id and st.id != first.id
    rr = st.rereview
    assert rr is not None and rr.fixed == 1 and rr.new == 0 and rr.still_open == len(shown_before) - 1
    fixed = next(f for f in st.findings if f.carried == "fixed")
    assert fixed.file == "services/jobs.py" and fixed.status == "demoted"
    assert {s.file for s in st.steps} == {"services/jobs.py"}
    assert st.coverage.logic_lines_total < first.coverage.logic_lines_total
    assert st.run.estimate.get("rereview") is True
    # the sessions list groups the PR's reviews and says what the re-review found
    capsys.readouterr()
    assert cli.main(["sessions", "list"]) == 0
    lines = capsys.readouterr().out.splitlines()
    i = next(n for n, ln in enumerate(lines) if ln.startswith(st.id[:28]))
    assert f"re-review of {first.id}: 1 fixed" in lines[i] and lines[i + 1].startswith(first.id[:28])


def test_without_update_a_script_gets_a_tip_and_a_full_review(acme, served, capsys):
    assert cli.main(["review", "--local", f"main..{BRANCH}", "--no-open"]) == 0
    push_fix(acme)
    capsys.readouterr()
    assert cli.main(["review", "--local", f"main..{BRANCH}", "--no-open"]) == 0
    out = capsys.readouterr().out
    assert "Pass --update to review only the commits pushed since" in out
    assert served["state"].get("previous_session") is None
    assert cli.main(["review", "--local", f"main..{BRANCH}", "--no-open", "--update", "--full"]) == 2


def _pause(store, sid, keep):
    state = store.get_state(sid)
    em = store.emitter(sid)
    for st in state["steps"][keep:]:
        em.emit("upsert", "steps", {"id": st["id"], "narration": "", "status": "draft", "boxes": []}, "")
    em.emit("merge", "run", {"status": "paused", "phase": "paused", "stopped": "interrupted", "phases_done": [],
                             "message": "This review was interrupted."}, "")
    return state


def test_resume_command_continues_a_paused_review(acme, served, capsys):
    assert cli.main(["review", "--local", f"main..{BRANCH}", "--no-open"]) == 0
    sid = served["sid"]
    store = Store()
    before = _pause(store, sid, keep=2)
    spent = before["cost"]["usd"]
    store.close()
    capsys.readouterr()
    assert cli.main(["resume", "--no-open"]) == 0  # the latest paused review
    out = capsys.readouterr().out
    assert f"Resuming {sid}" in out and f"2 of {len(before['steps'])} steps are kept" in out
    st = ReviewState.model_validate(served["state"])
    assert served["sid"] == sid and st.run.status == "done" and st.run.stopped == ""
    assert all(s.narration for s in st.steps) and st.cost.usd > spent
    assert st.coverage.logic_lines_done == st.coverage.logic_lines_total
    capsys.readouterr()
    assert cli.main(["resume", sid, "--no-open"]) == 1
    assert "nothing to resume" in capsys.readouterr().err


def test_resume_endpoint_runs_in_the_server(acme, served):
    from prtrail.engine.hooks import EngineHooks
    from prtrail.server import create_app

    assert cli.main(["review", "--local", f"main..{BRANCH}", "--no-open"]) == 0
    sid = served["sid"]
    store = Store()
    done = TestClient(create_app(store, engine_factory=EngineHooks)).post(f"/api/sessions/{sid}/resume", json={})
    assert done.status_code == 409 and "nothing to resume" in done.json()["detail"]
    _pause(store, sid, keep=1)
    no_engine = TestClient(create_app(store)).post(f"/api/sessions/{sid}/resume")
    assert no_engine.status_code == 409 and f"prtrail resume {sid}" in no_engine.json()["detail"]
    client = TestClient(create_app(store, engine_factory=EngineHooks))
    r = client.post(f"/api/sessions/{sid}/resume", json={})
    assert r.status_code == 200 and r.json()["status"] == "running"
    run = _wait_running_done(store, sid)
    assert run["status"] == "done"
    listed = next(s for s in client.get("/api/sessions").json() if s["id"] == sid)
    assert listed["status"] == "done" and listed["stopped"] == "" and listed["group"]
    over = client.post(f"/api/sessions/{sid}/resume", json={"budget": 0.0001})
    assert over.status_code == 409


def _wait_running_done(store, sid, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = store.get_state(sid).get("run") or {}
        if run.get("status") in ("done", "failed") and run.get("phase") in ("done", "failed"):
            return run
        time.sleep(0.1)
    raise AssertionError("resume did not finish")


def test_a_re_review_in_the_same_second_still_lists_above_its_review():
    t = "2026-12-26T10:00:00+00:00"
    items = [{"id": "a-first", "group": "g", "created_at": t},
             {"id": "b-rereview", "group": "g", "created_at": t, "previous_session": "a-first"}]
    assert [s["id"] for s in cli.grouped_sessions(items)] == ["b-rereview", "a-first"]
