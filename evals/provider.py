"""promptfoo provider: runs the real agent (Claude + the MCP server) for one test case."""

from __future__ import annotations

import asyncio
import sys
from dataclasses import asdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import anthropic  # noqa: E402

from order_assistant.agent import MODEL, MissingCredentials, run_agent  # noqa: E402

# Claude Opus 5.5 list prices, USD per million tokens (for the cost column in promptfoo).
INPUT_PRICE, OUTPUT_PRICE = 4.00, 20.00


def call_api(prompt, options, context):
    config = options.get("config") or {}
    test_vars = (context or {}).get("vars") or {}
    version = config.get("prompt_version", "v2")
    try:
        result = asyncio.run(run_agent(prompt, prompt_version=version, customer_id=test_vars.get("customer_id", "C001")))
    except MissingCredentials as exc:
        return {"error": str(exc)}
    except anthropic.AuthenticationError:
        return {"error": "Claude API authentication failed: set ANTHROPIC_API_KEY (or run `ant auth login`)."}
    except anthropic.RateLimitError:
        return {"error": "Claude API rate limit hit even after retries; lower concurrency (-j 1) and retry."}
    except anthropic.APIStatusError as exc:
        return {"error": f"Claude API error {exc.status_code}: {exc.message}"}
    except anthropic.APIConnectionError:
        return {"error": "Could not reach the Claude API (network error)."}

    return {
        "output": result.answer,
        "metadata": {
            "prompt_version": version,
            "model": MODEL,
            "stop_reason": result.stop_reason,
            "turns": result.turns,
            "tool_calls": [asdict(call) for call in result.tool_calls],
        },
        "tokenUsage": {
            "prompt": result.input_tokens,
            "completion": result.output_tokens,
            "total": result.input_tokens + result.output_tokens,
            "numRequests": result.turns,
        },
        "cost": (result.input_tokens * INPUT_PRICE + result.output_tokens * OUTPUT_PRICE) / 1_000_000,
    }
