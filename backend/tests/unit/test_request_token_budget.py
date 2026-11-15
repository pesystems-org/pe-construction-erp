"""_enforce_request_budget: whole-request token ceiling for chat calls.

Regression guard for the measured HTTP 400 "request (40091 tokens) exceeds
the available context size (32768)": per-item caps could not bound the total
(77 tool schemas + system prompt ~31.6k tokens on the local endpoint), so
the guard stubs oldest tool results then drops oldest plain history before
every provider call.
"""

import json

from app.modules.erp_chat import service as svc


def _service(system_chars: int = 1000):
    s = object.__new__(svc.ERPChatService)
    s._system_prompt = "s" * system_chars
    return s


def _chars(messages):
    return sum(len(json.dumps(m, ensure_ascii=False, default=str)) for m in messages)


def test_under_budget_untouched():
    s = _service()
    msgs = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    out = s._enforce_request_budget("openai", list(msgs))
    assert out == msgs


def test_stubs_oldest_tool_results_first(monkeypatch):
    monkeypatch.setenv("ERPCHAT_REQUEST_TOKEN_BUDGET", "1200")
    s = _service(system_chars=200000)  # forces excess no matter what
    tool_msg = {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": json.dumps({"data": "x" * 90000}),
    }
    assistant_tc = {"role": "assistant", "content": None, "tool_calls": [{"id": "call_1"}]}
    msgs = [
        {"role": "user", "content": "q"},
        assistant_tc,
        tool_msg,
        {"role": "assistant", "content": "final"},
    ]
    out = s._enforce_request_budget("openai", msgs)
    # tool_call_id pairing preserved; content replaced by the stub
    tool_out = next(m for m in out if m.get("tool_call_id") == "call_1")
    assert "_omitted" in tool_out["content"]
    assert len(tool_out["content"]) < 300
    # assistant tool_calls message and last message survive
    assert any(m is assistant_tc for m in out)
    assert out[-1]["content"] == "final"


def test_drops_oldest_plain_history_keeps_last(monkeypatch):
    monkeypatch.setenv("ERPCHAT_REQUEST_TOKEN_BUDGET", "1200")
    s = _service(system_chars=200000)
    msgs = [
        {"role": "user", "content": "old1 " + "x" * 90000},
        {"role": "assistant", "content": "old2 " + "y" * 90000},
        {"role": "user", "content": "the actual question"},
    ]
    out = s._enforce_request_budget("openai", msgs)
    assert out[-1]["content"] == "the actual question"
    assert all("old1" not in m.get("content", "") for m in out)


def test_estimate_fits_real_floor():
    """The measured floor (~117.7k chars) must fit the ollama budget."""
    budget = svc._request_token_budget("ollama")
    floor_chars = 117690
    assert floor_chars / svc._CHARS_PER_TOKEN_EST < budget
