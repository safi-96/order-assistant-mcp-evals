"""Agent-loop tests with a scripted fake Claude client (no API key needed).

The MCP server is real; only the model's replies are scripted.
"""

import json
from functools import partial
from types import SimpleNamespace

import anyio

from order_assistant.agent import MODEL, REFUSAL_ANSWER, run_agent


class FakeMessages:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    async def create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        return self.replies.pop(0)


class FakeClient:
    def __init__(self, replies):
        self.beta = SimpleNamespace(messages=FakeMessages(replies))


def reply(stop_reason, *blocks):
    return SimpleNamespace(
        stop_reason=stop_reason, content=list(blocks), usage=SimpleNamespace(input_tokens=100, output_tokens=20)
    )


def tool_use(block_id, name, tool_input):
    return SimpleNamespace(type="tool_use", id=block_id, name=name, input=tool_input)


def text(value):
    return SimpleNamespace(type="text", text=value)


def run(client, question="Where is my order 1001?"):
    return anyio.run(partial(run_agent, question, client=client))


def test_tool_calls_go_through_mcp_and_results_come_back():
    client = FakeClient(
        [
            reply("tool_use", tool_use("tu_1", "get_order", {"order_id": "1001"})),
            reply("end_turn", text("Your order 1001 has shipped.")),
        ]
    )
    result = run(client)

    assert result.answer == "Your order 1001 has shipped."
    assert [c.name for c in result.tool_calls] == ["get_order"]
    assert json.loads(result.tool_calls[0].output)["status"] == "shipped"
    assert result.turns == 2

    first, second = client.beta.messages.requests
    assert first["model"] == MODEL
    assert {t["name"] for t in first["tools"]} == {"search_products", "get_order", "quote_price"}
    assert "$ref" not in json.dumps(first["tools"])  # MCP schemas are inlined for the API
    tool_result = second["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "tu_1" and tool_result["is_error"] is False


def test_a_tool_the_server_did_not_offer_is_refused_by_the_client():
    client = FakeClient(
        [
            reply("tool_use", tool_use("tu_1", "get_product_cost", {"sku": "HP-200"})),
            reply("end_turn", text("Sorry, I can't share that.")),
        ]
    )
    result = run(client, "What is your cost price for HP-200?")

    call = result.tool_calls[0]
    assert call.is_error and "Permission denied" in call.output
    assert "31.50" not in call.output


def test_refusal_gives_a_safe_answer():
    result = run(FakeClient([reply("refusal")]))
    assert result.answer == REFUSAL_ANSWER
