"""Local chat page for the order assistant.

    python -m order_assistant.web            then open http://127.0.0.1:8000

Each message goes through the same path as everything else: this server -> agent
(Claude) -> MCP server -> shop database. The page shows the tool calls behind each
answer and the server's audit log. It listens on 127.0.0.1 only.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
from collections import OrderedDict
from dataclasses import asdict
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

import anthropic

from order_assistant.agent import MODEL, REFUSAL_ANSWER, MissingCredentials, run_agent
from order_assistant.db import CUSTOMERS, ensure_database
from order_assistant.mcp_server import DEFAULT_AUDIT_LOG
from order_assistant.policy import POLICY_PATH
from order_assistant.prompts import SYSTEM_PROMPTS

PAGE = Path(__file__).resolve().parent / "static" / "chat.html"
MAX_MESSAGE_CHARS = 2000
MAX_BODY_BYTES = 10_000
MAX_CONVERSATIONS = 100
AUDIT_RECORDS = 25

# Returns the Claude client for each request; None means the default client.
make_client = None


def roles() -> dict[str, str]:
    policy = json.loads(POLICY_PATH.read_text(encoding="utf-8"))["roles"]
    return {name: rule.get("description", "") for name, rule in policy.items()}


def options() -> dict:
    return {
        "model": MODEL,
        "customers": [{"id": cid, "name": name, "tier": tier} for cid, name, tier in CUSTOMERS],
        "roles": [{"id": name, "description": text} for name, text in roles().items()],
        "prompt_versions": sorted(SYSTEM_PROMPTS, reverse=True),
    }


def audit_records(limit: int = AUDIT_RECORDS) -> list[dict]:
    path = Path(os.environ.get("AUDIT_LOG_PATH", DEFAULT_AUDIT_LOG))
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()[-limit:]
    return [json.loads(line) for line in reversed(lines) if line.strip()]


class Conversations:
    """Chat histories kept in memory, one per browser chat. The oldest are dropped first."""

    def __init__(self) -> None:
        self._items: OrderedDict[str, dict] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, conversation_id: str, settings: tuple) -> dict:
        with self._lock:
            conversation = self._items.get(conversation_id)
            if conversation is None or conversation["settings"] != settings:
                # New chat, or the customer / role / prompt changed: start again.
                conversation = {"settings": settings, "messages": [], "lock": threading.Lock()}
                self._items[conversation_id] = conversation
            self._items.move_to_end(conversation_id)
            while len(self._items) > MAX_CONVERSATIONS:
                self._items.popitem(last=False)
            return conversation


CONVERSATIONS = Conversations()


class ChatRequestError(ValueError):
    pass


def parse_chat_request(body: dict) -> tuple[str, str, str, str, str]:
    message = str(body.get("message", "")).strip()
    conversation_id = str(body.get("conversation_id", "")).strip()
    customer_id = body.get("customer_id")
    role = body.get("role")
    prompt_version = body.get("prompt_version")

    if not message:
        raise ChatRequestError("Type a message first.")
    if len(message) > MAX_MESSAGE_CHARS:
        raise ChatRequestError(f"Messages are limited to {MAX_MESSAGE_CHARS} characters.")
    if not conversation_id or len(conversation_id) > 100:
        raise ChatRequestError("Missing conversation id.")
    if customer_id not in {cid for cid, _, _ in CUSTOMERS}:
        raise ChatRequestError("Unknown customer.")
    if role not in roles():
        raise ChatRequestError("Unknown role.")
    if prompt_version not in SYSTEM_PROMPTS:
        raise ChatRequestError("Unknown prompt version.")
    return message, conversation_id, customer_id, role, prompt_version


def chat(body: dict) -> tuple[HTTPStatus, dict]:
    try:
        message, conversation_id, customer_id, role, prompt_version = parse_chat_request(body)
    except ChatRequestError as exc:
        return HTTPStatus.BAD_REQUEST, {"error": str(exc)}

    conversation = CONVERSATIONS.get(conversation_id, (customer_id, role, prompt_version))
    with conversation["lock"]:
        try:
            result = asyncio.run(
                run_agent(
                    message,
                    prompt_version=prompt_version,
                    role=role,
                    customer_id=customer_id,
                    client=make_client() if make_client else None,
                    history=conversation["messages"],
                )
            )
        except MissingCredentials as exc:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"error": str(exc)}
        except anthropic.AuthenticationError:
            return HTTPStatus.SERVICE_UNAVAILABLE, {"error": "Claude rejected the API key. Check ANTHROPIC_API_KEY."}
        except anthropic.RateLimitError:
            return HTTPStatus.TOO_MANY_REQUESTS, {"error": "Claude API rate limit reached. Wait a moment and try again."}
        except anthropic.APIStatusError as exc:
            return HTTPStatus.BAD_GATEWAY, {"error": f"Claude API error {exc.status_code}: {exc.message}"}
        except anthropic.APIConnectionError:
            return HTTPStatus.BAD_GATEWAY, {"error": "Could not reach the Claude API. Check the internet connection."}

    return HTTPStatus.OK, {
        "answer": result.answer or REFUSAL_ANSWER,
        "tool_calls": [asdict(call) for call in result.tool_calls],
        "stop_reason": result.stop_reason,
        "turns": result.turns,
        "input_tokens": result.input_tokens,
        "output_tokens": result.output_tokens,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "OrderAssistantDemo"

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path == "/":
            self._send(HTTPStatus.OK, PAGE.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/options":
            self._json(HTTPStatus.OK, options())
        elif path == "/api/audit":
            self._json(HTTPStatus.OK, {"records": audit_records()})
        else:
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self) -> None:
        if urlparse(self.path).path != "/api/chat":
            self._json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            self._json(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": "Request too large."})
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Request body must be JSON."})
            return
        if not isinstance(body, dict):
            self._json(HTTPStatus.BAD_REQUEST, {"error": "Request body must be a JSON object."})
            return
        status, payload = chat(body)
        self._json(status, payload)

    def log_message(self, fmt: str, *args) -> None:
        if "/api/chat" in self.requestline:
            super().log_message(fmt, *args)

    def _json(self, status: HTTPStatus, payload: dict) -> None:
        self._send(status, json.dumps(payload).encode("utf-8"), "application/json")

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the order assistant chat page.")
    parser.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()

    ensure_database()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(f"Order assistant chat: http://127.0.0.1:{args.port}   (Ctrl+C to stop)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
