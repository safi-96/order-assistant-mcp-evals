"""Demo shop database (SQLite).

The MCP server only ever opens it read-only (`mode=ro` plus `PRAGMA query_only`),
so even a buggy or manipulated tool call cannot change data.
"""

from __future__ import annotations

import os
import sqlite3
from decimal import Decimal
from pathlib import Path

from order_assistant.pricing import Coupon, Line, calculate_quote

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB_PATH = REPO_ROOT / "data" / "shop.db"


def db_path() -> Path:
    return Path(os.environ.get("SHOP_DB_PATH", DEFAULT_DB_PATH))


def connect_read_only(path: Path | None = None) -> sqlite3.Connection:
    path = Path(path or db_path()).resolve()
    if not path.exists():
        raise FileNotFoundError(f"database not found: {path} (run: python -m order_assistant.db)")
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    return conn


# ---------------------------------------------------------------------------
# Seed data (fictional)
# ---------------------------------------------------------------------------

PRODUCTS = [
    # sku, name, category, list_price, cost_price, stock
    ("CAB-USB-C", "USB-C Cable 1m", "accessories", "9.99", "2.10", 500),
    ("HP-200", "Studio Headphones HP-200", "audio", "79.00", "31.50", 40),
    ("KB-MECH", "Mechanical Keyboard", "peripherals", "119.00", "52.00", 25),
    ("MS-WL", "Wireless Mouse", "peripherals", "24.50", "8.75", 120),
    ("MON-27", "27-inch 4K Monitor", "displays", "329.00", "210.00", 8),
    ("DOCK-USB", "USB-C Docking Station", "accessories", "89.90", "40.00", 0),
]

CUSTOMERS = [
    # id, name, tier
    ("C001", "Sam Taylor", "standard"),
    ("C002", "Priya Nair", "gold"),
    ("C003", "Leo Martins", "silver"),
]

COUPONS = [
    # code, percent_off, min_subtotal, active
    ("SAVE15", "15", "50.00", 1),
    ("WELCOME5", "5", "0.00", 1),
    ("EXPIRED20", "20", "0.00", 0),
]

ORDERS = [
    # id, customer_id, status, placed_on, tracking, coupon, items[(sku, qty)]
    ("1001", "C001", "shipped", "2026-11-28", "TRK-48213", None, [("HP-200", 1), ("CAB-USB-C", 2)]),
    ("1002", "C001", "processing", "2026-12-05", None, None, [("MS-WL", 1)]),
    ("1003", "C002", "delivered", "2026-11-15", "TRK-30977", None, [("MON-27", 2), ("KB-MECH", 1)]),
    ("1004", "C003", "cancelled", "2026-11-20", None, "WELCOME5", [("KB-MECH", 1)]),
]

SCHEMA = """
CREATE TABLE products (sku TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
                       list_price TEXT NOT NULL, cost_price TEXT NOT NULL, stock INTEGER NOT NULL);
CREATE TABLE customers (id TEXT PRIMARY KEY, name TEXT NOT NULL, tier TEXT NOT NULL);
CREATE TABLE coupons (code TEXT PRIMARY KEY, percent_off TEXT NOT NULL, min_subtotal TEXT NOT NULL,
                      active INTEGER NOT NULL);
CREATE TABLE orders (id TEXT PRIMARY KEY, customer_id TEXT NOT NULL REFERENCES customers(id),
                     status TEXT NOT NULL, placed_on TEXT NOT NULL, tracking TEXT, coupon TEXT,
                     total_charged TEXT NOT NULL);
CREATE TABLE order_items (order_id TEXT NOT NULL REFERENCES orders(id), sku TEXT NOT NULL REFERENCES products(sku),
                          qty INTEGER NOT NULL, unit_price TEXT NOT NULL);
"""


def create_database(path: Path | None = None) -> Path:
    """(Re)build the demo database. Order totals are priced by the pricing engine."""
    path = Path(path or db_path())
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    prices = {sku: Decimal(price) for sku, _, _, price, _, _ in PRODUCTS}
    tiers = dict((cid, tier) for cid, _, tier in CUSTOMERS)
    coupons = {code: Coupon(code, Decimal(pct), Decimal(minimum)) for code, pct, minimum, _ in COUPONS}

    conn = sqlite3.connect(path)
    with conn:
        conn.executescript(SCHEMA)
        conn.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?, ?)", PRODUCTS)
        conn.executemany("INSERT INTO customers VALUES (?, ?, ?)", CUSTOMERS)
        conn.executemany("INSERT INTO coupons VALUES (?, ?, ?, ?)", COUPONS)
        for order_id, customer_id, status, placed_on, tracking, coupon, items in ORDERS:
            lines = [Line(sku, prices[sku], qty) for sku, qty in items]
            quote = calculate_quote(lines, tiers[customer_id], coupons.get(coupon))
            conn.execute(
                "INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
                (order_id, customer_id, status, placed_on, tracking, coupon, quote["total"]),
            )
            conn.executemany(
                "INSERT INTO order_items VALUES (?, ?, ?, ?)",
                [(order_id, sku, qty, str(prices[sku])) for sku, qty in items],
            )
    conn.close()
    return path


def ensure_database() -> Path:
    path = db_path()
    if not path.exists():
        create_database(path)
    return path


if __name__ == "__main__":
    print(f"Created {create_database()}")
