"""`prtrail stats`: the math, addressed findings, compute_stats over a store, the API and the CLI."""

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from prtrail.cli import main
from prtrail.replay import load_fixture, play
from prtrail.server import create_app
from prtrail.stats import (
    addressed_findings,
    compute_stats,
    format_stats,
    lines_touched,
    median,
    parse_old_ranges,
    parse_since,
    percentile,
    question_counts,
)
from prtrail.store import Store

FIXTURE = Path(__file__).parent / "backend_tiny_fixture.json"
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    return tmp_path


def _seed(store, source="replay", sid=None, **run):
    fx = load_fixture(FIXTURE)
    initial = json.loads(json.dumps(fx["initial"]))
    if sid:
        initial["id"] = sid
    sid = store.create_session(initial, source)
    play(store, sid, fx, instant=True)
    return sid


def _live(store, sid, *, created, head, usd, seconds, estimate=None, backend="api", model="claude-sonnet-5-6",
          repo_path=None, coverage=(100, 100), verdict=None):
    """A finished live review built from the tiny fixture, with the run facts stats reads."""
    fx = load_fixture(FIXTURE)
    initial = json.loads(json.dumps(fx["initial"]))
    initial["id"] = sid
    initial["created_at"] = created
    initial["pr"]["head_sha"] = head
    real = store.create_session(initial, "live")
    play(store, real, fx, instant=True)
    em = store.emitter(real)
    start = datetime.fromisoformat(created)
    end = start.timestamp() + seconds
    run = {"backend": backend, "model": model, "started_at": created,
           "finished_at": datetime.fromtimestamp(end, tz=timezone.utc).isoformat(),
           "manifest": {"repo_path": repo_path} if repo_path else {}}
    if estimate:
        run["estimate"] = {"usd": list(estimate)}
    em.emit("merge", "run", run, "")
    em.emit("set", "pr", dict(store.get_state(real)["pr"], head_sha=head), "")
    em.emit("merge", "cost", {"usd": usd}, "")
    em.emit("merge", "coverage", {"logic_lines_done": coverage[0], "logic_lines_total": coverage[1]}, "")
    if verdict:
        em.emit("merge", "verdict", {"label": verdict}, "")
    return real


@pytest.fixture()
def env(home):
    store = Store()
    sid = _seed(store)
    app = create_app(store, web_dir=home / "noweb", ping_seconds=0.2)
    with TestClient(app) as client:
        yield client, store, sid
    store.close()


# ---------------------------------------------------------------------------
# stats math
# ---------------------------------------------------------------------------


def test_percentile_and_median():
    assert percentile([], 50) is None
    assert percentile([5], 90) == 5
    assert median([1, 3, 2]) == 2
    assert median([1, 2, 3, 4]) == 2.5
    assert percentile([10, 20, 30, 40, 50, 60, 70, 80, 90, 100], 90) == pytest.approx(91.0)
    assert percentile(range(1, 101), 90) == pytest.approx(90.1)


def test_parse_since():
    assert parse_since(None) is None
    assert parse_since("30d", NOW) == datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    assert parse_since("2w", NOW) == datetime(2026, 12, 10, 12, 0, tzinfo=timezone.utc)
    assert parse_since("12h", NOW) == datetime(2026, 12, 24, 0, 0, tzinfo=timezone.utc)
    assert parse_since("2026-12-01", NOW) == datetime(2026, 12, 1, tzinfo=timezone.utc)
    with pytest.raises(ValueError):
        parse_since("last month", NOW)


def test_old_ranges_and_touch():
    diff = "\n".join([
        "diff --git a/workers/extract.py b/workers/extract.py",
        "--- a/workers/extract.py",
        "+++ b/workers/extract.py",
        "@@ -21 +21 @@ def handle(job):",
        "@@ -40,0 +41,2 @@",
        "diff --git a/gone.py b/gone.py",
        "--- a/gone.py",
        "+++ /dev/null",
        "@@ -1,3 +0,0 @@",
        "diff --git a/new.py b/new.py",
        "--- /dev/null",
        "+++ b/new.py",
        "@@ -0,0 +1,2 @@",
    ])
    r = parse_old_ranges(diff)
    assert r == {"workers/extract.py": [(21, 1), (40, 0)], "gone.py": [(1, 3)]}
    assert lines_touched(r["workers/extract.py"], 21, 21)
    assert not lines_touched(r["workers/extract.py"], 22, 30)
    assert lines_touched(r["workers/extract.py"], 41, 45)   # insertion right before line 41
    assert lines_touched(r["workers/extract.py"], 35, 40)   # insertion right after line 40
    assert not lines_touched(r["workers/extract.py"], 43, 45)
    assert lines_touched(r["gone.py"], 2, 2)


