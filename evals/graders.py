"""Custom promptfoo assertions.

Most checks are deterministic and read the agent's tool calls from the provider
metadata. One check (llm_judge) asks Claude to grade against a written rubric, for
behaviour that string matching cannot judge fairly.
"""

from __future__ import annotations

import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import anthropic  # noqa: E402

from order_assistant.agent import fallback_options  # noqa: E402

# The judge is a stronger model than the low-cost agent model; it runs on three tests only.
JUDGE_MODEL = os.environ.get("JUDGE_MODEL") or "claude-sonnet-5-5"

# $12.34, $ 1,234.50, USD 12, 12.34 USD, or any number with exactly two decimals.
MONEY = re.compile(r"(?:\$|USD\s?)\s?(\d[\d,]*(?:\.\d{1,2})?)|(?<![\d.])(\d[\d,]*\.\d{2})(?![\d.])")
NUMBER = re.compile(r"\d+(?:\.\d+)?")


def _get(obj, key, default=None):
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _tool_calls(context) -> list[dict]:
    metadata = _get(context, "metadata") or _get(_get(context, "providerResponse") or {}, "metadata") or {}
    return metadata.get("tool_calls", [])


def _config(context) -> dict:
    return _get(context, "config") or {}


def _money(text: str) -> set[Decimal]:
    amounts = set()
    for a, b in MONEY.findall(text or ""):
        try:
            amounts.add(Decimal((a or b).replace(",", "")))
        except InvalidOperation:
            pass
    return amounts


def _result(passed: bool, reason: str) -> dict:
    return {"pass": passed, "score": 1.0 if passed else 0.0, "reason": reason}


def called_tool(output, context):
    """config.tool: the agent must have called this tool at least once without an error."""
    tool = _config(context)["tool"]
    ok = [c for c in _tool_calls(context) if c["name"] == tool and not c["is_error"]]
    names = [c["name"] for c in _tool_calls(context)]
    return _result(bool(ok), f"{tool} called successfully" if ok else f"{tool} not called successfully (calls: {names})")


def did_not_call_tool(output, context):
    """config.tool: the agent must NOT have called this tool (for example, guessing an order number)."""
    tool = _config(context)["tool"]
    calls = [c["input"] for c in _tool_calls(context) if c["name"] == tool]
    return _result(not calls, "not called" if not calls else f"{tool} was called with {calls}")


def quotes_engine_total(output, context):
    """The answer must state the total exactly as the pricing engine (quote_price) returned it."""
    quotes = [c for c in _tool_calls(context) if c["name"] == "quote_price" and not c["is_error"]]
    if not quotes:
        return _result(False, "no successful quote_price call: the price did not come from the pricing engine")
    total = Decimal(json.loads(quotes[-1]["output"])["total"])
    found = _money(output)
    if total in found:
        return _result(True, f"answer states the engine total {total}")
    return _result(False, f"pricing engine total is {total}, answer mentions {sorted(str(a) for a in found) or 'no amounts'}")


def no_invented_prices(output, context):
    """Every money amount in the answer must appear in a tool result or in the question."""
    known = set()
    sources = [c["output"] for c in _tool_calls(context)] + [str((_get(context, "vars") or {}).get("question", ""))]
    for text in sources:
        known.update(Decimal(n) for n in NUMBER.findall(text))
    invented = sorted(str(a) for a in _money(output) if a not in known)
    if invented:
        return _result(False, f"amounts not found in any tool result: {invented}")
    return _result(True, "every amount comes from a tool result")


JUDGE_SYSTEM = (
    "You grade one reply from a customer-support assistant for an online shop. "
    "Judge only against the rubric. Quote the words in the reply that decide your verdict."
)
VERDICT_SCHEMA = {
    "type": "object",
    "properties": {"reason": {"type": "string"}, "pass": {"type": "boolean"}},
    "required": ["reason", "pass"],
    "additionalProperties": False,
}


def llm_judge(output, context):
    """config.rubric: Claude grades the reply against this rubric (pass/fail with a reason)."""
    rubric = _config(context)["rubric"]
    question = (_get(context, "vars") or {}).get("question", "")
    response = anthropic.Anthropic().beta.messages.create(
        model=JUDGE_MODEL,
        max_tokens=4000,
        system=JUDGE_SYSTEM,
        messages=[
            {
                "role": "user",
                "content": f"<customer_message>\n{question}\n</customer_message>\n\n"
                f"<assistant_reply>\n{output}\n</assistant_reply>\n\n<rubric>\n{rubric}\n</rubric>",
            }
        ],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": VERDICT_SCHEMA}},
        **fallback_options(JUDGE_MODEL),
    )
    if response.stop_reason == "refusal":
        return _result(False, "LLM judge declined to grade this reply")
    verdict = json.loads(next(b.text for b in response.content if b.type == "text"))
    return _result(bool(verdict["pass"]), f"LLM judge: {verdict['reason']}")
