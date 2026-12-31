"""Windows-safe child processes: UTF-8 text, a liveness check that sends nothing, npm shims run directly."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

from prtrail import cli, procutil
from prtrail.engine import gitutil, rerun

NPM_NEW = '@ECHO off\r\n"%dp0%\\node_modules\\@anthropic-ai\\claude-code\\bin\\claude.exe"   %*\r\n'
NPM_OLD = ('IF EXIST "%dp0%\\node.exe" (\r\n  SET "_prog=%dp0%\\node.exe"\r\n)\r\n'
           '"%_prog%"  "%dp0%\\node_modules\\@anthropic-ai\\claude-code\\cli.js" %*\r\n')


@pytest.mark.parametrize("text,rel,want_node", [(NPM_NEW, "bin/claude.exe", False), (NPM_OLD, "cli.js", True)])
def test_npm_shims_resolve_to_the_program_they_start(tmp_path, text, rel, want_node):
    shim = tmp_path / "claude.cmd"
    shim.write_text(text, encoding="utf-8")
    target = tmp_path / "node_modules" / "@anthropic-ai" / "claude-code" / rel
    target.parent.mkdir(parents=True)
    target.write_text("", encoding="utf-8")
    got = procutil.resolve_shim(str(shim), which=lambda n: "/usr/bin/node")
    assert got == (["/usr/bin/node", str(target)] if want_node else [str(target)])
    assert procutil.resolve_shim(str(target)) is None


def test_direct_argv_only_rewrites_shims_on_windows(tmp_path):
    shim = tmp_path / "codex.cmd"
    shim.write_text('@ECHO off\r\n"%dp0%\\bin\\codex.exe" %*\r\n', encoding="utf-8")
    exe = tmp_path / "bin" / "codex.exe"
    exe.parent.mkdir()
    exe.write_text("", encoding="utf-8")
    prompt = "line one\nline two with % and ^ and &"
    argv = [str(shim), "--system-prompt", prompt]
    assert procutil.direct_argv(argv, platform="win32") == [str(exe), "--system-prompt", prompt]
    assert procutil.direct_argv(argv, platform="darwin") == argv
    assert procutil.direct_argv(["claude", "-p"], platform="win32") == ["claude", "-p"]
    assert procutil.direct_argv([], platform="win32") == []


def test_pid_alive_sends_nothing_and_tells_running_from_gone():
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert procutil.pid_alive(p.pid)
        assert p.poll() is None, "the liveness check must not stop or interrupt the process"
    finally:
        p.kill()
        p.wait()
    assert not procutil.pid_alive(p.pid)
    assert procutil.pid_alive(os.getpid())
    for bad in ("x", None, 0, -3):
        assert not procutil.pid_alive(bad)


def test_cli_and_rerun_use_the_safe_check(monkeypatch):
    seen = []
    monkeypatch.setattr(cli, "pid_alive", lambda pid: seen.append(("cli", pid)) or True)
    monkeypatch.setattr(rerun, "pid_alive", lambda pid: seen.append(("rerun", pid)) or False)
    assert cli._pid_alive(42) is True and rerun._pid_alive(43) is False
    assert seen == [("cli", 42), ("rerun", 43)]


def test_git_and_gh_output_is_read_as_utf8(monkeypatch, tmp_path):
    calls = []

    def fake_run(cmd, **kw):
        calls.append(kw)
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(gitutil.subprocess, "run", fake_run)
    gitutil.run_git(["status"], tmp_path)
    gitutil.run_gh(["api", "user"], input="caf\u00e9 \u2192 done")
    assert all(kw.get("encoding") == "utf-8" and kw.get("errors") == "replace" for kw in calls)


def test_git_reads_non_ascii_file_content(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="T",
               GIT_COMMITTER_EMAIL="t@example.com")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    text = "price = 5  # \u20ac five, \u2713 checked, \u65e5\u672c\n"
    (repo / "a.py").write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "x"], cwd=repo, check=True, env=env)
    assert gitutil.run_git(["show", "HEAD:a.py"], repo) == text


def test_safe_console_replaces_what_the_code_page_lacks():
    code = ("import io, sys\nfrom prtrail import procutil\n"
            "sys.stdout = io.TextIOWrapper(io.BytesIO(), encoding='cp1252')\n"
            "procutil.safe_console()\nprint('\u2713 ok')\nsys.stdout.flush()\n"
            "sys.__stdout__.write(sys.stdout.buffer.getvalue().decode('cp1252'))\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, encoding="utf-8", timeout=30,
                       env={**os.environ, "PYTHONPATH": os.path.join(os.path.dirname(__file__), "..", "src")})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "? ok"
