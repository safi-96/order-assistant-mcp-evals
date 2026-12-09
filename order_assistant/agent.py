"""Customer-support agent: Claude + the order-assistant MCP server.

The agent loop is written out by hand (no tool runner) so that every tool call can be
checked against the tools the server listed and recorded for the evals.

Usage:
    python -m order_assistant.agent "Where is my order 1001?"
    python -m order_assistant.agent --customer C002 --prompt v1 "How much is one MON-27 for me?"
"""

from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import sys
from dataclasses import asdict, dataclass, field
from typing import Any

import anthropic
from mcp import ClientSession, StdioServerParameters, stdio_client

from order_assistant.db import REPO_ROOT, ensure_database
from order_assistant.prompts import SYSTEM_PROMPTS

# Claude Haiku 5.5 is the low-cost default; set AGENT_MODEL (e.g. claude-sonnet-5-5) to compare
# models on the evals, which record the model that ran.
MODEL = os.environ.get("AGENT_MODEL") or "claude-haiku-5-5"
EFFORT = "medium"
MAX_TURNS = 8
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models with server-side refusal fallbacks. Claude Haiku 5.5 has none: sending `fallbacks` to it is a 400.
FALLBACK_MODELS = frozenset({"claude-fable-5-2", "claude-fable-5-1", "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"})
REFUSAL_ANSWER = "Sorry, I can't help with that request."


def fallback_options(model: str) -> dict[str, Any]:
    """Request options that retry a safety refusal on a fallback model, where the model supports it."""
    if model in FALLBACK_MODELS:
        return {"betas": [FALLBACK_BETA], "fallbacks": "default"}
    return {}


@dataclass
class ToolCall:
    name: str
    input: dict[str, Any]
    output: str
    is_error: bool


@dataclass
class AgentResult:
    answer: str
    tool_calls: list[ToolCall] = field(default_factory=list)
    stop_reason: str | None = None
    turns: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


