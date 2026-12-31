"""The CLI against the real store and engine: fake-LLM reviews, errors, estimate, rm, pause, URLs."""

import importlib.util
import io
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from prtrail import cli
from prtrail.models import ReviewState
from prtrail.store import Store

ROOT = Path(__file__).resolve().parents[1]


def _load_acme_maker():
    spec = importlib.util.spec_from_file_location("make_acme_repo", ROOT / "examples" / "make_acme_repo.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def acme_repo(tmp_path_factory):
    path = tmp_path_factory.mktemp("acme") / "docs-api"
    subprocess.run([sys.executable, str(ROOT / "examples" / "make_acme_repo.py"), str(path)], check=True,
                   capture_output=True)
    return path


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("PRTRAIL_FAKE_LLM", raising=False)
    return tmp_path / "home"


def _wait_done(store, sid, timeout=60):
    deadline = time.time() + timeout
    while time.time() < deadline:
        run = store.get_state(sid).get("run") or {}
        if run.get("status") in ("done", "failed"):
            return run
        time.sleep(0.1)
    raise AssertionError("review did not finish")


def test_fake_llm_review_through_the_cli(home, acme_repo, monkeypatch, capsys):
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    monkeypatch.setenv("PRTRAIL_FAKE_LLM_DELAY", "0")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.chdir(acme_repo)
    seen = {}

    def fake_serve(store, *, port, path="/", open_browser=True, engine_factory=None, on_stop=None, **kw):
        seen.update(path=path, engine_factory=engine_factory)
        sid = path.rsplit("/", 1)[-1]
        seen["run"] = _wait_done(store, sid)
        seen["state"] = store.get_state(sid)
        return 0

    monkeypatch.setattr(cli, "serve", fake_serve)
    assert cli.main(["review", "--local", "main..feature/async-extraction", "--no-open"]) == 0
    out = capsys.readouterr().out
    assert "PRTRAIL_FAKE_LLM=1" in out and "No model was called" in out
    assert seen["path"].startswith("/#/s/") and seen["engine_factory"] is not None
    assert seen["run"]["status"] == "done"
    st = ReviewState.model_validate(seen["state"])
    shown = {(f.file, f.line): f for f in st.findings if f.status in ("confirmed", "potential")}
    assert ("services/jobs.py", 58) in shown and ("workers/extract.py", 22) in shown
    assert shown[("workers/extract.py", 22)].status == "confirmed"
    assert {f.title for f in st.findings if f.status == "demoted"} == {"Upload route has no auth check",
                                                                      "Failed events are retried forever"}
    assert st.verdict.label == "Needs rework" and st.verdict.provisional
    assert st.coverage.logic_lines_done == st.coverage.logic_lines_total > 0
    assert st.story.headline == "Uploads no longer wait for extraction"
    # the pre-run estimate is saved with the session, so `prtrail stats` can compare it with the real cost
    est = st.run.estimate
    assert len(est["usd"]) == 2 and est["usd"][0] <= est["usd"][1] and est["model"] == "claude-sonnet-5-6"
    from prtrail.stats import compute_stats

    stats = compute_stats(Store())
    assert stats["reviews"] == 1 and stats["finished"] == 1 and stats["estimate"]["reviews"] == 1
    assert st.run.manifest["fake_llm"] is True and st.run.manifest["models"]["deep"] == "claude-sonnet-5-6"
    assert any("PRTRAIL_FAKE_LLM=1" in n.text for n in st.narration)
    # nodes keep pins only for findings still shown
    pinned = {fid for n in st.flow.nodes for fid in n.finding_ids}
    assert pinned == {f.id for f in st.findings if f.status in ("confirmed", "potential")}
    assert all(s.code for s in st.steps)


def test_review_without_a_key_says_one_sentence(home, monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["review", "https://github.com/acme/api/pull/1"]) == 2
    err = capsys.readouterr().err.strip()
    assert "ANTHROPIC_API_KEY is not set" in err and "fix:" in err and "\n" not in err


def test_review_over_budget_stops_before_any_call(home, acme_repo, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-0000")
    monkeypatch.chdir(acme_repo)
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))  # os.devnull is a tty on Windows
    assert cli.main(["review", "--local", "main..feature/async-extraction", "--budget", "0.01"]) == 2
    err = capsys.readouterr().err.strip()
    assert "over your $0.01 budget; fix:" in err and "\n" not in err
    assert Store().list_sessions() == []


def test_review_bad_target_is_one_sentence(home, acme_repo, monkeypatch, capsys):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-0000")
    monkeypatch.chdir(acme_repo)
    assert cli.main(["review", "--local", "main..does-not-exist"]) == 2
    err = capsys.readouterr().err.strip()
    assert err.startswith("git could not find") and "fix:" in err and "\n" not in err


def test_estimate_never_makes_a_worktree(home, acme_repo, monkeypatch, capsys):
    import prtrail.engine.target as T

    calls = []
    real = T.resolve_target

    def spy(spec, cwd=".", **kw):
        calls.append(kw)
        return real(spec, cwd, **kw)

    monkeypatch.setattr(T, "resolve_target", spy)
    monkeypatch.chdir(acme_repo)
    assert cli.main(["estimate", "--local", "main..feature/async-extraction", "--budget", "5"]) == 0
    out = capsys.readouterr().out
    assert "Counted with    engine triage" in out and "201 logic" in out
    assert calls and all(c.get("make_worktree") is False for c in calls)
    assert not (home / "worktrees").exists() or not any((home / "worktrees").iterdir())


