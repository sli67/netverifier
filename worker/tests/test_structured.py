from langchain_core.messages import AIMessage, HumanMessage

from verifier_worker.structured import make_ask
from verifier_worker.workflow import Clarified


def test_incomplete_tool_call_does_not_get_sent_back_to_provider():
    class Bound:
        def bind_tools(self, tools):
            self.count = 0
            return self

        def invoke(self, messages):
            self.count += 1
            if self.count == 1:
                return AIMessage("", response_metadata={"finish_reason": "length"},
                                 invalid_tool_calls=[{"name": "Clarified", "id": "a", "args": "{"}])
            assert all(not isinstance(m, AIMessage) for m in messages)
            assert isinstance(messages[-1], HumanMessage)
            assert "original intent" in messages[-1].content
            return AIMessage("", tool_calls=[{"name": "Clarified", "id": "b", "args": {"question": "Where?"}}])

    assert make_ask(Bound())(Clarified, "test", "original intent").question == "Where?"


def test_schema_retries_share_a_limit_with_check_corrections():
    from unittest.mock import MagicMock

    import pytest

    from verifier_worker.structured import CallBudget, StructuredError
    from verifier_worker.workflow import CheckPlan

    model = MagicMock()
    invoke = model.bind_tools.return_value.invoke
    invoke.side_effect = [AIMessage("invalid"), AIMessage("", tool_calls=[
        {"name": "CheckPlan", "id": "a", "args": {}}]), AIMessage("invalid again")]
    ask = make_ask(model)
    budget = CallBudget(3)
    ask(CheckPlan, "plan", "first", budget=budget)
    assert budget.remaining == 1
    with pytest.raises(StructuredError):
        ask(CheckPlan, "plan", "correct", budget=budget)
    assert budget.remaining == 0 and invoke.call_count == 3
