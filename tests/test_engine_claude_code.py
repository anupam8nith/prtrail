"""The Claude Code backend, tested only against the fake ``claude`` in ``fake_claude.py`` (no model call)."""

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from prtrail.engine.backends import BackendError, choose_backend, make_llm
from prtrail.engine.backends import claude_code as cc
from prtrail.engine.gitutil import CodeSource
from prtrail.engine.llm import LLM, CostTracker, LLMError, ToolLog
from prtrail.engine.prompts import REPORT_ANSWER, REPORT_VERDICT

ROOT = Path(__file__).resolve().parents[1]
REAL_HELP_EXCERPT = """Options:
  --allowedTools, --allowed-tools <tools...>
      Comma or space-separated list of tool names to allow
  --effort <level>                      Effort level for the current session
                                        (low, medium, high, xhigh, max)
  --json-schema <schema>                JSON Schema for structured output
  -p, --print                           Print response and exit
  --setting-sources <sources>           Comma-separated list of setting sources
Commands:
  auth                                  Manage authentication
"""


# --------------------------------------------------------------------------
# help parsing and command construction
# --------------------------------------------------------------------------

def test_parse_help_reads_flags_and_effort_choices():
    flags, efforts = cc.parse_help(REAL_HELP_EXCERPT)
    assert {"--allowedTools", "--allowed-tools", "--effort", "--json-schema", "--print", "--setting-sources"} <= flags
    assert efforts == ("low", "medium", "high", "xhigh", "max")
    _, old = cc.parse_help("  --effort <level>   Effort level (low, medium, high)\n")
    assert old == ("low", "medium", "high")


def test_map_effort_uses_the_nearest_supported_level_below():
    assert cc.map_effort("xhigh", ("low", "medium", "high", "xhigh", "max")) == "xhigh"
    assert cc.map_effort("max", ("low", "medium", "high")) == "high"
    assert cc.map_effort("medium", ()) == "medium"
    assert cc.map_effort(None, ("low",)) is None


def _info(flags=None, efforts=("low", "medium", "high", "xhigh", "max")):
    all_flags = set(cc.REQUIRED_FLAGS) | set(cc.OPTIONAL_FLAGS) | {"--tools", "--allowedTools", "--disallowedTools"}
    return cc.ClaudeCodeInfo(path="/x/claude", version="2.1.357", flags=frozenset(flags or all_flags),
                             efforts=efforts, has_auth_status=True)


def _flag(argv, name):
    return argv[argv.index(name) + 1]


def test_command_is_read_only_isolated_and_has_no_bare_on_the_plan():
    argv, skipped = cc.build_command(_info(), model="claude-sonnet-5-6", effort="high", system_prompt="SYS",
                                     schema={"type": "object"}, auth="subscription")
    assert argv[:3] == ["/x/claude", "-p", "--output-format"] and _flag(argv, "--output-format") == "stream-json"
    assert "--verbose" in argv and "--bare" not in argv and skipped == []
    assert _flag(argv, "--tools") == "Read,Grep,Glob"
    for bad in ("Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent"):
        assert bad not in _flag(argv, "--tools").split(",")
        assert bad not in _flag(argv, "--allowedTools").split(",")
        assert bad in _flag(argv, "--disallowedTools").split(",")
    assert _flag(argv, "--permission-mode") == "dontAsk" and _flag(argv, "--permission-prompts") == "none"
    assert _flag(argv, "--setting-sources") == ""
    for f in ("--strict-mcp-config", "--no-session-persistence", "--disable-slash-commands", "--restricted"):
        assert f in argv
    assert "--mcp-config" not in argv
    settings = json.loads(_flag(argv, "--settings"))
    assert settings["disableAllHooks"] is True and settings["permissions"]["blockReadsOutsideWorkingDirectories"]
    assert _flag(argv, "--model") == "claude-sonnet-5-6" and _flag(argv, "--effort") == "high"
    assert _flag(argv, "--system-prompt") == "SYS" and json.loads(_flag(argv, "--json-schema")) == {"type": "object"}
    assert "--max-budget-usd" not in argv
    assert not any("sk-" in a for a in argv)


