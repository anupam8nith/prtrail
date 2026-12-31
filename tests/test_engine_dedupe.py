"""Duplicate findings are merged before the disprove step, and confirmed bugs stay in view."""

from prtrail.engine import dedupe
from prtrail.engine.pricing import deep_model_for, estimate_cost
from prtrail.engine.verdict import rank_and_budget, recompute_verdict


def f(id, title, file="app/repo.py", line=10, sev="medium", area="correctness", quote="", chain="", status="draft"):
    return {"id": id, "title": title, "file": file, "line": line, "severity": sev, "area": area,
            "quote": quote, "chain": chain, "status": status, "anchored": True, "confidence": 0.7}


def test_same_problem_raised_three_times_becomes_one_group():
    a = f("f1", "Unknown priority value is not rejected", line=40)
    b = f("f2", "Unknown priority is silently accepted", line=41)
    c = f("f3", "Unknown priority values not rejected", file="app/api.py", line=12)
    other = f("f4", "Upload route has no auth check", file="app/api.py", line=30)
    groups = dedupe.group([a, b, c, other])
    sizes = sorted(len(g) for g in groups)
    assert sizes == [1, 3]


def test_identical_quote_in_one_file_is_a_duplicate_even_with_new_words():
    q = 'db.execute("INSERT INTO jobs (id, created_at) VALUES (?, ?)", row)'
    a = f("f1", "created_at column is missing from the schema", quote=q, line=55)
    b = f("f2", "Insert writes a column no migration adds", quote=q, line=55)
    assert dedupe.is_duplicate(a, b)


def test_different_problems_on_nearby_lines_stay_apart():
    a = f("f1", "Event published before the transaction commits", line=20)
    b = f("f2", "File handle is never closed", line=22)
    assert not dedupe.is_duplicate(a, b)


def test_model_pairs_join_only_known_ids():
    class Res:
        data = {"groups": [["f1", "f2", "zzz"]]}

    fs = [f("f1", "a"), f("f2", "b"), f("f3", "c")]
    pairs = dedupe.model_pairs(lambda **kw: Res(), fs, system="", output_tool={}, prompt=lambda x: "")
    assert pairs == [("f1", "f2")]
    assert len(dedupe.group(fs, pairs)) == 2


def test_primary_is_the_most_severe_copy():
    g = [f("f1", "x", sev="medium"), f("f2", "x", sev="high")]
    assert dedupe.pick_primary(g)["id"] == "f2"


def test_confirmed_medium_bug_is_never_pushed_out_by_the_budget():
    found = [f(f"f{i}", f"potential {i}", sev="high", status="potential") for i in range(8)]
    real = f("f99", "Event published before commit", sev="medium", status="confirmed")
    keep, over = rank_and_budget(found + [real], budget=7)
    assert real in keep and len(over) == 1
    state = {"findings": keep + [dict(o, status="demoted") for o in over],
             "coverage": {"logic_lines_total": 10, "logic_lines_done": 10}}
    assert recompute_verdict(state)["label"] == "Merge after fixes"


def test_opus_checks_findings_only_at_high_effort_by_default():
    assert deep_model_for("sonnet", None, "low") == "claude-sonnet-5-6"
    assert deep_model_for("sonnet", None, "medium") == "claude-sonnet-5-6"
    assert deep_model_for("sonnet", None, "high") == "claude-opus-5-6"
    assert deep_model_for("sonnet", "opus", "low") == "claude-opus-5-6"


def test_claude_code_estimate_covers_the_measured_run():
    # Dec 23 real review: sample repo, sonnet at low effort, opus disprove, Claude Code: $4.87, 945 s
    from types import SimpleNamespace as N
    t = N(logic_lines=201, logic_files=[None] * 9, files=[None] * 15, fast=False)
    e = estimate_cost(t, "sonnet", "low", deep_model="opus", fast=False, backend="claude-code")
    assert e["usd_low"] <= 4.87 <= e["usd_high"]
    assert e["minutes_low"] * 60 <= 945 <= e["minutes_high"] * 60
    api = estimate_cost(t, "sonnet", "low", deep_model="opus", fast=False)
    assert api["usd"] < e["usd"]
