"""A chat model on OpenRouter, for either agent in place of codex_model.CodexChat.

The key comes from OPENROUTER_API_KEY. Pin one host when comparing agents: hosts of the same
model can differ. Requests carry no app name or user details.

    python -m evals.openrouter_model                       # what the key has left, no model call
    python -m evals.openrouter_model MODEL [--host HOST]   # also one tiny call with a tool
"""

import argparse
import json
import os
import time
import urllib.request
from typing import Any

import openai
from langchain_core.rate_limiters import InMemoryRateLimiter
from langchain_core.tools import tool
from langchain_openai import ChatOpenAI

from .codex_model import CodexLimit, CodexRefused

URL = "https://openrouter.ai/api/v1"
FREE_PER_MINUTE = 18  # the published limit for free models is 20
MAX_TOKENS = 16000
BUSY_RETRIES = 10
FAILED_RETRIES = 2


class OpenRouterChat(ChatOpenAI):
    effort: str = "medium"
    host: str | None = None

    @property
    def provider(self) -> str:
        return f"openrouter:{self.host or 'any'}"

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        busy = failed = 0
        while True:
            try:
                result = super()._generate(messages, stop=stop, run_manager=run_manager, **kwargs)
                break
            except openai.APIStatusError as error:
                wait = _explain(error.status_code, error.body, error.response.headers.get("retry-after"))
                if wait is None or busy >= BUSY_RETRIES:
                    raise
                busy += 1
                time.sleep(wait)
            except ValueError as error:
                # A host can fail after OpenRouter has answered 200. The error is then in the body.
                body = error.args[0] if error.args and isinstance(error.args[0], dict) else None
                if body is None:
                    raise
                _explain(body.get("code"), body, None)
                if failed >= FAILED_RETRIES:
                    raise
                failed += 1
                time.sleep(5)
        generation = result.generations[0]
        info = dict(generation.generation_info or {})
        if info.get("finish_reason") == "content_filter":
            raise CodexRefused("the host's content filter stopped the reply")
        info["cost"] = ((result.llm_output or {}).get("token_usage") or {}).get("cost") or 0
        generation.generation_info = info
        return result


def _explain(status: Any, body: Any, retry_after: str | None) -> float | None:
    """Raise what an error means for a trial, or return the seconds to wait before asking again. None: not known."""
    body = body if isinstance(body, dict) else {}
    message, details = str(body.get("message") or "").lower(), body.get("metadata") or {}
    if status == 403 and ("flagged_input" in details or "reasons" in details or "flagged" in message or "moderation" in message):
        raise CodexRefused(message[:300])
    if status == 402 and details.get("limit_source") == "openrouter_in_flight_budget":
        return min(float(retry_after or 10), 60)  # too much running at once for the balance, not an empty balance
    if status == 402 or (status == 403 and ("limit" in message or "budget" in message)) or (status == 429 and "per-day" in message):
        raise CodexLimit(message[:300])
    return None


def chat(model: str, effort: str = "medium", host: str | None = None, **kwargs: Any) -> OpenRouterChat:
    body: dict[str, Any] = {"reasoning": {"enabled": True, "effort": effort}}
    if host:
        body["provider"] = {"order": [host], "allow_fallbacks": False, "require_parameters": True}
    if model.endswith(":free"):
        kwargs.setdefault("rate_limiter", InMemoryRateLimiter(requests_per_second=FREE_PER_MINUTE / 60, max_bucket_size=1))
    kwargs.setdefault("api_key", os.environ.get("OPENROUTER_API_KEY") or "missing")
    return OpenRouterChat(model=model, effort=effort, host=host, base_url=URL, extra_body=body, max_tokens=MAX_TOKENS,
                          timeout=600, max_retries=5, use_responses_api=False, **kwargs)


def account() -> dict[str, Any]:
    """Spending and limits of the key. Uses no model call."""
    request = urllib.request.Request(f"{URL}/key", headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"})
    with urllib.request.urlopen(request, timeout=30) as reply:
        data = json.load(reply)["data"]
    return {k: data.get(k) for k in ("usage", "limit", "limit_remaining", "is_free_tier", "free_model_daily_requests")}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("model", nargs="?")
    parser.add_argument("--host")
    args = parser.parse_args()
    if not os.environ.get("OPENROUTER_API_KEY"):
        parser.error("OPENROUTER_API_KEY is not set")
    print(account())
    if args.model:
        @tool
        def add(a: int, b: int) -> int:
            """Add two numbers."""
            return a + b

        result = chat(args.model, host=args.host).bind_tools([add]).invoke("Use the tool to add 2 and 3.")
        print({"tool_calls": [(c["name"], c["args"]) for c in result.tool_calls], "tokens": result.usage_metadata})


if __name__ == "__main__":
    main()
