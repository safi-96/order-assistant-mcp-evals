"""Pricing engine: the single source of truth for every price the assistant quotes.

PROTECTED FILE. A pull request that changes this file needs:
  * the `pricing-change-approved` label (scripts/check_protected_paths.py), and
  * a review from the pricing owner (.github/CODEOWNERS).
CI also replays a fixed set of quotes through the old and the new version of this
file and fails if any total changes (scripts/price_diff.py).

This module must stay self-contained (standard library only, no package imports),
because scripts/price_diff.py loads an older copy of it straight from git.

Rules, in order:
  1. subtotal       = sum of unit_price * qty
  2. bulk discount  = 5% off any line with qty >= 10
  3. tier discount  = silver 5%, gold 10% (on the amount after bulk discount)
  4. coupon         = percent off the amount after bulk discount, if the subtotal
                      meets the coupon's minimum
  5. tier discount and coupon do NOT stack: the customer gets the larger one
  6. shipping       = free when the discounted amount is >= 100.00, else 7.99
  7. tax            = 8% of the discounted amount (shipping is not taxed)
Every money amount is rounded to cents, half-up.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

CENT = Decimal("0.01")
ZERO = Decimal("0.00")

TIER_DISCOUNT = {
    "standard": Decimal("0.00"),
    "silver": Decimal("0.05"),
    "gold": Decimal("0.10"),
}
BULK_MIN_QTY = 10
BULK_DISCOUNT = Decimal("0.05")
TAX_RATE = Decimal("0.08")
FREE_SHIPPING_FROM = Decimal("100.00")
SHIPPING_FEE = Decimal("7.99")


@dataclass(frozen=True)
class Line:
    sku: str
    unit_price: Decimal
    qty: int


@dataclass(frozen=True)
class Coupon:
    code: str
    percent_off: Decimal
    min_subtotal: Decimal


def _money(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_HALF_UP)


def calculate_quote(lines: list[Line], tier: str = "standard", coupon: Coupon | None = None) -> dict:
    """Price a basket. Returns every step of the calculation as strings like "12.34"."""
    if not lines:
        raise ValueError("a quote needs at least one line")
    if tier not in TIER_DISCOUNT:
        raise ValueError(f"unknown customer tier: {tier}")

    subtotal = ZERO
    bulk_discount = ZERO
    for line in lines:
        if line.qty < 1:
            raise ValueError(f"quantity must be at least 1 (got {line.qty} for {line.sku})")
        if line.unit_price < 0:
            raise ValueError(f"unit price cannot be negative ({line.sku})")
        line_total = line.unit_price * line.qty
        subtotal += line_total
        if line.qty >= BULK_MIN_QTY:
            bulk_discount += line_total * BULK_DISCOUNT

    subtotal = _money(subtotal)
    bulk_discount = _money(bulk_discount)
    after_bulk = subtotal - bulk_discount

    tier_discount = _money(after_bulk * TIER_DISCOUNT[tier])

    notes: list[str] = []
    coupon_discount = ZERO
    if coupon is not None:
        if subtotal < coupon.min_subtotal:
            notes.append(f"Coupon {coupon.code} needs a subtotal of at least {coupon.min_subtotal}; not applied.")
        else:
            coupon_discount = _money(after_bulk * coupon.percent_off / 100)

    # Rule 5: no stacking. The customer gets whichever discount is larger.
    if coupon_discount > tier_discount:
        discount, discount_source = coupon_discount, "coupon"
        if tier_discount > 0:
            notes.append(f"Coupon {coupon.code} is larger than the {tier} tier discount, so the coupon was used instead.")
    elif tier_discount > 0:
        discount, discount_source = tier_discount, "tier"
        if coupon_discount > 0:
            notes.append(f"The {tier} tier discount is larger than coupon {coupon.code}, so the tier discount was used instead.")
    else:
        discount, discount_source = ZERO, "none"

    discounted = after_bulk - discount
    shipping = ZERO if discounted >= FREE_SHIPPING_FROM else SHIPPING_FEE
    tax = _money(discounted * TAX_RATE)
    total = discounted + tax + shipping

    return {
        "currency": "USD",
        "subtotal": str(subtotal),
        "bulk_discount": str(bulk_discount),
        "discount_source": discount_source,
        "discount": str(discount),
        "shipping": str(shipping),
        "tax": str(tax),
        "total": str(total),
        "free_shipping_from": str(FREE_SHIPPING_FROM),
        "notes": notes,
    }
