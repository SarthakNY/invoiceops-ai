from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import BaseModel, ConfigDict

from core.llm import LLMClient, LLMError, Tool
from core.schemas import ApprovalDecision


def make_response(content=None, tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def make_client(*responses):
    client = Mock()
    client.chat.completions.create.side_effect = list(responses)
    return client


class InventoryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item: str


def make_tool_call(name="get_inventory_item", arguments='{"item":"GadgetX"}'):
    return SimpleNamespace(
        id="call_001",
        function=SimpleNamespace(name=name, arguments=arguments),
    )


def make_inventory_tool(handler):
    return Tool(
        name="get_inventory_item",
        description="Look up inventory stock.",
        input_schema=InventoryInput,
        handler=handler,
    )


def test_unsupported_provider():
    with pytest.raises(LLMError):
        LLMClient(provider="invalid")


def test_structured_response():
    client = make_client(make_response('{"decision":"APPROVED","reason":"Valid invoice"}'))
    llm = LLMClient(provider="mock", client=client)
    result = llm.complete_structured(
        system_prompt="Review the invoice.", user_prompt="Invoice is valid.",
        output_schema=ApprovalDecision,
    )
    assert result.decision == "APPROVED"


def test_markdown_json_response():
    client = make_client(make_response('```json\n{"decision":"APPROVED","reason":"Valid invoice"}\n```'))
    llm = LLMClient(provider="mock", client=client)
    result = llm.complete_structured(
        system_prompt="Review the invoice.", user_prompt="Invoice is valid.",
        output_schema=ApprovalDecision,
    )
    assert result.decision == "APPROVED"


def test_retry_invalid_response():
    client = make_client(
        make_response('{"decision":"MAYBE","reason":"Uncertain"}'),
        make_response('{"decision":"REJECTED","reason":"Invalid invoice"}'),
    )
    llm = LLMClient(provider="mock", client=client)
    result = llm.complete_structured(
        system_prompt="Review the invoice.", user_prompt="Invoice contains invalid items.",
        output_schema=ApprovalDecision,
    )
    assert result.decision == "REJECTED"
    assert client.chat.completions.create.call_count == 2


def test_retry_limit():
    client = make_client(make_response("invalid"), make_response("invalid"))
    llm = LLMClient(provider="mock", client=client)
    with pytest.raises(LLMError):
        llm.complete_structured(
            system_prompt="Review the invoice.", user_prompt="Invalid data.",
            output_schema=ApprovalDecision, max_attempts=2,
        )
    assert client.chat.completions.create.call_count == 2


def test_tool_execution():
    handler = Mock(return_value={"item": "GadgetX", "stock": 5})
    tool = make_inventory_tool(handler)
    client = make_client(
        make_response(tool_calls=[make_tool_call()]),
        make_response('{"decision":"REJECTED","reason":"Requested quantity exceeds stock"}'),
    )
    llm = LLMClient(provider="mock", client=client)
    result = llm.complete_structured(
        system_prompt="Validate inventory.", user_prompt="Check 20 GadgetX units.",
        output_schema=ApprovalDecision, tools=[tool],
    )
    handler.assert_called_once_with(item="GadgetX")
    assert result.decision == "REJECTED"
    messages = client.chat.completions.create.call_args.kwargs["messages"]
    assert messages[-1]["role"] == "tool"
    assert '"stock": 5' in messages[-1]["content"]


def test_invalid_tool_arguments():
    handler = Mock()
    tool = make_inventory_tool(handler)
    client = make_client(
        make_response(tool_calls=[make_tool_call(arguments='{"item":123}')]),
        make_response('{"decision":"REVIEW_REQUIRED","reason":"Invalid inventory lookup"}'),
    )
    llm = LLMClient(provider="mock", client=client)
    result = llm.complete_structured(
        system_prompt="Validate inventory.", user_prompt="Check inventory.",
        output_schema=ApprovalDecision, tools=[tool],
    )
    handler.assert_not_called()
    assert result.decision == "REVIEW_REQUIRED"


def test_tool_call_limit():
    handler = Mock(return_value={"stock": 5})
    tool = make_inventory_tool(handler)
    client = make_client(
        make_response(tool_calls=[make_tool_call()]),
        make_response(tool_calls=[make_tool_call()]),
    )
    llm = LLMClient(provider="mock", client=client)
    with pytest.raises(LLMError):
        llm.complete_structured(
            system_prompt="Validate inventory.", user_prompt="Check inventory.",
            output_schema=ApprovalDecision, tools=[tool], max_tool_rounds=1,
        )
    assert handler.call_count == 1


def test_tools_disabled_after_evidence_collected():
    collected = set()

    def lookup(item):
        collected.add(item)
        return {"item": item, "stock": 5}

    tool = make_inventory_tool(lookup)
    client = make_client(
        make_response(tool_calls=[make_tool_call()]),
        make_response('{"decision":"REJECTED","reason":"Insufficient stock"}'),
    )
    llm = LLMClient(provider="mock", client=client)
    result = llm.complete_structured(
        system_prompt="Validate inventory.", user_prompt="Check 20 GadgetX units.",
        output_schema=ApprovalDecision, tools=[tool],
        tools_complete=lambda: "GadgetX" in collected,
    )
    assert result.decision == "REJECTED"
    requests = client.chat.completions.create.call_args_list
    assert len(requests) == 2
    assert "tools" in requests[0].kwargs
    assert "tools" not in requests[1].kwargs
    assert requests[1].kwargs["response_format"] == {"type": "json_object"}
    final_messages = requests[1].kwargs["messages"]
    assert '"stock": 5' in final_messages[-1]["content"]
    assert all(message["role"] != "tool" for message in final_messages)