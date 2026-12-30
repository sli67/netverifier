"""A chat model backed by `codex exec`, billed to a ChatGPT plan instead of an API key.

Each model call is one fresh Codex run used as a plain text model. The calling
agent keeps its own loop, tools and call budget. Codex runs in a mount
namespace that holds only its install and its own state folder, so neither the
dataset nor this repository exists there, with its native tools turned off.
"""

import json
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool

HOME = Path.home()
STATE = HOME / ".codex"
OFF = """shell_tool unified_exec apps plugins browser_use browser_use_external computer_use multi_agent
image_generation hooks code_mode_host goals tool_suggest skill_mcp_dependency_install view_image sleep_tool
workspace_dependencies in_app_browser remote_plugin model_catalog_lookup""".split()
INSTRUCTIONS = """You are the language model behind a tool-calling API. The input holds tool definitions and a conversation.
Write the next assistant message. To call tools, fill tool_calls with a tool name and its arguments as a JSON object
encoded in a string. The caller runs them and sends the results in the next request. Otherwise leave tool_calls empty
and answer in text. Only the listed tools exist, and only the caller can run them.
Your native tools, including exec, are disabled and always fail. Never call them. Reply with the message directly."""
PLAIN = """You are the language model behind a chat API. The input holds a conversation. Write the next assistant message
as text, in the format that the conversation asks for. The caller carries out any action you write and sends the result
in the next request. Your native tools, including exec, are disabled and always fail. Never call them."""
EXPECTED_ITEMS = {"agent_message", "reasoning", "error"}
# With its host disabled this native tool only returns an error. Codex offers no switch that hides it.
DEAD_TOOL = "exec"
# A reply made with any other native tool is thrown away and asked for again, this many times.
NATIVE_RETRIES = 2
# Codex sometimes ends without any message. That says nothing about the agent, so the same request is sent again.
EMPTY_RETRIES = 2


class CodexLimit(Exception):
    """The plan's allowance is used up, so the trial says nothing about the agent."""


class CodexFailed(Exception):
    """Codex ended without a usable message."""


class CodexRefused(Exception):
    """The provider's safety filter declined the request. It is never sent again or reworded."""


class CodexNativeTool(Exception):
    """Codex used a tool of its own, so the trial is not comparable."""


def sandbox(folder: Path) -> list[str]:
    """The bwrap prefix. folder is the only other host path, mounted read-only at /work except for its reply."""
    args = ["bwrap", "--die-with-parent", "--unshare-ipc", "--proc", "/proc", "--dev", "/dev", "--tmpfs", "/tmp",
            "--ro-bind", "/usr", "/usr", "--ro-bind", "/etc", "/etc"]
    for link in ("/bin", "/sbin", "/lib", "/lib64"):
        if os.path.islink(link):
            args += ["--symlink", os.readlink(link), link]
    resolv = os.path.realpath("/etc/resolv.conf")
    if not resolv.startswith("/etc/"):
        args += ["--ro-bind", resolv, resolv]
    # The user's own AGENTS.md is about other work. Past sessions may discuss this dataset.
    args += ["--bind", str(STATE), str(STATE), "--ro-bind", str(folder / "empty"), str(STATE / "AGENTS.md"),
             "--tmpfs", str(STATE / "sessions"), "--bind", str(folder), "/work", "--chdir", "/work", "--clearenv"]
    # Codex needs the machine's proxy to reach its service. Commands it runs still get no network.
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY"):
        if value := os.environ.get(name) or os.environ.get(name.lower()):
            args += ["--setenv", name, value]
    return [*args, "--setenv", "HOME", str(HOME), "--setenv", "PATH", "/usr/bin:/bin"]


def render(messages: list[Any], tools: list[dict[str, Any]]) -> str:
    """The request as text. Later turns only append, so the provider can reuse its cache of the start."""
    parts = ["# Tools", json.dumps([t["function"] for t in tools], indent=1)] if tools else []
    parts.append("# Conversation")
    for m in messages:
        text = m.content if isinstance(m.content, str) else json.dumps(m.content)
        if isinstance(m, SystemMessage):
            parts.append(f"## system\n{text}")
        elif isinstance(m, HumanMessage):
            parts.append(f"## user\n{text}")
        elif isinstance(m, ToolMessage):
            parts.append(f"## result of tool call {m.tool_call_id}\n{text}")
        else:
            calls = [{"id": c["id"], "name": c["name"], "arguments": c["args"]} for c in m.tool_calls]
            parts.append(f"## assistant\n{text}" + (f"\ntool_calls: {json.dumps(calls)}" if calls else ""))
    return "\n\n".join([*parts, "Write the next assistant message."])


def response_schema(tools: list[dict[str, Any]]) -> dict[str, Any]:
    if not tools:
        return {"type": "object", "additionalProperties": False, "required": ["text"],
                "properties": {"text": {"type": "string"}}}
    name = {"type": "string", "enum": [t["function"]["name"] for t in tools]}
    call = {"type": "object", "additionalProperties": False, "required": ["name", "arguments"],
            "properties": {"name": name, "arguments": {"type": "string", "description": "A JSON object"}}}
    return {"type": "object", "additionalProperties": False, "required": ["text", "tool_calls"],
            "properties": {"text": {"type": "string"}, "tool_calls": {"type": "array", "items": call}}}


