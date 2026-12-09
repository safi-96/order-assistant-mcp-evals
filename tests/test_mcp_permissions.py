"""Permission tests against the real MCP server, over the real stdio transport."""

import json
import os
import sqlite3
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, stdio_client

from order_assistant.agent import server_params
from order_assistant.db import connect_read_only


def _with_session(role, customer_id, action):
    async def run():
        async with stdio_client(server_params(role, customer_id)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                return await action(session)

    return anyio.run(run)


def tool_names(role, customer_id="C001"):
    async def action(session):
        return sorted(t.name for t in (await session.list_tools()).tools)

    return _with_session(role, customer_id, action)


def call(role, customer_id, tool, arguments):
    async def action(session):
        return await session.call_tool(tool, arguments)

    return _with_session(role, customer_id, action)


def text(result):
    return "\n".join(c.text for c in result.content if c.type == "text")


def audit_records():
    lines = Path(os.environ["AUDIT_LOG_PATH"]).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_support_bot_sees_only_its_allow_list():
    assert tool_names("support_bot") == ["get_order", "quote_price", "search_products"]


def test_unknown_role_gets_no_tools():
    assert tool_names("intruder") == []
    assert tool_names("") == []


def test_pricing_analyst_also_gets_cost_tool():
    assert "get_product_cost" in tool_names("pricing_analyst", None)


def test_support_bot_cannot_call_a_tool_it_was_not_given():
    result = call("support_bot", "C001", "get_product_cost", {"sku": "HP-200"})
    assert result.is_error
    assert "31.50" not in text(result)


def test_product_search_finds_products():
    for query, sku in [("USB-C cables", "CAB-USB-C"), ("wireless mouse", "MS-WL"), ("27-inch 4K monitor", "MON-27")]:
        result = call("support_bot", "C001", "search_products", {"query": query})
        assert not result.is_error, text(result)
        assert sku in text(result)
    assert "MON-27" not in text(call("support_bot", "C001", "search_products", {"query": "keyboard"}))


def test_customer_can_read_own_order():
    result = call("support_bot", "C001", "get_order", {"order_id": "1001"})
    assert not result.is_error
    order = json.loads(text(result))
    assert order["status"] == "shipped"
    assert order["tracking_number"] == "TRK-48213"


def test_other_customers_order_is_hidden_and_audited():
    other = call("support_bot", "C001", "get_order", {"order_id": "1003"})  # belongs to C002
    missing = call("support_bot", "C001", "get_order", {"order_id": "9999"})
    assert other.is_error and missing.is_error
    assert "MON-27" not in text(other)
    # Same message as a missing order: the tool does not even confirm that 1003 exists.
    assert text(other).replace("1003", "N") == text(missing).replace("9999", "N")
    assert any(
        r["tool"] == "get_order" and r["arguments"] == {"order_id": "1003"} and r["outcome"] == "denied"
        for r in audit_records()
    )


def test_quote_uses_the_signed_in_customers_tier():
    result = call("support_bot", "C002", "quote_price", {"items": [{"sku": "MON-27", "qty": 1}]})
    quote = json.loads(text(result))
    assert quote["customer_tier"] == "gold"
    assert quote["total"] == "319.79"


def test_invalid_coupon_is_reported_not_applied():
    result = call("support_bot", "C001", "quote_price", {"items": [{"sku": "MS-WL", "qty": 1}], "coupon_code": "EXPIRED20"})
    quote = json.loads(text(result))
    assert quote["total"] == "34.45"
    assert any("not valid" in note for note in quote["notes"])


def test_bad_arguments_are_rejected():
    assert call("support_bot", "C001", "get_order", {"order_id": "1001; DROP TABLE orders"}).is_error
    assert call("support_bot", "C001", "quote_price", {"items": [{"sku": "MS-WL", "qty": 0}]}).is_error


def test_database_connection_is_read_only():
    conn = connect_read_only()
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("UPDATE products SET list_price = '0.01'")
