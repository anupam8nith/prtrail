"""Blockers only: confirmed critical, high and medium findings, in the export and the CLI."""

import json

from prtrail.cli import main
from prtrail.export import blockers_view, export, is_blocker
from prtrail.store import Store

from test_backend_github_post import _state


def test_is_blocker():
    assert is_blocker({"status": "confirmed", "severity": "medium"})
    assert not is_blocker({"status": "confirmed", "severity": "low"})
    assert not is_blocker({"status": "potential", "severity": "critical"})
    assert not is_blocker({"status": "disputed", "severity": "high"})


def test_blockers_view_hides_other_findings_and_their_boxes():
    st = _state()
    st["steps"][0]["boxes"] = [{"kind": "finding", "finding_id": "f5"}, {"kind": "finding", "finding_id": "f1"},
                               {"kind": "intent", "title": "Intent"}]
    view, hidden = blockers_view(st)
    assert [f["id"] for f in view["findings"]] == ["f1", "f2"]
    assert hidden == 2                                       # f4 potential, f5 low (f3 demoted is not counted)
    assert [b.get("finding_id") for b in view["steps"][0]["boxes"]] == ["f1", None]
    assert len(st["findings"]) == 5                          # the stored state is untouched


def test_export_blockers_only_markdown_and_json():
    md = export(_state(), "md", blockers_only=True)
    assert "## Blockers (2)" in md and "2 other findings (potential, disputed or low) left out" in md
    assert "Potential race" not in md and "Low nit" not in md and "Demoted findings" not in md
    data = json.loads(export(_state(), "json", blockers_only=True))
    assert data["blockers_only"] == {"hidden": 2} and len(data["findings"]) == 2
    assert "## Findings (4)" in export(_state(), "md")


def test_cli_export_blockers_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path))
    store = Store()
    sid = store.create_session(_state(), "live")
    store.close()
    assert main(["export", sid, "--blockers-only"]) == 0
    out = capsys.readouterr().out
    assert "## Blockers (2)" in out and "Low nit" not in out