def parse(stdout: str) -> tuple[str | None, dict[str, int], set[str], int, str]:
    """(final message, usage, native tools used, blocked native calls, error text) from the JSONL event stream."""
    final, usage, native, blocked, errors = None, {}, set(), 0, []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        item = event.get("item") or {}
        if event.get("type") == "item.completed" and item.get("type") == "agent_message":
            final = item.get("text")
        elif item.get("type") == "tool_call" and item.get("tool") == DEAD_TOOL:
            blocked += event["type"] == "item.completed"
        elif item and item.get("type") not in EXPECTED_ITEMS:
            native.add(f"{item['type']} {item.get('tool', '')}".strip())
        elif event.get("type") == "turn.completed":
            usage = event.get("usage") or {}
        elif event.get("type") in ("error", "turn.failed"):
            errors.append(json.dumps(event))
    return final, usage, native, blocked, " ".join(errors)


def to_message(final: str, usage: dict[str, int], model: str) -> AIMessage:
    body = json.loads(final)
    good, bad = [], []
    for call in body.get("tool_calls", []):
        ident = f"call_{uuid.uuid4().hex[:12]}"
        try:
            args = json.loads(call["arguments"])
            if not isinstance(args, dict):
                raise ValueError("not an object")
            good.append({"name": call["name"], "args": args, "id": ident})
        except ValueError as error:
            bad.append({"name": call["name"], "args": call["arguments"], "id": ident, "error": str(error)})
    sent, out = usage.get("input_tokens", 0), usage.get("output_tokens", 0)
    return AIMessage(
        body["text"], tool_calls=good, invalid_tool_calls=bad,
        response_metadata={"finish_reason": "tool_calls" if good else "stop", "model_name": model},
        usage_metadata={"input_tokens": sent, "output_tokens": out, "total_tokens": sent + out,
                        "input_token_details": {"cache_read": usage.get("cached_input_tokens", 0)},
                        "output_token_details": {"reasoning": usage.get("reasoning_output_tokens", 0)}})


class CodexChat(BaseChatModel):
    model: str = "gpt-6-luna"
    effort: str = "medium"
    timeout: int = 600

    @property
    def _llm_type(self) -> str:
        return "codex-exec"

    def bind_tools(self, tools, **kwargs):
        return self.bind(tools=[convert_to_openai_tool(t) for t in tools], **kwargs)

    def command(self, folder: Path) -> list[str]:
        off = [part for name in OFF for part in ("--disable", name)]
        return [*sandbox(folder), shutil.which("codex") or "codex", "exec", "--ephemeral", "--ignore-user-config",
                "--ignore-rules", "--skip-git-repo-check", "--no-subagents", "-s", "read-only", "--web-search",
                "disabled", *off, "-c", 'model_instructions_file="/work/instructions.md"', "-c",
                'approval_policy="never"', "-m", self.model, "--effort", self.effort,
                "--output-schema", "/work/schema.json", "--json", "-"]

    def _generate(self, messages, stop=None, run_manager=None, tools=(), **kwargs) -> ChatResult:
        with tempfile.TemporaryDirectory(prefix="codex-model-") as name:
            folder = Path(name)
            (folder / "empty").touch()
            (folder / "instructions.md").write_text(INSTRUCTIONS if tools else PLAIN)
            (folder / "schema.json").write_text(json.dumps(response_schema(list(tools))))
            blocked, discarded, empty = 0, [], 0
            while True:
                done = subprocess.run(self.command(folder), input=render(messages, list(tools)), text=True,
                                      capture_output=True, timeout=self.timeout)
                final, usage, native, tries, errors = parse(done.stdout)
                blocked += tries
                if native:
                    discarded.append(", ".join(sorted(native)))
                    if len(discarded) > NATIVE_RETRIES:
                        raise CodexNativeTool("; ".join(discarded))
                elif final is None and any(sign in (errors + done.stderr).lower() for sign in ("usage policy", "request blocked")):
                    raise CodexRefused((errors or done.stderr)[-600:])
                elif final is None and "limit" not in (errors + done.stderr).lower() and empty < EMPTY_RETRIES:
                    empty += 1
                    print("Codex sent no message, asking again:", (errors or done.stderr)[-400:], flush=True)
                else:
                    break
        if final is None:
            text = (errors + done.stderr).lower()
            raise (CodexLimit if "usage limit" in text or "rate limit" in text else CodexFailed)(
                (errors or done.stderr)[-600:])
        reply = to_message(final, usage, self.model)
        return ChatResult(generations=[ChatGeneration(message=reply, generation_info={
            **reply.response_metadata, "blocked_native_calls": blocked, "discarded_replies": discarded, "empty_replies": empty})])


def allowance() -> list[dict[str, Any]]:
    """What the plan has left, asked of Codex itself. Uses no model call."""
    process = subprocess.Popen(["codex", "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL, text=True)
    try:
        for message in ({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "eval", "version": "0"}}},
                        {"method": "initialized"}, {"id": 2, "method": "account/rateLimits/read"}):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()
        for line in process.stdout:
            reply = json.loads(line)
            if reply.get("id") == 2:
                limits = (reply.get("result") or {}).get("rateLimits") or {}
                return [{"window_minutes": w.get("windowDurationMins"), "used_percent": w.get("usedPercent"),
                         "resets_at": w.get("resetsAt")} for w in (limits.get("primary"), limits.get("secondary")) if w]
        return []
    finally:
        process.terminate()
