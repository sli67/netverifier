import json

import httpx
import pytest

from evals import openrouter_model as m
from evals.codex_model import CodexLimit, CodexRefused
from evals.run import Budget

REPLY = {"id": "1", "object": "chat.completion", "created": 1, "model": "x/y", "choices": [
    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 100, "completion_tokens": 5, "total_tokens": 105, "cost": 0.002, "prompt_tokens_details": {"cached_tokens": 80}}}


def talk(monkeypatch, *answers, **kwargs):
    """A chat whose server gives these (status, body) answers in turn, and the requests it received."""
    monkeypatch.setattr(m.time, "sleep", lambda s: None)
    sent, queue = [], list(answers)

    def serve(request):
        sent.append(request)
        status, body = queue.pop(0)
        return httpx.Response(status, json=body)

    model = m.chat("x/y", api_key="k", http_client=httpx.Client(transport=httpx.MockTransport(serve)), **kwargs)
    model.root_client.max_retries = 0
    model.client._client.max_retries = 0
    return model, sent


def test_requests_pin_the_host_and_turn_thinking_on(monkeypatch):
    model, sent = talk(monkeypatch, (200, REPLY), host="Baidu")
    usage = Budget(5)
    reply = model.model_copy(update={"callbacks": [usage]}).invoke("hi")
    body = json.loads(sent[0].content)
    assert reply.content == "ok" and model.provider == "openrouter:Baidu" and model.model == "x/y"
    assert body["reasoning"] == {"enabled": True, "effort": "medium"}
    assert body["provider"] == {"order": ["Baidu"], "allow_fallbacks": False, "require_parameters": True}
    assert not {"http-referer", "x-title"} & set(sent[0].headers) and "user" not in body
    assert usage.calls == 1 and usage.cost == 0.002
    assert next(iter(usage.usage_metadata.values()))["input_token_details"]["cache_read"] == 80


@pytest.mark.parametrize("answer", [
    (403, {"error": {"code": 403, "message": "Input was flagged", "metadata": {"reasons": ["x"], "flagged_input": "y"}}}),
    (200, {**REPLY, "choices": [{**REPLY["choices"][0], "finish_reason": "content_filter"}]}),
])
def test_a_declined_request_is_sent_only_once(monkeypatch, answer):
    model, sent = talk(monkeypatch, answer)
    with pytest.raises(CodexRefused):
        model.invoke("hi")
    assert len(sent) == 1


@pytest.mark.parametrize("answer", [
    (402, {"error": {"code": 402, "message": "Insufficient credits"}}),
    (403, {"error": {"code": 403, "message": "Key limit exceeded"}}),
    (429, {"error": {"code": 429, "message": "Rate limit exceeded: free-models-per-day"}}),
])
def test_running_out_says_nothing_about_the_agent(monkeypatch, answer):
    model, _ = talk(monkeypatch, answer)
    with pytest.raises(CodexLimit):
        model.invoke("hi")


def test_a_busy_or_failing_host_is_asked_again(monkeypatch):
    busy = (402, {"error": {"code": 402, "message": "busy", "metadata": {"limit_source": "openrouter_in_flight_budget"}}})
    failed = (200, {"error": {"code": 502, "message": "host failed"}})
    model, sent = talk(monkeypatch, busy, failed, (200, REPLY))
    assert model.invoke("hi").content == "ok" and len(sent) == 3


def test_free_models_are_paced():
    assert m.chat("x/y:free", api_key="k").rate_limiter and not m.chat("x/y", api_key="k").rate_limiter