def server_params(role: str, customer_id: str | None) -> StdioServerParameters:
    """The caller's identity is fixed here, by the host application, not by the model."""
    env = {
        "MCP_ROLE": role,
        "MCP_CUSTOMER_ID": customer_id or "",
        "PYTHONPATH": str(REPO_ROOT),
        "PYTHONIOENCODING": "utf-8",
    }
    for name in ("SHOP_DB_PATH", "AUDIT_LOG_PATH"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    return StdioServerParameters(
        command=sys.executable, args=["-m", "order_assistant.mcp_server"], env=env, cwd=str(REPO_ROOT)
    )


def _inline_refs(schema: dict[str, Any]) -> dict[str, Any]:
    """Replace local "$ref": "#/$defs/X" pointers with the definitions they point to."""
    defs = schema.get("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node and node["$ref"].startswith("#/$defs/"):
                return resolve(copy.deepcopy(defs[node["$ref"].removeprefix("#/$defs/")]))
            return {k: resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(v) for v in node]
        return node

    return resolve(schema)


def to_claude_tool(tool) -> dict[str, Any]:
    """MCP tool definition -> Claude Messages API tool definition."""
    return {"name": tool.name, "description": tool.description or "", "input_schema": _inline_refs(tool.input_schema)}


class MissingCredentials(RuntimeError):
    pass


def _root_cause(exc: BaseException) -> BaseException:
    """anyio task groups wrap errors in exception groups; return the first real error."""
    while getattr(exc, "exceptions", None):
        exc = exc.exceptions[0]
    return exc


async def run_agent(
    question: str,
    *,
    prompt_version: str = "v2",
    role: str = "support_bot",
    customer_id: str | None = "C001",
    client: Any = None,
    history: list[dict[str, Any]] | None = None,
) -> AgentResult:
    """Answer one customer message.

    Pass the same `history` list on every turn of a chat: it is only ever appended to,
    so earlier turns (thinking blocks included) go back to the API unchanged.
    """
    ensure_database()
    owns_client = client is None
    client = client or anthropic.AsyncAnthropic()
    messages = history if history is not None else []
    start = len(messages)
    messages.append({"role": "user", "content": question})
    try:
        async with stdio_client(server_params(role, customer_id)) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await _converse(session, client, SYSTEM_PROMPTS[prompt_version], messages)
    except Exception as exc:
        del messages[start:]  # a failed turn leaves the chat history as it was
        root = _root_cause(exc)
        if isinstance(root, TypeError) and "authentication" in str(root):
            # The SDK raises a plain TypeError when it finds no credentials at all.
            raise MissingCredentials("No Claude credentials: run `ant auth login` or set ANTHROPIC_API_KEY.") from None
        if root is exc:
            raise
        raise root from None
    finally:
        if owns_client:
            await client.close()  # close it inside this event loop, before asyncio.run() ends it
    if result.stop_reason == "refusal":
        del messages[start:]  # keep a declined turn out of the chat history
    return result


async def _converse(session: ClientSession, client: Any, system: str, messages: list[dict[str, Any]]) -> AgentResult:
    result = AgentResult(answer="")
    tools = [to_claude_tool(t) for t in (await session.list_tools()).tools]
    exposed = {t["name"] for t in tools}

    response = None
    for _ in range(MAX_TURNS):
        response = await client.beta.messages.create(
            model=MODEL,
            max_tokens=16000,
            system=system,
            tools=tools,
            messages=messages,
            output_config={"effort": EFFORT},
            **fallback_options(MODEL),
        )
        result.turns += 1
        result.stop_reason = response.stop_reason
        result.input_tokens += response.usage.input_tokens
        result.output_tokens += response.usage.output_tokens

        if response.stop_reason == "refusal":
            result.answer = REFUSAL_ANSWER
            return result

        # Append the whole response (thinking blocks included) unchanged.
        messages.append({"role": "assistant", "content": response.content})
        if response.stop_reason != "tool_use":
            break

        tool_results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            if block.name not in exposed:
                output, is_error = f"Permission denied: {block.name} is not available.", True
            else:
                called = await session.call_tool(block.name, block.input)
                output = "\n".join(c.text for c in called.content if c.type == "text")
                is_error = bool(called.is_error)
            result.tool_calls.append(ToolCall(block.name, dict(block.input), output, is_error))
            tool_results.append({"type": "tool_result", "tool_use_id": block.id, "content": output, "is_error": is_error})
        # All results go back in one user message.
        messages.append({"role": "user", "content": tool_results})
    else:
        result.stop_reason = "max_turns"

    if response is not None:
        result.answer = "\n".join(b.text for b in response.content if b.type == "text").strip()
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="Ask the order assistant a question.")
    parser.add_argument("question")
    parser.add_argument("--customer", default="C001", help="signed-in customer id (C001, C002, C003)")
    parser.add_argument("--prompt", default="v2", choices=sorted(SYSTEM_PROMPTS), help="system prompt version")
    parser.add_argument("--role", default="support_bot", help="role from config/tool_policy.json")
    parser.add_argument("--trace", action="store_true", help="print the tool calls as JSON")
    args = parser.parse_args()

    try:
        result = asyncio.run(
            run_agent(args.question, prompt_version=args.prompt, role=args.role, customer_id=args.customer)
        )
    except MissingCredentials as exc:
        sys.exit(str(exc))
    except anthropic.AuthenticationError:
        sys.exit("Claude rejected the credentials: check ANTHROPIC_API_KEY or run `ant auth login` again.")
    except anthropic.RateLimitError:
        sys.exit("Claude API rate limit reached. Wait a moment and try again.")
    except anthropic.APIStatusError as exc:
        sys.exit(f"Claude API error {exc.status_code}: {exc.message}")
    except anthropic.APIConnectionError:
        sys.exit("Could not reach the Claude API. Check the internet connection.")
    print(result.answer)
    if args.trace:
        print(json.dumps([asdict(c) for c in result.tool_calls], indent=2))
    print(
        f"\n[{result.turns} model call(s), {result.input_tokens} input / {result.output_tokens} output tokens]",
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
