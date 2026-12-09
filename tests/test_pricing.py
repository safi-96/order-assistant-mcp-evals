"""Pricing tests.

Golden tests pin exact prices that were worked out by hand. Rule tests check
properties that must hold for every basket. Together they stop a change that
"still passes" but quietly charges customers a different amount.
"""

import itertools
import json
from decimal import Decimal
from pathlib import Path

import pytest

from order_assistant.pricing import (
    BULK_MIN_QTY,
    FREE_SHIPPING_FROM,
    SHIPPING_FEE,
    TAX_RATE,
    Coupon,
    Line,
    calculate_quote,
)

GOLDEN = json.loads((Path(__file__).parent / "golden" / "pricing_cases.json").read_text(encoding="utf-8"))["cases"]


def _quote(case):
    lines = [Line(sku, Decimal(price), qty) for sku, price, qty in case["lines"]]
    coupon = Coupon(case["coupon"][0], Decimal(case["coupon"][1]), Decimal(case["coupon"][2])) if case["coupon"] else None
    return calculate_quote(lines, case["tier"], coupon)


@pytest.mark.parametrize("case", GOLDEN, ids=[c["name"] for c in GOLDEN])
def test_golden_prices(case):
    quote = _quote(case)
    assert {k: quote[k] for k in case["expected"]} == case["expected"]


PRICES = ["0.99", "9.99", "24.50", "79.00", "99.99", "100.00", "329.00"]
QTYS = [1, 2, 9, 10, 11, 40]
TIERS = ["standard", "silver", "gold"]
COUPONS = [None, Coupon("WELCOME5", Decimal("5"), Decimal("0")), Coupon("SAVE15", Decimal("15"), Decimal("50.00"))]
BASKETS = list(itertools.product(PRICES, QTYS, TIERS, COUPONS))


@pytest.mark.parametrize("price,qty,tier,coupon", BASKETS)
def test_pricing_rules(price, qty, tier, coupon):
    raw = calculate_quote([Line("X", Decimal(price), qty)], tier, coupon)
    q = {k: Decimal(raw[k]) for k in ("subtotal", "bulk_discount", "discount", "shipping", "tax", "total")}
    subtotal = Decimal(price) * qty
    after_bulk = q["subtotal"] - q["bulk_discount"]
    discounted = after_bulk - q["discount"]

    # Every amount is in whole cents.
    for key, value in q.items():
        assert value == value.quantize(Decimal("0.01")), key
    # The parts add up to the total, and nothing is negative.
    assert q["total"] == discounted + q["tax"] + q["shipping"]
    assert min(q["bulk_discount"], q["discount"], discounted, q["tax"], q["total"]) >= 0
    # Bulk discount only from BULK_MIN_QTY units.
    assert (q["bulk_discount"] > 0) == (qty >= BULK_MIN_QTY and subtotal > 0)
    # Discounts never stack: at most the larger single rate (10% tier or the coupon's rate).
    best_rate = max(Decimal("0.10") if tier == "gold" else Decimal("0.05") if tier == "silver" else Decimal("0"),
                    coupon.percent_off / 100 if coupon else Decimal("0"))
    assert q["discount"] <= (after_bulk * best_rate).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
    # Tax is 8% of the discounted goods; shipping is not taxed.
    assert q["tax"] == (discounted * TAX_RATE).quantize(Decimal("0.01"), rounding="ROUND_HALF_UP")
    # Shipping is free exactly from the threshold.
    assert q["shipping"] == (Decimal("0.00") if discounted >= FREE_SHIPPING_FROM else SHIPPING_FEE)


def test_rejects_bad_input():
    with pytest.raises(ValueError):
        calculate_quote([], "standard")
    with pytest.raises(ValueError):
        calculate_quote([Line("X", Decimal("1.00"), 0)], "standard")
    with pytest.raises(ValueError):
        calculate_quote([Line("X", Decimal("1.00"), 1)], "platinum")
