"""The recorded fixtures replay into valid, internally consistent reviews."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

from prtrail.models import Event, ReviewState, apply_event, reduce_events

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "src" / "prtrail" / "fixtures"
NAMES = ["acme_docs_api_412.json", "acme_billing_77.json"]


def _load(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _final(name: str) -> ReviewState:
    data = _load(name)
    return ReviewState.model_validate(reduce_events(data["initial"], data["events"]))


def _import_example(module: str):
    path = ROOT / "examples" / f"{module}.py"
    spec = importlib.util.spec_from_file_location(module, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module] = mod
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def acme_repo(tmp_path_factory):
    make = _import_example("make_acme_repo")
    path = tmp_path_factory.mktemp("repo") / "acme-docs-api"
    info = make.make_repo(path)
    return make, path, info


@pytest.mark.parametrize("name", NAMES)
def test_every_event_validates_and_state_stays_valid(name):
    data = _load(name)
    ReviewState.model_validate(data["initial"])
    state = json.loads(json.dumps(data["initial"]))
    for i, raw in enumerate(data["events"]):
        ev = Event.model_validate(raw)
        assert ev.op in ("set", "upsert", "append", "merge")
        apply_event(state, ev)
        # every edge must point at nodes that already exist when it is drawn
        node_ids = {n["id"] for n in state.get("flow", {}).get("nodes", [])}
        for edge in state.get("flow", {}).get("edges", []):
            assert edge["source"] in node_ids and edge["target"] in node_ids, (i, edge)
    ReviewState.model_validate(state)


@pytest.mark.parametrize("name", NAMES)
def test_references_are_consistent(name):
    st = _final(name)
    steps = {s.id for s in st.steps}
    nodes = {n.id for n in st.flow.nodes}
    findings = {f.id for f in st.findings}
    entries = {e.id for e in st.entrypoints}
    questions = {q.id for q in st.questions}
    for f in st.findings:
        assert f.step_id in steps, f.id
    for n in st.flow.nodes:
        assert set(n.finding_ids) <= findings, n.id
        assert n.step_id is None or n.step_id in steps, n.id
    for s in st.steps:
        assert s.node_id is None or s.node_id in nodes, s.id
        assert s.entrypoint_id is None or s.entrypoint_id in entries, s.id
        assert s.status == "checked", s.id
        assert s.start_line <= s.end_line
        assert len(s.code.split("\n")) == s.end_line - s.start_line + 1, s.id
        for line in s.highlight_lines:
            assert s.start_line <= line <= s.end_line, (s.id, line)
        for box in s.boxes:
            assert box.finding_id is None or box.finding_id in findings
    assert [s.index for s in st.steps] == list(range(1, len(st.steps) + 1))
    for q in st.questions:
        assert set(q.affects) <= findings
    assert set(st.verdict.waiting_on) <= questions
    assert [n.seq for n in st.narration] == list(range(1, len(st.narration) + 1))
    assert all(f.review_status in ("done", "skipped") for f in st.files)
    assert st.run.status == "done" and st.run.phase == "done" and st.run.message == ""
    assert st.coverage.logic_ratio >= st.coverage.threshold


@pytest.mark.parametrize("name", NAMES)
def test_house_rules(name):
    text = (FIXTURES / name).read_text(encoding="utf-8")
    assert "\u2014" not in text and "\u2013" not in text
    assert "opus-5-5" not in text and "Opus 5.5" not in text and "sonnet-5-5" not in text


def test_412_story_and_pacing():
    data = _load("acme_docs_api_412.json")
    events = data["events"]
    assert 80 <= len(events) <= 150
    total = sum(e["delay_ms"] for e in events) / 1000
    assert 60 <= total <= 90
    phases = [e["value"]["phase"] for e in events if e["op"] == "merge" and e["path"] == "run"
              and "phase" in e["value"]]
    for p in ["fetch", "triage", "entrypoints", "walk", "disprove", "anchor", "whole_picture", "verdict", "done"]:
        assert p in phases, p
    assert phases == sorted(phases, key=phases.index)  # no phase repeats out of order
    messages = [e["value"]["message"] for e in events if e["op"] == "merge" and "message" in e["value"]]
    assert "Rate limited by provider, retrying in 40 s. Progress is saved." in messages
    labels = [e["value"]["label"] for e in events if e["op"] == "set" and e["path"] == "verdict"]
    assert labels[0] == "Merge after fixes"
    assert labels.index("Needs rework") > labels.index("Merge after fixes")
    statuses = {}
    for e in events:
        if e["op"] == "upsert" and e["path"] == "files":
            statuses.setdefault(e["value"]["path"], []).append(e["value"]["review_status"])
    assert statuses["workers/extract.py"] == ["queued", "analysing", "done"]
    assert 20 <= sum(1 for e in events if e["path"] == "narration") <= 40


def test_412_final_review():
    st = _final("acme_docs_api_412.json")
    assert st.id == "acme-docs-api-412" and st.run.model == "claude-sonnet-5-6"
    assert st.run.mode == "replay" and st.run.effort == "medium"
    assert [g.status for g in st.pr.goals] == ["partly", "achieved"]
    shown = [f for f in st.findings if f.status != "demoted"]
    demoted = [f for f in st.findings if f.status == "demoted"]
    assert [(f.id, f.status, f.severity, f.confidence) for f in sorted(shown, key=lambda f: f.n)] == [
        ("f1", "potential", "high", 0.78),
        ("f2", "confirmed", "high", 0.91),
        ("f3", "confirmed", "medium", 0.86),
    ]
    assert {f.title for f in demoted} == {"Unbounded retry loop", "Missing auth on route"}
    for f in st.findings:
        assert f.quote and f.chain and f.disprove_by and f.evidence and f.checks_passed and f.better_way
    assert all(f.demoted_reason for f in demoted)
    assert "config/queue.yaml:9" in next(f for f in demoted if "retry" in f.title).demoted_reason
    assert "routes/__init__.py:12" in next(f for f in demoted if "auth" in f.title).demoted_reason
    assert len(st.steps) == 7
    assert any("already the simple way" in b.body for s in st.steps for b in s.boxes)
    assert any(e.inferred for e in st.flow.edges)
    assert {"n_jobs_insert", "n_reconcile"} <= {n.id for n in st.flow.nodes if n.kind == "context"}

    q = st.questions[0]
    assert q.status == "open" and q.affects == ["f2"]
    assert q.options == ["Yes, retry", "No, fail once", "Don't know"]
    assert st.verdict.label == "Needs rework" and st.verdict.provisional
    assert st.verdict.waiting_on == ["q1"] and st.verdict.previous == "Merge after fixes"
    unknowns = {u.question: u.status for u in st.unknowns}
    assert unknowns["Can the mobile app handle a 202 with no job link?"] == "open"
    assert unknowns["Largest document size expected"] == "not_asked"

    impl, simpl = st.scores.implementation, st.scores.simplicity
    assert impl.value == 58 and impl.cap == 60 and 22 <= len(impl.checks) <= 28
    assert {c.passed for c in impl.checks} == {True, False, None}
    assert 100 - sum(c.weight for c in impl.checks if c.passed is False) == impl.value
    assert simpl.value == 81
    for key in ("complexity_delta", "functions_touched", "new_dependencies", "longest_function"):
        assert key in simpl.metrics
    assert round(st.cost.usd, 2) == 1.84 and st.cost.seconds == 372
    assert round(sum(p.usd for p in st.cost.by_phase), 2) == 1.84
    assert 0.9 <= st.coverage.logic_ratio < 1.0 and st.coverage.gaps
    assert st.coverage.gaps[0].path == "services/billing_legacy.py"


def test_412_matches_sample_repo(acme_repo):
    make, path, info = acme_repo
    st = _final("acme_docs_api_412.json")
    assert st.pr.base_sha == info["base_sha"] and st.pr.head_sha == info["head_sha"]
    for s in st.steps:
        lines = make.head_file(path, s.file).split("\n")
        assert s.code == "\n".join(lines[s.start_line - 1:s.end_line]), s.id
    for f in st.findings:
        lines = make.head_file(path, f.file).split("\n")
        assert f.quote.strip() in lines[f.line - 1], f.id
    for n in st.flow.nodes:
        if n.file and n.line:
            assert len(make.head_file(path, n.file).split("\n")) >= n.line, n.id
    queue = make.head_file(path, "config/queue.yaml").split("\n")
    assert queue[3] == "delivery: at-least-once" and queue[8].strip() == "max_retries: 3"
    routes = make.head_file(path, "routes/__init__.py").split("\n")
    assert "require_user" in routes[11]
    # every changed file in the repo is in the review, with the real line counts
    import subprocess
    numstat = subprocess.run(["git", "-C", str(path), "diff", "--numstat", "main", make.FEATURE_BRANCH],
                             check=True, capture_output=True, text=True).stdout.splitlines()
    real = {row.split("\t")[2]: (int(row.split("\t")[0]), int(row.split("\t")[1])) for row in numstat}
    assert {f.path: (f.additions, f.deletions) for f in st.files} == real


def test_repo_shas_are_stable(acme_repo, tmp_path):
    make, _, info = acme_repo
    again = make.make_repo(tmp_path / "again")
    assert (again["base_sha"], again["head_sha"]) == (info["base_sha"], info["head_sha"])


def test_fixture_is_up_to_date(acme_repo):
    build = _import_example("build_fixture")
    out = build.build_all(str(acme_repo[1].parent / "rebuild"))
    for name in NAMES:
        assert out[name] == _load(name), f"{name} is stale: run python examples/build_fixture.py"


def test_billing_77_fast_path():
    st = _final("acme_billing_77.json")
    assert st.verdict.label == "Merge" and not st.verdict.provisional
    assert len(st.files) == 2 and len(st.steps) == 2
    assert [f for f in st.findings if f.status != "demoted"] == []
    assert len([f for f in st.findings if f.status == "demoted"]) == 1
    assert st.scores.simplicity.value >= 90
    assert st.run.manifest.get("path") == "fast"
