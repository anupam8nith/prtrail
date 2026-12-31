"""Anchoring, verdict rules, finding budget, confidence, scores and pricing."""

from prtrail.engine.anchor import anchor_quote
from prtrail.engine.pricing import cost_usd, estimate_cost, resolve_model
from prtrail.engine.scoring import (IMPLEMENTATION_CHECKS, auto_checks, function_metrics, implementation_score,
                                    local_metrics, simplicity_score)
from prtrail.engine.verdict import confidence_from_signals, rank_and_budget, recompute_verdict

CODE = """def create_job(doc):
    with db.transaction():
        job = jobs.insert(doc)
        events.publish("job.created", job.id)
    return job


def other():
    events.publish("job.created", 2)
"""


def test_anchor_exact_whitespace_fuzzy_and_unanchored():
    a = anchor_quote(CODE, 'events.publish("job.created", job.id)')
    assert (a.line, a.end_line, a.method) == (4, 4, "normalized")
    multi = anchor_quote(CODE, "with db.transaction():\n  job = jobs.insert(doc)")  # different indentation
    assert (multi.line, multi.end_line) == (2, 3)
    numbered = anchor_quote(CODE, '    4 | events.publish("job.created", job.id)')
    assert numbered.line == 4
    fuzzy = anchor_quote(CODE, 'events.publsh("job.created", job.id)')
    assert fuzzy.line == 4 and fuzzy.method == "fuzzy"
    hinted = anchor_quote(CODE, 'events.publish("job.created"', hint=(8, 9))
    assert hinted.line == 9
    assert not anchor_quote(CODE, "redis.delete(key)").anchored
    assert not anchor_quote(None, "x").anchored


def _f(i, sev, status, conf=0.8, **kw):
    return dict(id=f"f{i}", n=0, title=f"t{i}", severity=sev, status=status, confidence=conf, file="a.py", line=i, **kw)


COV_OK = {"logic_lines_done": 95, "logic_lines_total": 100, "threshold": 0.9}


def test_verdict_rules_in_order():
    st = lambda fs, cov=COV_OK, **kw: dict(findings=fs, coverage=cov, **kw)
    assert recompute_verdict(st([_f(1, "high", "confirmed")], {"logic_lines_done": 80, "logic_lines_total": 100,
                                                                "threshold": 0.9}))["label"] == "Can't judge"
    assert recompute_verdict(st([_f(1, "high", "confirmed")]))["label"] == "Needs rework"
    assert recompute_verdict(st([_f(1, "critical", "confirmed")]))["label"] == "Needs rework"
    assert recompute_verdict(st([_f(1, "high", "potential")]))["label"] == "Merge after fixes"
    assert recompute_verdict(st([_f(1, "high", "disputed")]))["label"] == "Merge after fixes"
    assert recompute_verdict(st([_f(1, "medium", "confirmed")]))["label"] == "Merge after fixes"
    assert recompute_verdict(st([_f(1, "medium", "potential"), _f(2, "low", "confirmed")]))["label"] == "Merge"
    assert recompute_verdict(st([_f(1, "high", "demoted")]))["label"] == "Merge"
    assert recompute_verdict(st([]))["label"] == "Merge"
    assert recompute_verdict(st([], {}))["label"] == "Merge"  # no logic lines: nothing to fail coverage


def test_verdict_provisional_and_change_tracking():
    q = {"id": "q1", "text": "Retry?", "status": "open", "affects": ["f1"]}
    v = recompute_verdict(dict(findings=[_f(1, "high", "confirmed")], coverage=COV_OK, questions=[q]))
    assert v["label"] == "Needs rework" and v["provisional"] and v["waiting_on"] == ["q1"]
    unrelated = dict(q, affects=["f9"])
    v2 = recompute_verdict(dict(findings=[_f(1, "high", "confirmed")], coverage=COV_OK, questions=[unrelated]))
    assert not v2["provisional"]
    answered = dict(q, status="answered")
    v3 = recompute_verdict(dict(findings=[_f(1, "high", "confirmed")], coverage=COV_OK, questions=[answered]))
    assert not v3["provisional"]
    prev = {"label": "Merge after fixes", "rule": "x"}
    v4 = recompute_verdict(dict(findings=[_f(1, "high", "confirmed")], coverage=COV_OK, verdict=prev))
    assert v4["previous"] == "Merge after fixes" and v4["change_reason"]
    v5 = recompute_verdict(dict(findings=[], coverage=COV_OK, verdict={"label": "Pending"}))
    assert v5["previous"] is None


