"""Who is calling the MCP server, and what they may do.

The caller's identity comes from the environment the server is started with
(MCP_ROLE and MCP_CUSTOMER_ID). In production this would come from a verified
token or service account; the model never chooses it, so a prompt cannot change it.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

POLICY_PATH = Path(__file__).resolve().parents[1] / "config" / "tool_policy.json"


@dataclass(frozen=True)
class Principal:
    role: str
    customer_id: str | None
    allowed_tools: frozenset[str]
    sees_all_orders: bool

    def can_use(self, tool: str) -> bool:
        return tool in self.allowed_tools

    def can_see_order(self, order_customer_id: str) -> bool:
        return self.sees_all_orders or (self.customer_id is not None and order_customer_id == self.customer_id)


def load_principal(env: Mapping[str, str] | None = None, policy_path: Path = POLICY_PATH) -> Principal:
    env = os.environ if env is None else env
    role = env.get("MCP_ROLE", "").strip()
    customer_id = env.get("MCP_CUSTOMER_ID", "").strip() or None
    roles = json.loads(policy_path.read_text(encoding="utf-8"))["roles"]

    if role not in roles:
        # Deny by default: unknown or missing role gets no tools at all.
        return Principal(role or "<none>", customer_id, frozenset(), False)

    rule = roles[role]
    return Principal(
        role=role,
        customer_id=customer_id,
        allowed_tools=frozenset(rule["tools"]),
        sees_all_orders=rule.get("order_scope") == "all",
    )