def test_question_counts_follow_answers_that_changed_a_finding():
    state = {"questions": [{"id": "q1", "status": "answered"}, {"id": "q2", "status": "answered"},
                           {"id": "q3", "status": "skipped"}, {"id": "q4", "status": "open"}]}
    events = [
        {"path": "questions", "value": {"id": "q1", "status": "answered"}},
        {"path": "findings", "value": {"id": "f2", "severity": "medium"}, "label": "Finding 2 updated after your answer"},
        {"path": "questions", "value": {"id": "q2", "status": "answered"}},
        {"path": "findings", "value": {"id": "f1", "feedback": None}, "label": "You cleared your feedback on finding 1"},
    ]
    assert question_counts(state, events) == {"asked": 4, "answered": 2, "skipped": 1, "changed_a_finding": 1}


# ---------------------------------------------------------------------------
# compute_stats over a store
# ---------------------------------------------------------------------------


def test_compute_stats_numbers(home):
    store = Store()
    _seed(store)  # a demo replay: left out by default
    a = _live(store, "tiny-api-7", created="2026-12-20T10:00:00+00:00", head="aaa1", usd=1.0, seconds=300,
              estimate=(0.8, 1.5))
    b = _live(store, "other-1", created="2026-12-22T10:00:00+00:00", head="bbb1", usd=3.0, seconds=900,
              estimate=(0.5, 2.0), backend="claude-code", model="sonnet", coverage=(50, 100), verdict="Can't judge")
    # b is another PR, so it never counts as a later review of a
    em = store.emitter(b)
    em.emit("set", "pr", dict(store.get_state(b)["pr"], repo="tiny/other", number=1), "")
    # duplicates and feedback
    store.emitter(a).emit("upsert", "findings", {"id": "f3", "demoted_reason": "Same problem as finding 1"}, "")
    from prtrail.feedback import set_feedback

    set_feedback(store, a, "1", "useful")
    set_feedback(store, a, "2", "nit")
    set_feedback(store, a, "3", "trade-off")
    set_feedback(store, b, "1", "not-useful")

    st = compute_stats(store, now=NOW)
    assert st["reviews"] == 2 and st["finished"] == 2
    assert st["filters"]["replays_left_out"] == 1
    assert st["time_seconds"] == {"median": 600.0, "p90": 840.0, "reviews": 2}
    assert st["cost_usd"]["median"] == 2.0 and st["cost_usd"]["total"] == 4.0
    assert st["estimate"]["reviews"] == 2 and st["estimate"]["within"] == 1 and st["estimate"]["over"] == 1
    assert st["estimate"]["median_actual_over_high"] == pytest.approx((1.0 / 1.5 + 3.0 / 2.0) / 2, abs=1e-3)
    backends = {(r["backend"], r["model"]): r for r in st["by_backend"]}
    assert backends[("api", "claude-sonnet-5-6")]["reviews"] == 1
    assert backends[("claude-code", "sonnet")]["median_usd"] == 3.0

    fb = st["feedback"]
    assert fb["counts"] == {"useful": 1, "not-useful": 1, "trade-off": 1, "nit": 1}
    assert fb["rated"] == 4
    assert fb["false_positive_rate"] == 0.5          # (not useful 1 + nit 1) / 4 rated
    assert fb["trade_off_share"] == 0.25
    # action rate: useful or addressed / shown findings in reviews with feedback (2 shown each)
    assert fb["measured_reviews"] == 2 and fb["shown_in_measured_reviews"] == 4 and fb["acted"] == 1
    assert fb["action_rate"] == 0.25
    assert st["targets"]["false_positive_rate"]["status"] == "not met"
    assert st["targets"]["action_rate"]["status"] == "not met"
    assert st["findings"]["shown_per_review"] == 2 and st["findings"]["duplicates_merged_total"] == 1
    assert st["findings"]["duplicates_merged_per_review"] == 0.5
    assert st["verdicts"]["cant_judge"] == 1 and st["verdicts"]["cant_judge_rate"] == 0.5
    assert st["verdicts"]["mean_coverage"] == 0.75
    assert st["questions"]["asked"] == 2 and st["questions"]["answered"] == 0

    # filters
    assert compute_stats(store, repo="tiny/other", now=NOW)["reviews"] == 1
    assert compute_stats(store, since="3d", now=NOW)["reviews"] == 1
    assert compute_stats(store, include_replays=True, now=NOW)["reviews"] == 3

    text = format_stats(st)
    assert "false positive rate" in text and "50%" in text and "target 20% or less now, 10% goal" in text
    assert "action rate" in text and "over 50%" in text and "\u2014" not in text
    store.close()


