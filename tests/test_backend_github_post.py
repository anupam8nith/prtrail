"""GitHub draft review: what is posted, that it stays a draft, refusals, the endpoint and the CLI.

``gh`` is never run: every test replaces ``prtrail.github_post.run_gh`` with a fake that records calls.
"""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from prtrail import github_post as gp
from prtrail.cli import main
from prtrail.engine.gitutil import GitError
from prtrail.models import ReviewState, reduce_events
from prtrail.replay import load_fixture
from prtrail.server import create_app
from prtrail.store import Store

FIXTURE = Path(__file__).parent / "backend_tiny_fixture.json"
HEAD = "8e41d07bbbb"


def _state(**run) -> dict:
    fx = load_fixture(FIXTURE)
    st = reduce_events(json.loads(json.dumps(fx["initial"])), fx["events"])
    st["run"].update({"mode": "full", "status": "done", **run})
    by = {f["id"]: f for f in st["findings"]}
    by["f1"].update(anchored=True, line=21, quote="handle(job)\nretry()", chain="A retried job runs\ntwice.",
                    better_way="Check job_runs before handling.")
    by["f2"].update(anchored=False, line=None)
    st["findings"].append({**by["f1"], "id": "f4", "n": 4, "title": "Potential race", "status": "potential",
                           "line": 30, "better_way": ""})
    st["findings"].append({**by["f1"], "id": "f5", "n": 5, "title": "Low nit", "severity": "low", "line": 40})
    ReviewState.model_validate(st)
    return st


class FakeGh:
    def __init__(self, head=HEAD, error=None):
        self.head = head
        self.error = error
        self.calls: list[tuple[list[str], object]] = []

    def __call__(self, args, cwd=None, *, input=None):
        self.calls.append((list(args), input))
        if args[:2] == ["api", f"repos/tiny/api/pulls/7"]:
            return self.head + "\n"
        if "--method" in args:
            if self.error:
                raise GitError(self.error)
            return json.dumps({"id": 991, "html_url": "https://github.com/tiny/api/pull/7#pullrequestreview-991",
                               "state": "PENDING"})
        return ""

    def posted(self) -> dict:
        return json.loads(next(inp for a, inp in self.calls if "--method" in a))


@pytest.fixture()
def fake_gh(monkeypatch):
    gh = FakeGh()
    monkeypatch.setattr(gp, "run_gh", gh)
    return gh


def test_default_plan_posts_confirmed_anchored_findings_as_a_draft():
    plan = gp.plan_post(_state(), check_diff=False)
    assert plan.can_post and not plan.problem
    assert [c.finding_id for c in plan.comments] == ["f1", "f5"]          # ordered as shown, confirmed only
    payload = plan.payload()
    assert "event" not in payload                                          # no event: GitHub keeps it PENDING
    assert payload["commit_id"] == HEAD
    assert payload["comments"][0] == {"path": "workers/extract.py", "line": 21, "side": "RIGHT",
                                      "body": plan.comments[0].body}
    body = plan.comments[0].body
    assert body.startswith("**")
    assert "A retried job runs twice." in body                             # one paragraph
    assert "```\nhandle(job)\nretry()\n```" in body
    assert "Suggested fix: Check job_runs before handling." in body
    assert body.rstrip().endswith("Found by prtrail, a local review assistant")
    assert "http" not in body and "](" not in body                         # no links
    assert "prtrail verdict:" in plan.body and "Coverage:" in plan.body and "2 findings as inline comments" in plan.body
    reasons = {s["finding_id"]: s["reason"] for s in plan.skipped}
    assert "not anchored" in reasons["f2"]
    assert "potential" in reasons["f4"]
    assert "f3" not in reasons                                             # demoted: never offered


def test_selection_and_potential():
    plan = gp.plan_post(_state(), ["4", "1"], include_potential=True, check_diff=False)
    assert [c.finding_id for c in plan.comments] == ["f1", "f4"]
    assert "(high, potential)" in plan.comments[1].body
    plan = gp.plan_post(_state(), ["3", "99"], check_diff=False)
    assert not plan.can_post
    reasons = [s["reason"] for s in plan.skipped]
    assert any("demoted" in r for r in reasons) and any("no finding 99" in r for r in reasons)


def test_lines_outside_the_diff_are_skipped_up_front():
    plan = gp.plan_post(_state(), ranges={"workers/extract.py": [(18, 25)]})
    assert [c.finding_id for c in plan.comments] == ["f1"]
    assert any("outside the PR's diff" in s["reason"] for s in plan.skipped if s["finding_id"] == "f5")
    assert plan.diff_checked


