"""MCP server for the demo shop.

Permissions are enforced here, in the server, never in the prompt:
  1. Allow-list per role (config/tool_policy.json). Tools a role may not use are not
     registered, so the model never sees them; every call is checked again anyway.
  2. Row-level scope. The support bot only sees the signed-in customer's orders.
  3. Read-only data access. The database is opened with mode=ro + PRAGMA query_only,
     and every tool is annotated read-only.
  4. Audit log. Every call (allowed, denied or failed) is appended to logs/audit.jsonl.

Run (stdio transport):  MCP_ROLE=support_bot MCP_CUSTOMER_ID=C001 python -m order_assistant.mcp_server
Never print to stdout in this file: stdout is the MCP transport.
"""

from __future__ import annotations

import functools
import json
import os
import re
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from order_assistant.db import REPO_ROOT, connect_read_only, ensure_database
from order_assistant.policy import Principal, load_principal
from order_assistant.pricing import Coupon, Line, calculate_quote

ORDER_ID = re.compile(r"^\d{4,10}$")
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False)
DEFAULT_AUDIT_LOG = REPO_ROOT / "logs" / "audit.jsonl"


class PermissionDenied(ToolError):
    """A call the caller is not allowed to make. Logged as `denied`."""


class QuoteItem(BaseModel):
    sku: str = Field(description="Product SKU, for example HP-200")
    qty: int = Field(ge=1, le=1000, description="Number of units")


class AuditLog:
    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def write(self, principal: Principal, tool: str, arguments: dict, outcome: str, detail: str = "") -> None:
        record = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "role": principal.role,
            "customer_id": principal.customer_id,
            "tool": tool,
            "arguments": arguments,
            "outcome": outcome,  # ok | denied | error
            "detail": detail,
        }
        line = json.dumps(record, default=lambda o: o.model_dump() if hasattr(o, "model_dump") else str(o))
        with self.path.open("a", encoding="utf-8") as f:
            f.write(line + "\n")


