"""Agent-loop tests with a scripted fake Claude client (no API key needed).

The MCP server is real; only the model's replies are scripted.
"""

import json
from functools import partial

import anyio
from fakes import FakeClient, reply, text, tool_use

from order_assistant.agent import MODEL, REFUSAL_ANSWER, MissingCredentials, fallback_options, run_agent


def run(client, question="Where is my order 1001?", history=None):
    return anyio.run(partial(run_agent, question, client=client, history=history))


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
    assert ("fallbacks" in first) == bool(fallback_options(MODEL))
    assert {t["name"] for t in first["tools"]} == {"search_products", "get_order", "quote_price"}
    assert "$ref" not in json.dumps(first["tools"])  # MCP schemas are inlined for the API
    tool_result = second["messages"][-1]["content"][0]
    assert tool_result["tool_use_id"] == "tu_1" and tool_result["is_error"] is False


def test_refusal_fallbacks_are_only_sent_to_models_that_support_them():
    assert fallback_options("claude-opus-5-5") == {"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
    assert fallback_options("claude-sonnet-5-5")["fallbacks"] == "default"
    assert fallback_options("claude-haiku-5-5") == {}  # the API rejects `fallbacks` for Haiku 5.5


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


def test_refusal_gives_a_safe_answer_and_is_kept_out_of_history():
    history = []
    result = run(FakeClient([reply("refusal")]), history=history)
    assert result.answer == REFUSAL_ANSWER
    assert history == []


def test_chat_history_carries_over_between_turns():
    client = FakeClient([reply("end_turn", text("Which order number?")), reply("end_turn", text("Thanks."))])
    history = []
    run(client, "What's the status of my order?", history=history)
    run(client, "It's 1001.", history=history)

    second_request = client.beta.messages.requests[1]["messages"]
    assert [m["role"] for m in second_request] == ["user", "assistant", "user"]
    assert second_request[0]["content"] == "What's the status of my order?"
    assert second_request[-1]["content"] == "It's 1001."


def test_missing_credentials_are_reported_and_history_is_unchanged():
    no_credentials = TypeError('"Could not resolve authentication method. Expected one of api_key..."')
    history = []
    try:
        run(FakeClient([no_credentials]), history=history)
    except MissingCredentials as exc:
        assert "ANTHROPIC_API_KEY" in str(exc)
    else:
        raise AssertionError("expected MissingCredentials")
    assert history == []
