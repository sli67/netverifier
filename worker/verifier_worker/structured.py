"""Model calls that must come back as an instance of a pydantic schema."""

from dataclasses import dataclass
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage
from pydantic import BaseModel, ValidationError

# Upper bound per structured response, including schema corrections.
MAX_TRIES = 3


class StructuredError(Exception):
    """The model did not return a usable instance of the schema."""


@dataclass
class CallBudget:
    """Shared by schema retries and corrections within one workflow stage."""

    remaining: int


def make_ask(model: BaseChatModel):
    """Build an ask function that retries invalid structured responses within the stage budget."""

    def ask(schema: type[BaseModel], system: str, user: str, *, budget: CallBudget | None = None) -> BaseModel:
        # The schema is offered as a tool the model is told to call. Forcing the
        # call through tool_choice is not used: DeepSeek's thinking mode rejects it.
        bound = model.bind_tools([schema])
        name = schema.__name__
        messages: list[Any] = [
            SystemMessage(f"{system}\n\nGive your answer by calling the {name} tool. Do not answer in plain text."),
            HumanMessage(user),
        ]
        problem: Any = "the model did not call the tool"
        for _ in range(MAX_TRIES):
            if budget is not None:
                if budget.remaining <= 0:
                    break
                budget.remaining -= 1
            reply = bound.invoke(messages)
            # A partial or unmatched tool call cannot be replayed as a normal
            # assistant turn. Retry from the original input with a shorter answer.
            if (reply.invalid_tool_calls or reply.response_metadata.get("finish_reason") == "length"
                    or len(reply.tool_calls) > 1 or (reply.tool_calls and reply.tool_calls[0]["name"] != name)):
                problem = "incomplete or unexpected tool call"
                messages = [messages[0], HumanMessage(
                    f"{user}\n\nYour previous response did not yield a complete call. "
                    f"Call {name} once. Keep descriptions concise and omit optional fields you do not need."
                )]
                continue
            call = next((c for c in reply.tool_calls if c["name"] == name), None)
            if call is None:
                messages += [reply, HumanMessage(f"Call the {name} tool with your answer.")]
                continue
            try:
                return schema(**call["args"])
            except ValidationError as error:
                problem = error
                correction = f"The arguments were not valid: {error}. Call {name} again with corrected arguments."
                messages += [reply, ToolMessage(correction, tool_call_id=call["id"])]
        raise StructuredError(f"The model did not return a usable {name}: {problem}"[:500])

    return ask