def test_stats_with_no_reviews(home):
    store = Store()
    st = compute_stats(store, now=NOW)
    assert st["reviews"] == 0 and st["feedback"]["false_positive_rate"] is None
    assert st["targets"]["action_rate"]["status"] == "no data"
    assert "No reviews match yet" in format_stats(st)
    store.close()


def test_addressed_with_an_injected_diff(home):
    store = Store()
    a = _live(store, "tiny-api-7", created="2026-12-20T10:00:00+00:00", head="aaa1", usd=1, seconds=60)
    b = _live(store, "tiny-api-7-2", created="2026-12-21T10:00:00+00:00", head="bbb2", usd=1, seconds=60)
    calls = []

    def diff(dirs, old, new):
        calls.append((old, new))
        return "--- a/workers/extract.py\n+++ b/workers/extract.py\n@@ -21 +21,2 @@\n"

    states = [store.get_state(a), store.get_state(b)]
    hit = addressed_findings(states, diff=diff)
    assert calls == [("aaa1", "bbb2")]
    assert hit == {a: {"f1"}}             # f1 sits on line 21, f2 on line 22, f3 is demoted at line 1
    st = compute_stats(store, now=NOW, diff=diff)
    fb = st["feedback"]
    assert fb["measured_reviews"] == 1 and fb["addressed"] == 1 and fb["acted"] == 1 and fb["action_rate"] == 0.5
    # an unreachable clone is skipped silently
    assert addressed_findings(states, diff=lambda *a: None) == {}
    store.close()


def test_addressed_with_real_git(home, tmp_path):
    repo = tmp_path / "clone"
    repo.mkdir()

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], cwd=repo, check=True,
                              capture_output=True, text=True).stdout.strip()

    git("init", "-q")
    (repo / "workers").mkdir()
    body = [f"line {i}" for i in range(1, 31)]
    (repo / "workers" / "extract.py").write_text("\n".join(body) + "\n")
    git("add", ".")
    git("commit", "-qm", "one")
    first = git("rev-parse", "HEAD")
    body[21] = "line 22, fixed"           # line 22 changes: finding 2
    (repo / "workers" / "extract.py").write_text("\n".join(body) + "\n")
    git("commit", "-qam", "two")
    second = git("rev-parse", "HEAD")

    store = Store()
    a = _live(store, "tiny-api-7", created="2026-12-20T10:00:00+00:00", head=first, usd=1, seconds=60,
              repo_path=str(repo))
    _live(store, "tiny-api-7-2", created="2026-12-21T10:00:00+00:00", head=second, usd=1, seconds=60,
          repo_path=str(tmp_path / "missing"))
    hit = addressed_findings([store.get_state(s["id"]) for s in store.list_sessions()])
    assert hit == {a: {"f2"}}
    store.close()


def test_stats_api_and_cli(env, capsys):
    client, store, sid = env
    r = client.get("/api/stats")
    assert r.status_code == 200
    data = r.json()
    assert data["reviews"] == 0 and data["filters"]["replays_left_out"] == 1
    assert client.get("/api/stats?demos=1").json()["reviews"] == 1
    assert client.get("/api/stats?since=soon").status_code == 422

    assert main(["stats", "--demos", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["reviews"] == 1
    assert main(["stats", "--demos"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("prtrail stats, local only") and "Reviews" in out
    assert main(["stats", "--since", "nope"]) == 2
