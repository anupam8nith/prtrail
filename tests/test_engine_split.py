"""Size and split notice: thresholds, the reading split by entrypoint lane, stacked PRs, and where it shows."""

import pytest

from prtrail.emitter import ListEmitter
from prtrail.engine import split as S
from prtrail.engine.fake import FakeClient, make_sample_repo, sample_reviewer
from prtrail.engine.pipeline import initial_state, run_review
from prtrail.engine.target import resolve_target
from prtrail.estimate import estimate, format_estimate
from prtrail.export import export
from prtrail.models import ReviewState, reduce_events


def test_no_notice_within_one_sitting():
    assert S.size_notice(400, 20, [("e1", "POST /a", 400)]) is None
    assert not S.over_threshold(120, 3)


def test_reading_split_follows_lanes():
    lanes = [("e1", "POST /upload", 240), ("e2", "worker handle()", 180), ("leftover", "leftover", 90)]
    n = S.size_notice(510, 6, lanes)
    assert n.over_lines and not n.over_files and not n.stacked
    assert n.headline == "510 changed logic lines in 6 files"
    assert "200 to 400 lines" in n.why
    assert n.proposal == ("Read in 3 sittings: 1) POST /upload (240 lines), 2) worker handle() (180 lines), "
                          "3) leftover (90 lines).")
    assert [s.lanes for s in n.sittings] == [["e1"], ["e2"], ["leftover"]]


def test_small_lanes_share_a_sitting_and_big_ones_split_in_parts():
    lanes = [("a", "GET /a", 100), ("b", "GET /b", 120), ("c", "POST /c", 900)]
    n = S.size_notice(1120, 5, lanes)
    labels = [s.label for s in n.sittings]
    assert labels == ["GET /a, GET /b", "POST /c, part 1 of 3", "POST /c, part 2 of 3", "POST /c, part 3 of 3"]
    assert sum(s.lines for s in n.sittings) == 1120


def test_counts_are_scaled_to_the_pr_total():
    n = S.size_notice(1000, 4, [("a", "A", 30), ("b", "B", 10)])
    assert [s.lines for s in n.sittings] == [375, 375, 250]   # A (750) read in two parts, B 250
    assert sum(s.lines for s in n.sittings) == 1000


def test_many_files_with_few_lines():
    n = S.size_notice(300, 25, [("a", "A", 200), ("b", "B", 100)])
    assert n.over_files and not n.over_lines and "20 files" in n.why
    assert n.proposal == ""                                  # it fits one sitting by lines


def test_stacked_prs_above_twenty_thousand_lines():
    n = S.size_notice(24_000, 120, [("a", "POST /a", 12_000), ("b", "worker", 9_000), ("leftover", "leftover", 3_000)])
    assert n.stacked and "stacked PRs" in n.why
    assert n.proposal.startswith("Split it into stacked PRs by lane: 1) POST /a (12,000 lines)")
    assert len(n.sittings) == 3


def test_lanes_from_state_and_files():
    state = {"entrypoints": [{"id": "e1", "label": "POST /x"}],
             "steps": [{"entrypoint_id": "e1", "file": "a.py", "highlight_lines": [1, 2, 3]},
                       {"entrypoint_id": "e1", "file": "a.py", "highlight_lines": [3, 4]},
                       {"entrypoint_id": None, "file": "b.py", "highlight_lines": [9]}]}
    assert S.lanes_from_state(state) == [("e1", "POST /x", 4), ("leftover", "leftover", 1)]
    assert S.lanes_from_files([("app/api/x.py", 10), ("app/api/y.py", 5), ("cli.py", 3)]) == [
        ("dir:app/api", "app/api", 15), ("dir:(top level)", "(top level)", 3)]


def test_estimate_prints_the_notice_without_a_model_call():
    est = estimate("--local main..big", counts=(30, 24, 1_240, 300))
    assert est.size and est.size["over_lines"]
    text = format_estimate(est)
    assert "Size            1,240 changed logic lines in 24 files" in text
    assert "No model was called" in text
    small = estimate("--local main..small", counts=(3, 2, 80, 10))
    assert small.size is None and "Size " not in format_estimate(small)


@pytest.fixture()
def sample(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    make_sample_repo(str(tmp_path / "repo"))
    # The sample PR is small; lower the threshold so it counts as large.
    monkeypatch.setattr(S, "LINES_PER_SITTING", 10)
    return tmp_path / "repo"


def test_estimate_split_from_the_walk_plan(sample):
    t = resolve_target("--local main..feature", cwd=str(sample), make_worktree=False)
    try:
        n = S.notice_for_target(t)
    finally:
        t.close()
    assert n is not None and n.over_lines
    assert n.sittings and any("POST /v1/documents" in s.label for s in n.sittings)
    assert n.proposal.startswith("Read in ")


def test_review_records_the_notice_for_the_story_screen(sample):
    t = resolve_target("--local main..feature", cwd=str(sample))
    try:
        em = ListEmitter()
        run_review(t, em, client=FakeClient(sample_reviewer()), sleep=lambda s: None, seed=7, fast=False)
        state = ReviewState.model_validate(reduce_events(initial_state(t), em.events))
    finally:
        t.close()
    assert state.size is not None and state.size.sittings
    assert state.size.sittings[0].lanes[0] == state.entrypoints[0].id
    md = export(state.model_dump(mode="json"))
    assert f"Size: {state.size.headline}." in md