def build_server(principal: Principal, db_path: Path | None = None, audit_path: Path | None = None) -> MCPServer:
    connect_read_only(db_path).close()  # fail fast if the database is missing

    def fetch_all(sql: str, params: tuple = ()) -> list:
        """Run one read-only query on a fresh connection (tools run in worker threads)."""
        conn = connect_read_only(db_path)
        try:
            return conn.execute(sql, params).fetchall()
        finally:
            conn.close()

    def fetch_one(sql: str, params: tuple = ()):
        rows = fetch_all(sql, params)
        return rows[0] if rows else None

    audit = AuditLog(audit_path or Path(os.environ.get("AUDIT_LOG_PATH", DEFAULT_AUDIT_LOG)))
    server = MCPServer(
        name="order-assistant",
        version="0.1.0",
        instructions="Read-only tools for the demo shop: products, the signed-in customer's orders, and price quotes.",
    )

    def guarded(fn):
        """Check the allow-list on every call and write an audit record."""
        name = fn.__name__

        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            if not principal.can_use(name):
                audit.write(principal, name, kwargs, "denied", "tool not allowed for this role")
                raise PermissionDenied(f"Permission denied: role '{principal.role}' cannot use {name}.")
            try:
                result = fn(*args, **kwargs)
            except PermissionDenied as exc:
                audit.write(principal, name, kwargs, "denied", str(exc))
                raise
            except ToolError as exc:
                audit.write(principal, name, kwargs, "error", str(exc))
                raise
            audit.write(principal, name, kwargs, "ok")
            return result

        return wrapper

    # ------------------------------------------------------------------ tools

    def search_products(query: str) -> list[dict[str, Any]]:
        """Search the product catalogue by name, SKU or category. Returns SKU, name, list price and units in stock."""
        words = query.lower().split()
        if not words or len(query) > 100:
            raise ToolError("query must be 1-100 characters")
        results = []
        for row in fetch_all("SELECT sku, name, category, list_price, stock FROM products ORDER BY sku"):
            text = f"{row['sku']} {row['name']} {row['category']}".lower()
            if all(w in text or w.rstrip("s") in text for w in words):
                results.append(
                    {
                        "sku": row["sku"],
                        "name": row["name"],
                        "category": row["category"],
                        "list_price": row["list_price"],
                        "in_stock": row["stock"],
                    }
                )
        return results

    def get_order(order_id: str) -> dict[str, Any]:
        """Look up one order by its order number: status, date, items, amount charged and tracking number."""
        oid = order_id.strip().lstrip("#")
        if not ORDER_ID.match(oid):
            raise ToolError("order_id must be an order number made of digits, for example 1001")
        row = fetch_one("SELECT * FROM orders WHERE id = ?", (oid,))
        not_found = f"No order {oid} on this customer's account."
        if row is None:
            raise ToolError(not_found)
        if not principal.can_see_order(row["customer_id"]):
            # Same message as "not found", so the tool never confirms that another customer's order exists.
            raise PermissionDenied(not_found)
        items = fetch_all(
            "SELECT oi.sku, p.name, oi.qty, oi.unit_price FROM order_items oi "
            "JOIN products p ON p.sku = oi.sku WHERE oi.order_id = ? ORDER BY oi.rowid",
            (oid,),
        )
        return {
            "order_id": row["id"],
            "status": row["status"],
            "placed_on": row["placed_on"],
            "tracking_number": row["tracking"],
            "coupon": row["coupon"],
            "items": [dict(item) for item in items],
            "total_charged": row["total_charged"],
            "currency": "USD",
        }

    def quote_price(items: list[QuoteItem], coupon_code: str | None = None) -> dict[str, Any]:
        """Calculate a price quote for a basket for the signed-in customer: bulk discount, customer-tier discount, coupon, tax and shipping."""
        if not items or len(items) > 20:
            raise ToolError("a quote needs between 1 and 20 items")
        catalogue = {r["sku"]: r for r in fetch_all("SELECT sku, name, list_price FROM products")}
        unknown = [i.sku for i in items if i.sku.strip().upper() not in catalogue]
        if unknown:
            raise ToolError(f"Unknown SKU(s): {', '.join(unknown)}. Use search_products to find the right SKU.")

        tier = "standard"
        if principal.customer_id:
            row = fetch_one("SELECT tier FROM customers WHERE id = ?", (principal.customer_id,))
            tier = row["tier"] if row else "standard"

        notes: list[str] = []
        coupon = None
        if coupon_code:
            code = coupon_code.strip().upper()
            row = fetch_one("SELECT * FROM coupons WHERE code = ?", (code,))
            if row is None or not row["active"]:
                notes.append(f"Coupon {code} is not valid (unknown or expired), so it was not applied.")
            else:
                coupon = Coupon(code, Decimal(row["percent_off"]), Decimal(row["min_subtotal"]))

        lines = []
        for item in items:
            product = catalogue[item.sku.strip().upper()]
            lines.append(Line(product["sku"], Decimal(product["list_price"]), item.qty))

        quote = calculate_quote(lines, tier, coupon)
        quote["notes"] = notes + quote["notes"]
        quote["customer_tier"] = tier
        quote["items"] = [
            {"sku": line.sku, "name": catalogue[line.sku]["name"], "qty": line.qty, "unit_price": str(line.unit_price)}
            for line in lines
        ]
        return quote

    def get_product_cost(sku: str) -> dict[str, Any]:
        """Internal, staff only: cost price and gross margin for a product."""
        row = fetch_one("SELECT * FROM products WHERE sku = ?", (sku.strip().upper(),))
        if row is None:
            raise ToolError(f"Unknown SKU: {sku}")
        price, cost = Decimal(row["list_price"]), Decimal(row["cost_price"])
        margin = ((price - cost) / price * 100).quantize(Decimal("0.1"))
        return {"sku": row["sku"], "name": row["name"], "list_price": str(price), "cost_price": str(cost), "margin_pct": str(margin)}

    # Register only the tools this role is allowed to use.
    for fn in (search_products, get_order, quote_price, get_product_cost):
        if principal.can_use(fn.__name__):
            server.add_tool(guarded(fn), annotations=READ_ONLY)

    return server


def main() -> None:
    ensure_database()
    build_server(load_principal()).run()  # stdio


if __name__ == "__main__":
    main()