@pytest.mark.parametrize("change,needle", [
    ({"mode": "replay"}, "sample review"),
    ({"status": "running"}, "not finished"),
])
def test_refusals_before_any_network_call(change, needle):
    plan = gp.plan_post(_state(**change), check_diff=False)
    assert not plan.can_post and needle in plan.problem


def test_local_review_cannot_post():
    st = _state()
    st["pr"]["number"] = None
    plan = gp.plan_post(st, check_diff=False)
    assert not plan.can_post and "--local" in plan.problem


def test_moved_head_is_refused(monkeypatch):
    gh = FakeGh(head="ffff0001234")
    monkeypatch.setattr(gp, "run_gh", gh)
    plan = gp.plan_post(_state(), check_diff=False)
    with pytest.raises(gp.PostError) as e:
        gp.check_head(plan)
    assert "new commits" in str(e.value) and "prtrail review 7 --update" in str(e.value)
    assert not any("--method" in a for a, _ in gh.calls)


def test_submit_sends_the_payload_on_stdin(fake_gh):
    plan = gp.plan_post(_state(), check_diff=False)
    res = gp.submit(plan)
    args, _ = next(c for c in fake_gh.calls if "--method" in c[0])
    assert args == ["api", "--method", "POST", "repos/tiny/api/pulls/7/reviews", "--input", "-"]
    sent = fake_gh.posted()
    assert set(sent) == {"commit_id", "body", "comments"} and "event" not in sent
    assert res == {"review_id": 991, "html_url": "https://github.com/tiny/api/pull/7#pullrequestreview-991",
                   "state": "PENDING"}


def test_existing_pending_review_message(monkeypatch):
    monkeypatch.setattr(gp, "run_gh", FakeGh(error="gh api failed: User can only have one pending review per pull request (HTTP 422)"))
    with pytest.raises(gp.PostError) as e:
        gp.submit(gp.plan_post(_state(), check_diff=False))
    assert "already have a draft review" in str(e.value)


def test_preview_text_lists_comments_and_skips():
    text = gp.format_preview(gp.plan_post(_state(), check_diff=False))
    assert "Draft review for tiny/api#7 at head 8e41d07" in text
    assert "only you can see" in text
    assert "workers/extract.py:21" in text and "Not posted:" in text and "not anchored" in text


@pytest.fixture()
def env(tmp_path, monkeypatch, fake_gh):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    store = Store()
    sid = store.create_session(_state(), "live")
    app = create_app(store, web_dir=tmp_path / "noweb", ping_seconds=0.2)
    with TestClient(app) as client:
        yield client, store, sid
    store.close()


def test_endpoints_preview_then_post_and_record(env, fake_gh):
    client, store, sid = env
    r = client.get(f"/api/sessions/{sid}/github")
    assert r.status_code == 200, r.text
    prev = r.json()
    assert prev["can_post"] and [c["finding_id"] for c in prev["comments"]] == ["f1", "f5"]
    assert "event" not in prev["payload"]
    assert not fake_gh.calls                                               # the preview never calls GitHub
    r = client.get(f"/api/sessions/{sid}/github", params={"findings": "f1,f4", "potential": 1})
    assert [c["finding_id"] for c in r.json()["comments"]] == ["f1", "f4"]
    r = client.post(f"/api/sessions/{sid}/github", json={"findings": ["f1"]})
    assert r.status_code == 200, r.text
    assert r.json()["html_url"].endswith("pullrequestreview-991")
    assert [c["path"] for c in fake_gh.posted()["comments"]] == ["workers/extract.py"]
    posts = store.get_state(sid)["github_posts"]
    assert posts[0]["review_id"] == 991 and posts[0]["findings"] == ["f1"] and posts[0]["head_sha"] == HEAD


def test_endpoint_refuses_moved_head(env, monkeypatch):
    client, store, sid = env
    monkeypatch.setattr(gp, "run_gh", FakeGh(head="0000000aaaa"))
    r = client.post(f"/api/sessions/{sid}/github", json={})
    assert r.status_code == 409 and "--update" in r.json()["detail"]
    assert not store.get_state(sid).get("github_posts")


def test_cli_post_previews_and_needs_a_yes(tmp_path, monkeypatch, fake_gh, capsys):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    store = Store()
    sid = store.create_session(_state(), "live")
    store.close()
    monkeypatch.setattr("sys.stdin.isatty", lambda: False, raising=False)
    assert main(["post", sid]) == 2
    out = capsys.readouterr()
    assert "Draft review for tiny/api#7" in out.out and "pass --yes" in out.err
    assert not any("--method" in a for a, _ in fake_gh.calls)
    assert main(["post", sid, "--findings", "1", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Draft review posted, open it on GitHub to edit and submit" in out
    assert len(fake_gh.posted()["comments"]) == 1
    store = Store()
    assert store.get_state(sid)["github_posts"][0]["comments"] == 1
    store.close()
