"""A scripted stand-in for the Claude client, so the agent can be tested without an API key."""

from types import SimpleNamespace


class FakeMessages:
    def __init__(self, replies):
        self.replies = list(replies)
        self.requests = []

    async def create(self, **kwargs):
        self.requests.append({**kwargs, "messages": list(kwargs["messages"])})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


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
