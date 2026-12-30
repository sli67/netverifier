import json

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage

from evals import codex_model as m

TOOLS = [{"type": "function", "function": {"name": "look", "description": "d", "parameters": {}}}]


def events(*items, usage=None):
    lines = [{"type": "item.completed", "item": i} for i in items]
    return "\n".join(json.dumps(e) for e in [*lines, {"type": "turn.completed", "usage": usage or {}}])


def test_tool_calls_and_usage_are_read_back():
    text = json.dumps({"text": "", "tool_calls": [{"name": "look", "arguments": '{"a": 1}'}, {"name": "look", "arguments": "{"}]})
    final, usage, native, blocked, _ = m.parse(events(
        {"type": "tool_call", "tool": "exec"}, {"type": "agent_message", "text": text},
        usage={"input_tokens": 10, "cached_input_tokens": 4, "output_tokens": 3, "reasoning_output_tokens": 2}))
    reply = m.to_message(final, usage, "x")
    assert not native and blocked == 1
    assert reply.tool_calls[0]["args"] == {"a": 1} and len(reply.invalid_tool_calls) == 1
    assert reply.usage_metadata["total_tokens"] == 13


@pytest.mark.parametrize("item", [{"type": "command_execution"}, {"type": "tool_call", "tool": "shell"}, {"type": "web_search"}])
def test_any_working_native_tool_is_reported(item):
    assert m.parse(events(item))[2]


def test_later_turns_only_append():
    first = [SystemMessage("s"), HumanMessage("u")]
    call = AIMessage("", tool_calls=[{"name": "look", "args": {}, "id": "c1"}])
    end = "\n\nWrite the next assistant message."
    before = m.render(first, TOOLS).removesuffix(end)
    after = m.render([*first, call, ToolMessage("r", tool_call_id="c1")], TOOLS)
    assert after.startswith(before) and "result of tool call c1\nr" in after


def test_the_sandbox_mounts_no_project_files(tmp_path):
    args = m.sandbox(tmp_path)
    sources = [args[i + 1] for i, a in enumerate(args) if a in ("--bind", "--ro-bind")]
    allowed = ("/usr", "/etc", "/mnt/wsl", "/run", str(m.STATE), str(tmp_path))
    assert all(s.startswith(allowed) for s in sources)


@pytest.mark.parametrize("bad, works", [(1, True), (m.NATIVE_RETRIES, True), (m.NATIVE_RETRIES + 1, False)])
def test_a_reply_made_with_a_native_tool_is_asked_for_again(monkeypatch, bad, works):
    good = events({"type": "agent_message", "text": '{"text": "ok", "tool_calls": []}'})
    used = events({"type": "tool_call", "tool": "wait"}, {"type": "agent_message", "text": '{"text": "no", "tool_calls": []}'})
    outputs = iter([used] * bad + [good])
    prompts = []

    def fake(command, input, **kwargs):
        prompts.append(input)
        return m.subprocess.CompletedProcess(command, 0, next(outputs), "")

    monkeypatch.setattr(m.subprocess, "run", fake)
    if works:
        reply = m.CodexChat().generate([[HumanMessage("u")]]).generations[0][0]
        assert reply.text == "ok" and reply.generation_info["discarded_replies"] == ["tool_call wait"] * bad
        assert len(set(prompts)) == 1
    else:
        with pytest.raises(m.CodexNativeTool, match="wait"):
            m.CodexChat().invoke("u")


def test_an_empty_reply_is_asked_for_again_but_a_used_up_plan_is_not(monkeypatch):
    good = events({"type": "agent_message", "text": '{"text": "ok"}'})
    outputs = iter(["", good])
    monkeypatch.setattr(m.subprocess, "run", lambda command, **kwargs: m.subprocess.CompletedProcess(command, 0, next(outputs), "stream lost"))
    reply = m.CodexChat().generate([[HumanMessage("u")]]).generations[0][0]
    assert reply.text == "ok" and reply.generation_info["empty_replies"] == 1
    spent = json.dumps({"type": "error", "message": "You have hit your usage limit"})
    monkeypatch.setattr(m.subprocess, "run", lambda command, **kwargs: m.subprocess.CompletedProcess(command, 1, spent, ""))
    with pytest.raises(m.CodexLimit):
        m.CodexChat().invoke("u")


@pytest.mark.parametrize("message", ["flagged as potentially violating our usage policy", "stream disconnected before completion: Request blocked."])
def test_a_request_the_provider_declines_is_sent_only_once(monkeypatch, message):
    declined = json.dumps({"type": "turn.failed", "error": {"message": message}})
    sent = []
    monkeypatch.setattr(m.subprocess, "run", lambda command, **kwargs: sent.append(1) or m.subprocess.CompletedProcess(command, 1, declined, ""))
    with pytest.raises(m.CodexRefused):
        m.CodexChat().invoke("u")
    assert len(sent) == 1