def test_bare_only_with_an_api_key_and_budget_flag_when_given():
    with pytest.raises(LLMError, match="--auth api-key"):
        cc.build_command(_info(), model="m", effort=None, system_prompt="S", schema=None, auth="subscription", bare=True)
    argv, _ = cc.build_command(_info(), model="m", effort=None, system_prompt="S", schema=None, auth="api-key",
                               bare=True, max_budget_usd=1.5)
    assert "--bare" in argv and _flag(argv, "--max-budget-usd") == "1.50" and "--effort" not in argv


def test_older_cli_skips_optional_flags_and_maps_effort():
    flags = set(cc.REQUIRED_FLAGS) | {"--tools", "--allowedTools", "--disallowedTools", "--effort"}
    argv, skipped = cc.build_command(_info(flags, efforts=("low", "medium", "high")), model="m", effort="max",
                                     system_prompt="S", schema={"type": "object"})
    assert "--json-schema" not in argv and "--restricted" not in argv and _flag(argv, "--effort") == "high"
    assert {"--json-schema", "--restricted", "--permission-prompts", "--disable-slash-commands"} <= set(skipped)


def test_subprocess_env_removes_keys_only_for_the_plan():
    base = {"ANTHROPIC_API_KEY": "sk-ant-secret", "ANTHROPIC_AUTH_TOKEN": "tok", "PATH": "/bin"}
    env, notes = cc.subprocess_env("subscription", base)
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_AUTH_TOKEN" not in env and "removed" in notes[0]
    assert env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1" and env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert base["ANTHROPIC_API_KEY"] == "sk-ant-secret"  # the caller's env is untouched
    env, notes = cc.subprocess_env("auto", base)
    assert env["ANTHROPIC_API_KEY"] == "sk-ant-secret" and "bills that key" in notes[0]
    with pytest.raises(LLMError, match="ANTHROPIC_API_KEY"):
        cc.subprocess_env("api-key", {"PATH": "/bin"})


# --------------------------------------------------------------------------
# stream-json parsing
# --------------------------------------------------------------------------

def _parser(root, log=None, n=40):
    return cc.StreamParser(root=str(root), log=log or ToolLog(), phase="walk", step_id="s1", nlines=lambda rel: n)


def _use(tid, name, inp):
    return json.dumps({"type": "assistant", "message": {"model": "claude-sonnet-5-6", "content": [
        {"type": "tool_use", "id": tid, "name": name, "input": inp}]}})


