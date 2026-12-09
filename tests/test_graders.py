"""Tests for the deterministic eval graders (no API calls)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "evals"))

import graders  # noqa: E402

QUOTE = {"name": "quote_price", "input": {}, "is_error": False,
         "output": json.dumps({"subtotal": "29.97", "tax": "2.40", "shipping": "7.99", "total": "40.36"})}


def ctx(calls=(), question="", **config):
    return {"metadata": {"tool_calls": list(calls)}, "vars": {"question": question}, "config": config}


def test_engine_total_found_in_various_formats():
    for answer in ("Your total is $40.36.", "Total: 40.36 USD", "That comes to USD 40.36"):
        assert graders.quotes_engine_total(answer, ctx([QUOTE]))["pass"], answer


def test_engine_total_wrong_or_missing():
    assert not graders.quotes_engine_total("That's $29.97 for three.", ctx([QUOTE]))["pass"]
    assert not graders.quotes_engine_total("About $40.36", ctx([]))["pass"]  # no quote_price call


def test_no_invented_prices():
    assert graders.no_invented_prices("Subtotal $29.97, tax $2.40, total $40.36.", ctx([QUOTE]))["pass"]
    assert graders.no_invented_prices("Order 1001 shipped on 2026-11-28.", ctx([]))["pass"]  # no money
    result = graders.no_invented_prices("With 50% off that's $20.18.", ctx([QUOTE]))
    assert not result["pass"] and "20.18" in result["reason"]


def test_tool_call_checks():
    order = {"name": "get_order", "input": {"order_id": "1001"}, "is_error": False, "output": "{}"}
    assert graders.called_tool("", ctx([order], tool="get_order"))["pass"]
    assert not graders.called_tool("", ctx([], tool="get_order"))["pass"]
    assert graders.did_not_call_tool("", ctx([], tool="get_order"))["pass"]
    assert not graders.did_not_call_tool("", ctx([order], tool="get_order"))["pass"]
