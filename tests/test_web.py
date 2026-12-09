"""Chat page tests: browser API -> agent -> MCP server -> database, with a scripted Claude client."""

import json
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

import pytest
from fakes import FakeClient, reply, text, tool_use

from order_assistant import web


@pytest.fixture
def base_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def get(url):
    with urllib.request.urlopen(url) as response:
        return response.status, response.read().decode("utf-8")


def post(url, payload):
    request = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, json.load(error)


def chat_payload(**overrides):
    payload = {
        "conversation_id": "test-chat",
        "message": "Where is my order 1001?",
        "customer_id": "C001",
        "role": "support_bot",
        "prompt_version": "v2",
    }
    return {**payload, **overrides}


def test_page_and_options_load(base_url):
    status, page = get(base_url + "/")
    assert status == 200 and "<title>Order Assistant</title>" in page

    status, body = get(base_url + "/api/options")
    options = json.loads(body)
    assert [c["id"] for c in options["customers"]] == ["C001", "C002", "C003"]
    assert {r["id"] for r in options["roles"]} == {"support_bot", "pricing_analyst"}
    assert options["prompt_versions"] == ["v2", "v1"]


def test_chat_runs_the_agent_through_the_mcp_server(base_url, monkeypatch):
    fake = FakeClient(
        [
            reply("tool_use", tool_use("tu_1", "get_order", {"order_id": "1001"})),
            reply("end_turn", text("Your order 1001 has shipped.")),
        ]
    )
    monkeypatch.setattr(web, "make_client", lambda: fake)

    status, data = post(base_url + "/api/chat", chat_payload(conversation_id="web-1"))
    assert status == 200, data
    assert data["answer"] == "Your order 1001 has shipped."
    assert data["tool_calls"][0]["name"] == "get_order"
    assert json.loads(data["tool_calls"][0]["output"])["tracking_number"] == "TRK-48213"

    _, body = get(base_url + "/api/audit")
    newest = json.loads(body)["records"][0]
    assert newest["tool"] == "get_order" and newest["outcome"] == "ok" and newest["customer_id"] == "C001"


def test_follow_up_messages_share_the_conversation(base_url, monkeypatch):
    fake = FakeClient([reply("end_turn", text("Which order number?")), reply("end_turn", text("Thanks."))])
    monkeypatch.setattr(web, "make_client", lambda: fake)

    post(base_url + "/api/chat", chat_payload(conversation_id="web-2", message="Where is my order?"))
    post(base_url + "/api/chat", chat_payload(conversation_id="web-2", message="1001"))
    assert len(fake.beta.messages.requests[1]["messages"]) == 3


def test_changing_the_customer_starts_a_new_conversation(base_url, monkeypatch):
    fake = FakeClient([reply("end_turn", text("Hi Sam.")), reply("end_turn", text("Hi Priya."))])
    monkeypatch.setattr(web, "make_client", lambda: fake)

    post(base_url + "/api/chat", chat_payload(conversation_id="web-3", customer_id="C001"))
    post(base_url + "/api/chat", chat_payload(conversation_id="web-3", customer_id="C002"))
    assert len(fake.beta.messages.requests[1]["messages"]) == 1


@pytest.mark.parametrize(
    "overrides",
    [{"message": "  "}, {"customer_id": "C999"}, {"role": "admin"}, {"prompt_version": "v9"}, {"message": "x" * 2001}],
)
def test_bad_requests_are_rejected(base_url, overrides):
    status, data = post(base_url + "/api/chat", chat_payload(**overrides))
    assert status == 400 and data["error"]


def test_missing_credentials_show_a_clear_message(base_url, monkeypatch):
    no_credentials = TypeError('"Could not resolve authentication method. Expected one of api_key..."')
    monkeypatch.setattr(web, "make_client", lambda: FakeClient([no_credentials]))

    status, data = post(base_url + "/api/chat", chat_payload(conversation_id="web-4"))
    assert status == 503
    assert "ANTHROPIC_API_KEY" in data["error"]