def test_rank_and_budget_keeps_confirmed_highs():
    fs = [_f(i, "low", "confirmed", 0.9) for i in range(1, 9)] + [_f(20, "high", "potential", 0.5)]
    keep, over = rank_and_budget(fs, budget=3)
    assert keep[0]["id"] == "f20" and len(keep) == 3 and len(over) == 6
    assert [f["n"] for f in keep] == [1, 2, 3] and all(f["n"] == 0 for f in over)
    many_high = [_f(i, "high", "confirmed", 0.9) for i in range(1, 6)]
    keep2, over2 = rank_and_budget(many_high, budget=2)
    assert len(keep2) == 5 and not over2


def test_confidence_comes_from_signals():
    hi, band = confidence_from_signals(survived_disprove=True, votes=(3, 3), tool_evidence=2, anchored=True,
                                       disprove_verdict="real")
    assert band == "high" and hi >= 0.8
    _, b2 = confidence_from_signals(survived_disprove=True, anchored=False, disprove_verdict="real")
    assert b2 == "low"
    lo, b3 = confidence_from_signals(survived_disprove=False)
    assert b3 == "low" and lo < 0.3
    mid, b4 = confidence_from_signals(survived_disprove=True, anchored=True, disprove_verdict="likely_real")
    assert b4 == "medium"


def test_implementation_score_caps_and_evidence_rule():
    yes = {c.id: {"passed": True, "evidence": "a.py:1"} for c in IMPLEMENTATION_CHECKS}
    clean = implementation_score(findings=[], goals=[], answers=yes, auto={})
    assert clean["value"] == 100 and clean["cap"] is None
    high = implementation_score(findings=[_f(1, "high", "confirmed")], goals=[], answers=yes, auto={})
    assert high["value"] == 60 and high["cap"] == 60
    crit = implementation_score(findings=[_f(1, "critical", "confirmed")], goals=[], answers=yes, auto={})
    assert crit["value"] == 40
    missed = implementation_score(findings=[], goals=[{"id": "g1", "status": "missed"}], answers=yes, auto={})
    assert missed["value"] == 50 and "goal" in missed["cap_reason"]
    no_ev = dict(yes, retries_safe={"passed": False, "evidence": "seems risky"})
    s = implementation_score(findings=[], goals=[], answers=no_ev, auto={})
    chk = next(c for c in s["checks"] if c["id"] == "retries_safe")
    assert chk["passed"] is None and s["value"] == 100
    with_ev = dict(yes, retries_safe={"passed": False, "evidence": "workers/extract.py:22"})
    s2 = implementation_score(findings=[], goals=[], answers=with_ev, auto={})
    assert s2["value"] < 100 and s2["deductions"][0]["text"].startswith("Retries")
    auto = auto_checks(findings=[_f(1, "high", "confirmed")], goals=[], test_files_changed=0, logic_files_changed=2,
                       major_bumps=[], generated_without_source=[], unreached=["orphan()"])
    assert auto["no_high"]["passed"] is False and auto["tests_cover"]["passed"] is False
    assert auto["wired"]["passed"] is False
    q = implementation_score(findings=[_f(1, "high", "confirmed")], goals=[], answers=yes,
                             auto=auto, open_question_findings={"f1"})
    assert q["range_note"]


def test_simplicity_metrics_and_score():
    base = "def f(x):\n    return x\n"
    head = ("def f(x):\n    if x:\n        for i in range(x):\n            if i and x:\n                return i\n"
            "    return x\n")
    m = function_metrics(head)["f"]
    assert m["complexity"] >= 5 and m["nesting"] == 3
    lm = local_metrics({"a.py": [2, 3, 4, 5]}, lambda p: base, lambda p: head, new_dependencies=1)
    assert lm["complexity_delta"] == m["complexity"] and lm["functions_touched"] == 1
    assert lm["local_score"] < 100
    s = simplicity_score(metrics=lm, answers={"no_duplication": {"passed": True, "evidence": "a.py:1"}})
    assert s["value"] is not None and "complexity +" in s["summary"] and "1 new dependencies" in s["summary"]
    only_local = simplicity_score(metrics=lm, answers={})
    assert only_local["value"] == lm["local_score"]


def test_pricing_and_estimate():
    assert resolve_model("sonnet") == "claude-sonnet-5-6"
    assert resolve_model("opus") == "claude-opus-5-6"
    assert abs(cost_usd("claude-sonnet-5-6", input_tokens=1_000_000, output_tokens=100_000, cache_read=1_000_000)
               - (2.0 + 1.0 + 0.10)) < 1e-9

    class T:
        files = [object()] * 12
        logic_files = [object()] * 8
        logic_lines = 1200
        fast = False
    e = estimate_cost(T(), "claude-sonnet-5-6", "medium")
    assert e["usd_low"] < e["usd"] < e["usd_high"] and e["steps"] > 10 and e["mode"] == "full"
    hi = estimate_cost(T(), "claude-sonnet-5-6", "high")
    assert hi["usd"] > e["usd"]
