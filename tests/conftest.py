"""Shared test setup. No test ever runs the real Claude Code or Codex CLI: ``PRTRAIL_CLAUDE_BIN`` and
``PRTRAIL_CODEX_BIN`` point at paths that do not exist unless a test installs the fake ``claude`` from
``fake_claude.py`` or the fake ``codex`` from ``fake_codex.py``."""

import json
import os
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
SRC = TESTS.parent / "src"


def _install_fake(bindir: Path, name: str, module: str) -> Path:
    """Write the fake CLI ``name`` into ``bindir`` and return the path prtrail should run.

    On macOS and Linux it is a Python script with a shebang. Windows can't run that, so there the fake is
    installed the way npm installs the real ``claude`` and ``codex``: ``name.cmd`` pointing at an ``.exe``.
    That also makes every Windows test go through prtrail's npm shim handling, newlines in arguments included.
    """
    body = (f"import sys\nsys.path.insert(0, {str(SRC)!r})\nsys.path.insert(0, {str(TESTS)!r})\n"
            f"from {module} import main\nsys.exit(main(sys.argv[1:]))\n")
    if os.name != "nt":
        script = bindir / name
        script.write_text(f"#!{sys.executable}\n" + body, encoding="utf-8")
        script.chmod(0o755)
        return script
    try:
        from pip._vendor.distlib.scripts import ScriptMaker
    except ImportError:  # pragma: no cover
        pytest.skip("pip's script launcher is needed to fake a CLI on Windows")
    src = bindir / "_src"
    src.mkdir()
    (src / name).write_text("#!python\n" + body, encoding="utf-8")
    exe_dir = bindir / "node_modules" / f"fake-{name}" / "bin"
    maker = ScriptMaker(str(src), str(exe_dir), add_launchers=True)
    maker.executable = sys.executable
    maker.make(name)
    assert (exe_dir / f"{name}.exe").is_file(), list(exe_dir.iterdir())
    shim = bindir / f"{name}.cmd"
    shim.write_text(f'@ECHO off\r\n"%dp0%\\node_modules\\fake-{name}\\bin\\{name}.exe"   %*\r\n',
                    encoding="utf-8", newline="")
    return shim


@pytest.fixture(autouse=True)
def _no_real_claude(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("PRTRAIL_CLAUDE_BIN", str(tmp_path_factory.getbasetemp() / "no-claude-here" / "claude"))
    monkeypatch.setenv("PRTRAIL_CODEX_BIN", str(tmp_path_factory.getbasetemp() / "no-codex-here" / "codex"))
    for k in ("CODEX_API_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    from prtrail.engine.backends import claude_code, codex

    claude_code._PROBE_CACHE.clear()
    codex._PROBE_CACHE.clear()
    yield
    claude_code._PROBE_CACHE.clear()
    codex._PROBE_CACHE.clear()


class FakeClaude:
    def __init__(self, bindir: Path, log: Path, state: Path) -> None:
        self.bindir = bindir
        self.path = bindir / "claude"
        self.log = log
        self.state = state

    def calls(self) -> list[dict]:
        if not self.log.exists():
            return []
        return [json.loads(x) for x in self.log.read_text(encoding="utf-8").splitlines() if x.strip()]


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    """Install the fake ``claude`` first on PATH (and as PRTRAIL_CLAUDE_BIN) for this test."""
    bindir = tmp_path / "fakebin"
    bindir.mkdir()
    script = _install_fake(bindir, "claude", "fake_claude")
    fc = FakeClaude(bindir, tmp_path / "fake_claude_log.jsonl", tmp_path / "fake_claude_state")
    fc.path = script
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("PRTRAIL_CLAUDE_BIN", str(script))
    monkeypatch.setenv("FAKE_CLAUDE_LOG", str(fc.log))
    monkeypatch.setenv("FAKE_CLAUDE_STATE", str(fc.state))
    for k in ("FAKE_CLAUDE_MODE", "FAKE_CLAUDE_HELP", "FAKE_CLAUDE_LOGGED_IN", "PRTRAIL_FAKE_LLM"):
        monkeypatch.delenv(k, raising=False)
    return fc


class FakeCodex(FakeClaude):
    pass


@pytest.fixture
def fake_codex(tmp_path, monkeypatch):
    """Install the fake ``codex`` first on PATH (and as PRTRAIL_CODEX_BIN) for this test."""
    bindir = tmp_path / "fakecodexbin"
    bindir.mkdir()
    script = _install_fake(bindir, "codex", "fake_codex")
    fc = FakeCodex(bindir, tmp_path / "fake_codex_log.jsonl", tmp_path / "fake_codex_state")
    fc.path = script
    monkeypatch.setenv("PATH", str(bindir) + os.pathsep + os.environ.get("PATH", ""))
    monkeypatch.setenv("PRTRAIL_CODEX_BIN", str(script))
    monkeypatch.setenv("FAKE_CODEX_LOG", str(fc.log))
    monkeypatch.setenv("FAKE_CODEX_STATE", str(fc.state))
    for k in ("FAKE_CODEX_MODE", "FAKE_CODEX_HELP", "FAKE_CODEX_LOGIN", "PRTRAIL_FAKE_LLM"):
        monkeypatch.delenv(k, raising=False)
    return fc