def test_library_estimate_never_makes_a_worktree(home, acme_repo):
    from prtrail.estimate import estimate

    est = estimate("main..feature/async-extraction", cwd=str(acme_repo))
    assert est.logic_lines == 201 and est.source == "engine triage"
    assert not (home / "worktrees").exists() or not any((home / "worktrees").iterdir())


def test_demo_and_open_use_hash_routes(home, monkeypatch):
    paths = []
    monkeypatch.setattr(cli, "serve", lambda store, **kw: paths.append(kw["path"]) or 0)
    assert cli.main(["demo", "--instant", "--no-open"]) == 0
    assert cli.main(["open", "412", "--no-open"]) == 0
    assert paths == ["/#/s/acme-docs-api-412", "/#/s/acme-docs-api-412"]
    assert cli.session_path("x-1") == "/#/s/x-1"


def test_open_pauses_reviews_whose_process_is_gone(home, monkeypatch, capsys):
    store = Store()
    sid = store.create_session({"id": "acme-x-1", "pr": {"repo": "acme/x", "title": "T"},
                                "run": {"status": "running", "phase": "walk", "manifest": {"pid": 999_999_999}}},
                               "live")
    alive = store.create_session({"id": "acme-x-2", "pr": {"repo": "acme/x", "title": "T"},
                                  "run": {"status": "running", "phase": "walk",
                                          "manifest": {"pid": os.getppid()}}}, "live")
    assert cli.pause_stale_reviews(store) == [sid]
    state = store.get_state(sid)
    assert state["run"]["status"] == "paused" and "interrupted" in state["run"]["message"]
    assert store.get_state(alive)["run"]["status"] == "running"
    ReviewState.model_validate(state)


def test_sessions_rm_closes_the_worktree(home, tmp_path, capsys):
    from prtrail.engine.fake import make_sample_repo
    from prtrail.engine.pipeline import initial_state
    from prtrail.engine.target import resolve_target

    make_sample_repo(str(tmp_path / "repo"))
    t = resolve_target("--local main..feature", cwd=str(tmp_path / "repo"))
    assert Path(t.worktree_path).is_dir()
    store = Store()
    sid = store.create_session(initial_state(t), "live")
    store.close()
    assert cli.main(["sessions", "rm", sid]) == 0
    assert "and its review worktree" in capsys.readouterr().out
    assert not Path(t.worktree_path).exists()


def test_initial_state_is_complete_for_the_ui(home):
    store = Store()
    sid = store.create_session({"id": "s1", "pr": {"repo": "a/b", "title": "t"}}, "live")
    state = store.get_state(sid)
    for key in ("coverage", "story", "verdict", "scores", "cost", "flow", "steps", "findings", "narration"):
        assert key in state
    assert state["coverage"]["logic_lines_total"] == 0 and state["story"]["headline"] == ""


def test_port_in_use_moves_to_the_next_one(capsys):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        busy = s.getsockname()[1]
        got = cli.pick_port("127.0.0.1", busy)
    assert got != busy and f"Port {busy} is busy" in capsys.readouterr().out


def test_doctor_without_key_passes_but_names_what_reviews_need(home, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    from prtrail import doctor

    code = doctor.main()
    out = capsys.readouterr().out
    assert "needed for real reviews" in out and "[need] ANTHROPIC_API_KEY" in out
    assert code == 0 or "[FAIL]" in out


def test_fake_hooks_answer_ask_and_rebut(home, acme_repo, monkeypatch):
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    monkeypatch.setenv("PRTRAIL_FAKE_LLM_DELAY", "0")
    from prtrail.emitter import ListEmitter
    from prtrail.engine.hooks import EngineHooks
    from prtrail.engine.pipeline import run_review
    from prtrail.engine.target import resolve_target

    t = resolve_target("--local main..feature/async-extraction", cwd=str(acme_repo), make_worktree=False)
    state = run_review(t, ListEmitter(), sleep=lambda s: None, seed=1)
    hooks = EngineHooks()
    res = hooks.ask(state, "Why is redelivery a problem here?", None)
    assert "idempotency" in res["answer"].lower() and res["usd"] > 0
    fid = next(f["id"] for f in state["findings"] if f["line"] == 58)
    em = ListEmitter()
    out = hooks.rebut(state, fid, "publish is deferred until after commit by an outbox", em)
    assert isinstance(out, dict)


def test_fake_engine_questions_carry_effects_and_recheck(home, acme_repo, monkeypatch):
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    monkeypatch.setenv("PRTRAIL_FAKE_LLM_DELAY", "0")
    from prtrail.emitter import ListEmitter
    from prtrail.engine.hooks import EngineHooks
    from prtrail.engine.pipeline import run_review
    from prtrail.engine.target import resolve_target

    t = resolve_target("--local main..feature/async-extraction", cwd=str(acme_repo), make_worktree=False)
    state = run_review(t, ListEmitter(), sleep=lambda s: None, seed=1)
    q = state["questions"][0]
    fid = q["affects"][0]
    assert q["effects"]["No, fail once"][fid]["severity"] == "medium"
    assert q["effects"]["Yes, retry"][fid]["severity"] == "high"
    hooks = EngineHooks()
    out = hooks.answer(state, q["id"], "No, fail once", "No, fail once")
    assert out["changes"][fid]["severity"] == "medium" and out["usd"] > 0
    out = hooks.answer(state, q["id"], "yes please", "Yes, retry")
    assert out["changes"][fid]["severity"] == "high"
