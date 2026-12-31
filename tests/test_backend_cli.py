import subprocess
import sys
from pathlib import Path

import pytest

from prtrail.cli import main
from prtrail.replay import load_fixture, play
from prtrail.store import Store

FIXTURE = Path(__file__).parent / "backend_tiny_fixture.json"


@pytest.fixture()
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    return tmp_path


def _seed():
    store = Store()
    fx = load_fixture(FIXTURE)
    sid = store.create_session(fx["initial"], "replay")
    play(store, sid, fx, instant=True)
    store.close()
    return sid


def test_help_runs(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for cmd in ("review", "demo", "open", "sessions", "brief", "export", "questions", "teach", "doctor", "estimate"):
        assert cmd in out


def test_module_entry_help(home):
    src = str(Path(__file__).resolve().parents[1] / "src")
    res = subprocess.run([sys.executable, "-m", "prtrail", "--help"], capture_output=True, text=True,
                         env={"PYTHONPATH": src, "PRTRAIL_HOME": str(home), "PATH": "/usr/bin:/bin"})
    assert res.returncode == 0 and "prtrail" in res.stdout


def test_sessions_list_empty_and_full(home, capsys):
    assert main(["sessions", "list"]) == 0
    assert "No saved reviews" in capsys.readouterr().out
    sid = _seed()
    assert main(["sessions", "list"]) == 0
    out = capsys.readouterr().out
    assert sid in out and "Needs rework" in out


def test_brief_export_questions_teach(home, capsys):
    sid = _seed()
    assert main(["brief", "7", "--findings", "1"]) == 0
    assert "Finding 1 of 1" in capsys.readouterr().out
    assert main(["export", sid, "--format", "md"]) == 0
    assert "## Verdict" in capsys.readouterr().out
    assert main(["questions", sid]) == 0
    assert "Should a failed extraction be retried?" in capsys.readouterr().out
    assert main(["questions", sid, "answer", "1", "yes", "retry"]) == 0
    assert "Verdict is now Needs rework" in capsys.readouterr().out
    assert main(["teach", "No retry loops", "--scope", "user"]) == 0
    assert (home / "learnings.toml").is_file() and "No retry loops" in (home / "learnings.toml").read_text()
    assert main(["sessions", "rm", sid]) == 0
    assert main(["sessions", "rm", sid]) == 1


def test_estimate_without_engine_counts():
    from prtrail.estimate import estimate, format_estimate

    est = estimate("x", model="sonnet", counts=(10, 6, 1200, 300))
    assert est.model == "claude-sonnet-5-6" and est.mode == "full"
    assert 0 < est.usd[0] < est.usd[1]
    text = format_estimate(est, 5.0)
    assert "No model was called" in text and "\u2014" not in text


def test_doctor_runs(home, capsys, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-abcd1234")
    from prtrail import doctor

    code = doctor.main()
    out = capsys.readouterr().out
    assert "ending in ...1234" in out and "sk-test" not in out
    assert code in (0, 1)


def test_estimate_prices_the_disprove_step_on_the_deep_model():
    from prtrail.estimate import estimate, format_estimate

    # Opus checks findings by default only at high effort; below that the walk model does
    low = estimate("x", model="sonnet", counts=(10, 6, 1200, 300))
    assert low.deep_model == "claude-sonnet-5-6"
    est = estimate("x", model="sonnet", effort="high", counts=(10, 6, 1200, 300))
    assert est.deep_model == "claude-opus-5-6"
    same = estimate("x", model="sonnet", effort="high", counts=(10, 6, 1200, 300), deep_model="sonnet")
    assert same.deep_model == "claude-sonnet-5-6"
    assert est.usd[1] > same.usd[1]  # the deeper model costs more, so the estimate says so
    assert "disprove step on claude-opus-5-6" in format_estimate(est)
    opus = estimate("x", model="opus", counts=(10, 6, 1200, 300))
    assert opus.deep_model == "claude-opus-5-6" and "disprove step" not in format_estimate(opus)
