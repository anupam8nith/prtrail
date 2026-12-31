"""`prtrail rerun` and `prtrail compare` through the CLI with the scripted stand-in (PRTRAIL_FAKE_LLM=1)."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from prtrail import cli
from prtrail.store import Store

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def acme_repo(tmp_path_factory):
    path = tmp_path_factory.mktemp("acme") / "docs-api"
    subprocess.run([sys.executable, str(ROOT / "examples" / "make_acme_repo.py"), str(path)], check=True,
                   capture_output=True)
    return path


@pytest.fixture()
def reviewed(tmp_path, monkeypatch, acme_repo):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    monkeypatch.setenv("PRTRAIL_FAKE_LLM_DELAY", "0")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    from prtrail.engine.pipeline import initial_state, run_review
    from prtrail.engine.target import resolve_target

    t = resolve_target("--local main..feature/async-extraction", cwd=str(acme_repo))
    store = Store()
    sid = store.create_session(initial_state(t), "live")
    run_review(t, store.emitter(sid), sleep=lambda s: None)
    store.close()
    return sid


def test_rerun_and_compare_through_the_cli(reviewed, capsys):
    sid = reviewed
    assert cli.main(["compare", sid]) == 1
    assert "No second opinion yet" in capsys.readouterr().out
    assert cli.main(["rerun", sid, "--yes"]) == 0
    out = capsys.readouterr().out
    assert "Run B: claude-opus-5-6" in out and "roughly doubles this review's cost" in out
    assert "Both found (2)" in out and "Settled by a cross-check (1)" in out and "Only Opus 5.6 (run B) (1)" in out
    assert "Real disagreement" in out and "\u2014" not in out
    st = Store().get_state(sid)
    c = st["compare"]
    assert c["counts"] == {"both": 2, "only_a": 0, "only_b": 1, "settled": 1}
    renamed = next(i for i in c["items"] if i["group"] == "both" and i["file"] == "services/jobs.py")
    b_title = next(f["title"] for f in st["other_runs"]["B"]["findings"] if f["id"] == renamed["b"])
    assert b_title == "Job event published inside the open transaction"
    assert any("PRTRAIL_FAKE_LLM=1" in n["text"] for n in st["other_runs"]["B"]["narration"])
    assert cli.main(["compare", sid]) == 0
    assert "Reconciled verdict" in capsys.readouterr().out
    assert cli.main(["compare", sid, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "done"


def test_rerun_refuses_a_replayed_demo(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(cli, "serve", lambda *a, **k: 0)
    assert cli.main(["demo", "--instant", "--no-open"]) == 0
    capsys.readouterr()
    assert cli.main(["rerun", "412", "--yes"]) == 2
    assert "replayed sample" in capsys.readouterr().err
