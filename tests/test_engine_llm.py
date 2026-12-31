"""The LLM wrapper against the real anthropic SDK with a mocked HTTP transport (no network, no key)."""

import json

import pytest

from prtrail.engine.gitutil import CodeSource
from prtrail.engine.llm import LLM, BudgetExceeded, CostTracker, ToolLog, Tools
from prtrail.engine.prompts import REPORT_VERDICT

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")


def _sse(blocks, stop, n):
    ev = [{"type": "message_start", "message": {"id": f"msg_{n}", "type": "message", "role": "assistant",
                                                "model": "claude-sonnet-5-6", "content": [], "stop_reason": None,
                                                "stop_sequence": None,
                                                "usage": {"input_tokens": 100, "output_tokens": 1,
                                                          "cache_read_input_tokens": 50,
                                                          "cache_creation_input_tokens": 20}}}]
    for i, (name, inp) in enumerate(blocks):
        if name == "thinking":
            ev += [{"type": "content_block_start", "index": i, "content_block": {"type": "thinking", "thinking": "", "signature": ""}},
                   {"type": "content_block_delta", "index": i, "delta": {"type": "thinking_delta", "thinking": inp}},
                   {"type": "content_block_delta", "index": i, "delta": {"type": "signature_delta", "signature": "sig"}},
                   {"type": "content_block_stop", "index": i}]
            continue
        ev += [{"type": "content_block_start", "index": i, "content_block": {"type": "tool_use", "id": f"toolu_{n}_{i}", "name": name, "input": {}}},
               {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": json.dumps(inp)}},
               {"type": "content_block_stop", "index": i}]
    ev += [{"type": "message_delta", "delta": {"stop_reason": stop, "stop_sequence": None}, "usage": {"output_tokens": 40}},
           {"type": "message_stop"}]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in ev)


def _client(handler):
    return anthropic.Anthropic(api_key="sk-test", http_client=anthropic.DefaultHttpxClient(
        transport=httpx2.MockTransport(handler)))


def test_real_sdk_stream_tool_loop_retry_and_cost(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\ny = 2\n")
    bodies = []

    def handler(req):
        bodies.append((dict(req.headers), json.loads(req.content)))
        n = len(bodies)
        if n == 1:
            return httpx2.Response(429, json={"type": "error", "error": {"type": "rate_limit_error", "message": "slow"}},
                                   headers={"retry-after": "1"})
        if n == 2:
            text = _sse([("thinking", "Reading the file first."), ("read_file", {"path": "a.py", "start": 1, "end": 2})], "tool_use", n)
        else:
            text = _sse([("report_verdict", {"verdict": "real", "reason": "ok", "evidence": ["a.py:1"]})], "tool_use", n)
        return httpx2.Response(200, text=text, headers={"content-type": "text/event-stream"})

    log, msgs, slept = ToolLog(), [], []
    costs = CostTracker(budget_usd=1)
    llm = LLM(_client(handler), model="sonnet", effort="medium", source=CodeSource(root=str(tmp_path)), tool_log=log,
              costs=costs, set_run_message=msgs.append, sleep=slept.append)
    res = llm.call(phase="disprove", system="sys", user="claim", output_tool=REPORT_VERDICT, shared_context="ctx")
    assert res.data == {"verdict": "real", "reason": "ok", "evidence": ["a.py:1"]}
    assert res.thinking == ["Reading the file first."]
    assert msgs == ["Rate limited by provider, retrying in 1 s. Progress is saved.", ""] and slept == [1.0]
    assert [(e.tool, e.path, e.start, e.end) for e in log.entries] == [("read_file", "a.py", 1, 2)]
    headers, body = bodies[-1]
    assert headers.get("anthropic-beta") == "server-side-fallback-2026-07-01" and body["fallbacks"] == "default"
    assert body["model"] == "claude-sonnet-5-6" and body["output_config"] == {"effort": "medium"}
    assert body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert body["messages"][0]["content"][0] == {"type": "text", "text": "ctx", "cache_control": {"type": "ephemeral"}}
    assert body["messages"][1]["content"][0]["type"] == "thinking"  # thinking blocks passed back unchanged
    assert body["messages"][2]["content"][0]["type"] == "tool_result"
    # two billed calls: 100 in + 50 cache read + 20 cache write + 40 out each, at Sonnet 5.6 prices
    one = (100 * 2.0 + 50 * 0.10 + 20 * 2.5 + 40 * 10.0) / 1e6
    assert abs(costs.usd - 2 * one) < 1e-9
    assert costs.cost.by_phase[0].phase == "disprove" and costs.cost.by_phase[0].cache_read == 100


def test_budget_stop_and_tool_safety(tmp_path):
    (tmp_path / "a.py").write_text("x = 1\n")
    costs = CostTracker(budget_usd=0.0)
    llm = LLM(_client(lambda r: httpx2.Response(500)), model="claude-sonnet-5-6", effort="low",
              source=CodeSource(root=str(tmp_path)), tool_log=ToolLog(), costs=costs, sleep=lambda s: None)
    with pytest.raises(BudgetExceeded):
        llm.call(phase="walk", system="s", user="u", output_tool=REPORT_VERDICT)
    tools = Tools(CodeSource(root=str(tmp_path)), ToolLog())
    out, err = tools.execute("read_file", {"path": "../../etc/passwd"}, phase="walk", step_id=None)
    assert err and "escapes" in out
    out, err = tools.execute("read_file", {"path": "/etc/passwd"}, phase="walk", step_id=None)
    assert err
    out, err = tools.execute("grep", {"pattern": "x =", "path_glob": "**/*.py"}, phase="walk", step_id=None)
    assert not err and "a.py:1" in out