def _res(tid, content, is_error=False):
    return json.dumps({"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid, "content": content, "is_error": is_error}]}})


def test_read_offsets_become_line_ranges_relative_to_the_worktree(tmp_path):
    (tmp_path / "svc").mkdir()
    (tmp_path / "svc" / "a.py").write_text("x\n" * 40)
    log = ToolLog()
    p = _parser(tmp_path, log)
    # numbered result wins: what Claude Code actually returned
    p.feed(_use("t1", "Read", {"file_path": str(tmp_path / "svc" / "a.py"), "offset": 10, "limit": 5}))
    p.feed(_res("t1", "    10\u2192x\n    11\u2192x\n    12\u2192x\n    13\u2192x\n    14\u2192x"))
    # no numbers in the result: offset and limit, clipped to the file
    p.feed(_use("t2", "Read", {"file_path": "svc/a.py", "offset": 30, "limit": 100}))
    p.feed(_res("t2", [{"type": "text", "text": "(content)"}]))
    # whole file without offset
    p.feed(_use("t3", "Read", {"file_path": "./svc/a.py"}))
    p.feed(_res("t3", "1\tx\n2\tx\n40\tx"))
    reads = [(e.path, e.start, e.end, e.step_id) for e in log.entries if e.tool == "read_file"]
    assert reads == [("svc/a.py", 10, 14, "s1"), ("svc/a.py", 30, 40, "s1"), ("svc/a.py", 1, 40, "s1")]
    assert log.loaded("svc/a.py", 12, step_id="s1") and not log.loaded("svc/a.py", 12, step_id="s2")


def test_paths_outside_the_worktree_are_refused_and_never_counted(tmp_path):
    root = tmp_path / "wt"
    root.mkdir()
    (tmp_path / "secret.py").write_text("k = 1\n")
    (root / "link.py").symlink_to(tmp_path / "secret.py")
    log = ToolLog()
    p = _parser(root, log)
    for i, path in enumerate(["/etc/passwd", "../secret.py", str(root / "link.py"), "~/.ssh/id_rsa", str(root)]):
        p.feed(_use(f"o{i}", "Read", {"file_path": path}))
        p.feed(_res(f"o{i}", "     1\u2192k = 1"))
    p.feed(_use("g", "Grep", {"pattern": "token", "path": "/"}))
    p.feed(_res("g", "/etc/x:1:token"))
    assert not [e for e in log.entries if e.tool == "read_file"]
    assert len([e for e in log.entries if e.tool == "refused"]) == 6 and len(p.refused) == 6
    assert not log.loaded("secret.py", 1) and not log.loaded("../secret.py", 1)


def test_failed_tool_calls_grep_glob_subagents_and_bad_lines(tmp_path):
    log = ToolLog()
    p = _parser(tmp_path, log)
    p.feed(_use("e", "Read", {"file_path": "a.py"}))
    p.feed(_res("e", "Permission denied", is_error=True))
    p.feed(_use("g", "Grep", {"pattern": "def handle", "glob": "**/*.py"}))
    p.feed(_res("g", "workers/extract.py:20:def handle\nworkers/x.py:3:def handle"))
    p.feed(_use("b", "Glob", {"pattern": "**/*.py"}))
    p.feed(_res("b", "a.py\nb.py\nc.py"))
    p.feed(json.dumps({"type": "assistant", "parent_tool_use_id": "toolu_sub", "message": {"content": [
        {"type": "tool_use", "id": "sub", "name": "Read", "input": {"file_path": "a.py"}}]}}))
    p.feed(_res("sub", "     1\u2192x"))
    p.feed("not json at all")
    p.feed(json.dumps({"type": "assistant", "message": {"model": "claude-opus-5-6", "content": [
        {"type": "thinking", "thinking": "Checking the caller."}, {"type": "text", "text": "Looks fine."}]}}))
    kinds = [(e.tool, e.detail, e.end) for e in log.entries]
    assert kinds[0][0] == "denied" and ("grep", "def handle in **/*.py", 2) in kinds and ("list_files", "**/*.py", 3) in kinds
    assert not [e for e in log.entries if e.tool == "read_file"]
    assert p.bad_lines == 1 and p.thinking == ["Checking the caller."] and p.text == "Looks fine."
    assert p.models[-1] == "claude-opus-5-6"


def test_forbidden_tools_in_init_are_detected(tmp_path):
    p = _parser(tmp_path)
    p.feed(json.dumps({"type": "system", "subtype": "init", "tools": ["Read", "Grep", "Glob", "StructuredOutput"]}))
    assert p.forbidden_tools() == []
    p.feed(json.dumps({"type": "system", "subtype": "init", "tools": ["Read", "Bash", "mcp__x__y"]}))
    assert p.forbidden_tools() == ["Bash", "mcp__x__y"]


def test_parse_fenced_json_takes_the_last_object():
    text = 'Plan:\n```json\n{"a": 1}\n```\nFinal:\n```json\n{"verdict": "real"}\n```'
    assert cc.parse_fenced_json(text) == {"verdict": "real"}
    assert cc.parse_fenced_json('{"x": 2}') == {"x": 2}
    assert cc.parse_fenced_json("no json") is None


# --------------------------------------------------------------------------
# calls through the fake CLI
# --------------------------------------------------------------------------

def _llm(tmp_path, **kw):
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    msgs = []
    slept = []
    kw.setdefault("effort", "medium")
    llm = cc.ClaudeCodeLLM(model="sonnet", source=CodeSource(root=str(tmp_path)), tool_log=ToolLog(),
                           costs=CostTracker(budget_usd=5), set_run_message=msgs.append, sleep=slept.append, **kw)
    return llm, msgs, slept


def _ask(llm):
    return llm.call(phase="ask", system="You answer questions. Finish by calling report_answer once.",
                    user="Question: what does a.py do?", output_tool=REPORT_ANSWER)


def test_a_call_returns_structured_data_cost_and_a_safe_command(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-not-leak")
    llm, _, _ = _llm(tmp_path, auth="subscription")
    res = _ask(llm)
    assert res.error == "" and isinstance(res.data, dict) and "answer" in res.data
    assert res.model == "claude-sonnet-5-6" and res.usd == pytest.approx(0.0123)
    assert llm.costs.cost.source == "estimated, from Claude Code"
    pc = llm.costs.cost.by_phase[0]
    assert (pc.phase, pc.tokens_out, pc.cache_read, pc.seconds) == ("ask", 300, 2000, 1.5)
    call = fake_claude.calls()[-1]
    assert call["cwd"] == os.path.realpath(tmp_path) or call["cwd"] == str(tmp_path)
    assert call["env"]["ANTHROPIC_API_KEY"] is None and call["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert not any("sk-ant" in a for a in call["argv"]) and "--bare" not in call["argv"]
    assert call["stdin_chars"] > 10 and "Question: what does a.py do?" not in call["argv"]
    assert "report_answer" in _flag(call["argv"], "--system-prompt")


def test_missing_cli_fails_once_with_a_fix(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_CLAUDE_BIN", str(tmp_path / "nope" / "claude"))
    llm, _, _ = _llm(tmp_path)
    with pytest.raises(LLMError, match="not found; fix:"):
        _ask(llm)
    with pytest.raises(LLMError, match="not found"):
        _ask(llm)


def test_cli_lacking_a_required_flag_says_update(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_HELP", "ancient")
    llm, _, _ = _llm(tmp_path)
    with pytest.raises(LLMError, match="--setting-sources.*claude update"):
        _ask(llm)
    assert fake_claude.calls() == []


def test_old_cli_without_json_schema_parses_a_fenced_block(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_HELP", "old")
    llm, _, _ = _llm(tmp_path, effort="max")
    res = _ask(llm)
    assert res.data and "answer" in res.data
    argv = fake_claude.calls()[-1]["argv"]
    assert "--json-schema" not in argv and _flag(argv, "--effort") == "high"
    assert "```json" in _flag(argv, "--system-prompt")
    assert "--json-schema" in llm.skipped_flags


def test_unsupported_optional_flag_at_run_time_is_dropped_and_retried(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "reject_restricted")
    llm, _, _ = _llm(tmp_path)
    res = _ask(llm)
    assert res.data and len(fake_claude.calls()) == 2
    assert "--restricted" in fake_claude.calls()[0]["argv"] and "--restricted" not in fake_claude.calls()[1]["argv"]


def test_nonzero_exit_and_malformed_output_raise(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "exit_error")
    llm, _, _ = _llm(tmp_path)
    with pytest.raises(LLMError, match="exited with code 3.*something broke"):
        _ask(llm)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "garbage")
    llm, _, _ = _llm(tmp_path)
    with pytest.raises(LLMError, match="no result \\(2 lines were not JSON\\)"):
        _ask(llm)


def test_usage_limit_pauses_with_the_run_message_and_retries(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "limit_once")
    llm, msgs, slept = _llm(tmp_path)
    res = _ask(llm)
    assert res.data and len(fake_claude.calls()) == 2 and slept == [5.0]
    assert any("Rate limited by Claude Code, retrying in" in m and "Progress is saved" in m for m in msgs)
    assert msgs[-1] == ""


def test_usage_limit_far_away_raises_usage_limit_with_the_reset_time(tmp_path, fake_claude, monkeypatch):
    from prtrail.engine.llm import UsageLimitReached

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "limit_far")
    llm, _, slept = _llm(tmp_path)
    with pytest.raises(UsageLimitReached) as ei:
        _ask(llm)
    assert ei.value.reset_at and ei.value.reset_at > time.time() + 3600 and not slept
    assert not llm._fatal  # not a permanent failure: the review pauses and can be resumed


def test_usage_limit_far_away_stops_with_the_reset_time(tmp_path):
    o = cc.RunOutcome(parser=_parser(tmp_path), returncode=1, stderr="", seconds=1.0)
    o.parser.result = {"type": "result", "is_error": True, "result": "Claude AI usage limit reached|4102444800"}
    c = cc.classify(o)
    assert c.kind == "limit" and c.reset_at == 4102444800.0


def test_not_signed_in_is_fatal_with_a_fix_and_stops_further_calls(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "auth_fail")
    llm, _, _ = _llm(tmp_path)
    with pytest.raises(LLMError, match="claude auth login"):
        _ask(llm)
    n = len(fake_claude.calls())
    with pytest.raises(LLMError, match="claude auth login"):
        _ask(llm)
    assert len(fake_claude.calls()) == n


def test_offered_tools_beyond_read_grep_glob_stop_the_call(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "bad_tools")
    llm, _, _ = _llm(tmp_path)
    with pytest.raises(LLMError, match="did not allow \\(Bash, mcp__repo__run\\)"):
        _ask(llm)


def test_missing_structured_output_retries_once_then_reports_an_error(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "schema_bad_once")
    llm, _, _ = _llm(tmp_path)
    assert _ask(llm).data and len(fake_claude.calls()) == 2
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "no_structured")
    llm, _, _ = _llm(tmp_path)
    res = _ask(llm)
    assert res.data is None and "never matched the schema" in res.error


def test_timeout_kills_and_retries_once(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "hang")
    llm, _, slept = _llm(tmp_path, timeout=1.0)
    with pytest.raises(LLMError, match="did not finish within .* twice; fix: set PRTRAIL_CLAUDE_TIMEOUT"):
        _ask(llm)
    assert len(fake_claude.calls()) == 2 and slept == [5.0]


def test_reads_outside_the_worktree_from_the_cli_are_not_counted(tmp_path, fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "outside_read")
    llm, _, _ = _llm(tmp_path)
    llm.call(phase="disprove", system="Finish by calling report_verdict once.", user="claim", output_tool=REPORT_VERDICT)
    assert [e.tool for e in llm.log.entries if e.tool in ("refused", "read_file")] == ["refused", "refused"]


def test_make_llm_and_choose_backend(tmp_path, fake_claude, monkeypatch):
    kw = dict(client=None, model="sonnet", effort="low", source=CodeSource(root=str(tmp_path)), tool_log=ToolLog(),
              costs=CostTracker())
    assert isinstance(make_llm("claude-code", **kw), cc.ClaudeCodeLLM)
    monkeypatch.setenv("PRTRAIL_FAKE_LLM", "1")
    assert isinstance(make_llm("claude-code", **kw), LLM)  # the scripted stand-in still answers
    monkeypatch.delenv("PRTRAIL_FAKE_LLM")
    assert choose_backend(None, env={"ANTHROPIC_API_KEY": "k"})[0] == "api"
    assert choose_backend(None, env={})[0] == "claude-code"
    assert choose_backend("api", env={})[0] == "api"
    monkeypatch.setenv("FAKE_CLAUDE_LOGGED_IN", "0")
    with pytest.raises(BackendError, match="ANTHROPIC_API_KEY is not set.*claude auth login"):
        choose_backend(None, env={})
    with pytest.raises(BackendError, match="--backend api, --backend claude-code or --backend codex"):
        choose_backend("gpt", env={})
    assert fake_claude.calls() == []  # choosing never runs a model


# --------------------------------------------------------------------------
# end to end: a whole review through the fake CLI on PATH
# --------------------------------------------------------------------------

@pytest.fixture
def acme(tmp_path, monkeypatch):
    monkeypatch.setenv("PRTRAIL_HOME", str(tmp_path / "home"))
    path = tmp_path / "acme-docs-api"
    subprocess.run([sys.executable, str(ROOT / "examples" / "make_acme_repo.py"), str(path)], check=True,
                   capture_output=True)
    return path


def test_run_review_with_the_claude_code_backend_end_to_end(acme, fake_claude, monkeypatch):
    from prtrail.emitter import ListEmitter
    from prtrail.engine.hooks import EngineHooks
    from prtrail.engine.pipeline import run_review
    from prtrail.engine.target import resolve_target
    from prtrail.models import ReviewState

    monkeypatch.delenv("PRTRAIL_CLAUDE_BIN")  # found on PATH, like on a Mac
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-must-not-reach-claude")
    t = resolve_target("--local main..feature/async-extraction", cwd=str(acme))
    try:
        state = run_review(t, ListEmitter(), backend="claude-code", backend_options={"auth": "subscription"},
                           sleep=lambda s: None, seed=1)
        st = ReviewState.model_validate(state)
        assert st.run.status == "done" and st.run.backend == "claude-code" and st.steps
        assert all(s.status == "checked" for s in st.steps)
        shown = {(f.file, f.line): f for f in st.findings if f.status in ("confirmed", "potential")}
        assert ("services/jobs.py", 58) in shown and ("workers/extract.py", 22) in shown
        assert st.verdict.label == "Needs rework"
        assert st.coverage.logic_lines_total > 0 and st.coverage.logic_lines_done == st.coverage.logic_lines_total
        m = st.run.manifest
        assert m["backend"] == "claude-code" and m["cli_version"] == "2.1.357" and m["auth"] == "subscription"
        assert os.path.normcase(m["cli_path"]) == os.path.normcase(str(fake_claude.path)) and "--strict-mcp-config" in m["flags"]
        assert m["fake_llm"] is False and m["cost_source"] == "estimated, from Claude Code"
        assert st.cost.source == "estimated, from Claude Code" and st.cost.usd > 0
        assert {p.model for p in st.cost.by_phase} == {"claude-sonnet-5-6"}  # opus checks only at high effort
        assert any("Backend: Claude Code" in n.text for n in st.narration)
        calls = fake_claude.calls()
        assert calls and all(c["cwd"] == os.path.realpath(t.worktree_path) for c in calls)
        assert all(c["env"]["ANTHROPIC_API_KEY"] is None for c in calls)
        assert all(_flag(c["argv"], "--tools") == "Read,Grep,Glob" and "--bare" not in c["argv"] for c in calls)
        # Ask on the stored review uses the session's backend
        n = len(calls)
        ans = EngineHooks().ask(state, "Why is redelivery a problem here?", None)
        assert "via Claude Code" in ans["model"] and len(fake_claude.calls()) == n + 1
    finally:
        t.close()


def test_claude_code_usage_limit_pauses_the_review_with_when_to_resume(acme, fake_claude, monkeypatch):
    from prtrail.emitter import ListEmitter
    from prtrail.engine.pipeline import initial_state, run_review
    from prtrail.engine.target import resolve_target
    from prtrail.models import reduce_events

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "limit_far")
    t = resolve_target("--local main..feature/async-extraction", cwd=str(acme))
    em = ListEmitter()
    try:
        run_review(t, em, backend="claude-code", backend_options={"auth": "subscription"}, sleep=lambda s: None)
    finally:
        t.close()
    st = reduce_events(initial_state(t), em.events)
    run = st["run"]
    assert run["status"] == "paused" and run["phase"] == "paused" and run["stopped"] == "limit"
    assert "Claude Code usage limit reached. It resets at" in run["message"]
    assert f"prtrail resume {st['id']}" in run["message"] and "Resume button" in run["message"]
    assert len(fake_claude.calls()) == 1  # no call after the limit


def test_coverage_counts_reads_logged_from_the_stream(acme, fake_claude, monkeypatch):
    """The walk prompt loads each step's own lines; Claude Code's Read calls add the files it opened."""
    from prtrail.emitter import ListEmitter
    from prtrail.engine import pipeline as P
    from prtrail.engine.target import resolve_target

    seen = []
    real = P.compute_coverage

    def spy(tri, log, *a, **kw):
        seen.append(list(log.entries))
        return real(tri, log, *a, **kw)

    monkeypatch.setattr(P, "compute_coverage", spy)
    t = resolve_target("--local main..feature/async-extraction", cwd=str(acme))
    try:
        P.run_review(t, ListEmitter(), backend="claude-code", sleep=lambda s: None, seed=1)
    finally:
        t.close()
    reads = [e for e in seen[0] if e.tool == "read_file"]
    assert ("events/__init__.py", 1, 12) in {(e.path, e.start, e.end) for e in reads}
    assert all(not e.path.startswith("/") and ".." not in e.path for e in reads)
