"""Differential price check.

Replays a fixed set of quotes through the OLD pricing code (from git or a file) and
the NEW pricing code (this checkout), and reports every quote whose numbers changed.
Unit tests only check the cases someone thought of; this catches a quiet change in
cases nobody wrote a test for.

Exit code 1 when any price changed, unless --allow-changes is given (CI passes it
only when the pull request carries the `pricing-change-approved` label).

    python scripts/price_diff.py --base-ref origin/main
    python scripts/price_diff.py --base-file old_pricing.py
"""

from __future__ import annotations

import argparse
import importlib.util
import random
import subprocess
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from order_assistant.db import COUPONS, PRODUCTS  # noqa: E402

PRICING_PATH = "order_assistant/pricing.py"
FIELDS = ("subtotal", "bulk_discount", "discount_source", "discount", "shipping", "tax", "total")


def load_pricing(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses need the module registered
    spec.loader.exec_module(module)
    return module


def replay_quotes(count: int = 400, seed: int = 7) -> list[dict]:
    """A fixed, repeatable set of baskets. In production this would be a sample of real recent quotes."""
    rng = random.Random(seed)
    catalogue = [(sku, price) for sku, _, _, price, _, _ in PRODUCTS] + [("EDGE-A", "0.99"), ("EDGE-B", "33.33")]
    coupons = [None] + [(code, pct, minimum) for code, pct, minimum, active in COUPONS if active]
    quotes = []
    for _ in range(count):
        lines = [
            (sku, price, rng.choice([1, 1, 1, 2, 3, 4, 9, 10, 11, 12, 25]))
            for sku, price in rng.sample(catalogue, rng.randint(1, 3))
        ]
        quotes.append({"lines": lines, "tier": rng.choice(["standard", "silver", "gold"]), "coupon": rng.choice(coupons)})
    return quotes


def price(module, quote: dict) -> dict:
    lines = [module.Line(sku, Decimal(p), qty) for sku, p, qty in quote["lines"]]
    coupon = None
    if quote["coupon"]:
        code, pct, minimum = quote["coupon"]
        coupon = module.Coupon(code, Decimal(pct), Decimal(minimum))
    return module.calculate_quote(lines, quote["tier"], coupon)


def describe(quote: dict) -> str:
    items = ", ".join(f"{qty} x {sku} @ {p}" for sku, p, qty in quote["lines"])
    coupon = f", coupon {quote['coupon'][0]}" if quote["coupon"] else ""
    return f"{items} ({quote['tier']}{coupon})"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--base-ref", help="git ref holding the old pricing code, e.g. origin/main")
    source.add_argument("--base-file", type=Path, help="path to an old copy of pricing.py")
    parser.add_argument("--allow-changes", action="store_true", help="report changes but do not fail")
    parser.add_argument("--show", type=int, default=15, help="how many changed quotes to print")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory() as tmp:
        base_file = args.base_file
        if args.base_ref:
            shown = subprocess.run(
                ["git", "show", f"{args.base_ref}:{PRICING_PATH}"], cwd=ROOT, capture_output=True, text=True
            )
            if shown.returncode != 0:
                print(f"No {PRICING_PATH} at {args.base_ref}; nothing to compare.")
                return 0
            base_file = Path(tmp) / "pricing_base.py"
            base_file.write_text(shown.stdout, encoding="utf-8")
        old = load_pricing("pricing_base", base_file)
        new = load_pricing("pricing_head", ROOT / PRICING_PATH)

        quotes = replay_quotes()
        changed = []
        for quote in quotes:
            before, after = price(old, quote), price(new, quote)
            diffs = {f: (before[f], after[f]) for f in FIELDS if before[f] != after[f]}
            if diffs:
                changed.append((quote, diffs, Decimal(after["total"]) - Decimal(before["total"])))

    print(f"Replayed {len(quotes)} quotes through the old and new pricing code.")
    if not changed:
        print("No price changed.")
        return 0

    impact = sum(delta for _, _, delta in changed)
    print(f"PRICE CHANGE: {len(changed)} of {len(quotes)} quotes changed. "
          f"Net change in what customers pay across them: {impact:+.2f} USD.\n")
    for quote, diffs, _ in changed[: args.show]:
        detail = "; ".join(f"{f} {a} -> {b}" for f, (a, b) in diffs.items())
        print(f"  {describe(quote)}\n      {detail}")
    if len(changed) > args.show:
        print(f"  ... and {len(changed) - args.show} more")

    if args.allow_changes:
        print("\nChanges allowed (pricing-change-approved label present). The pricing owner must still review them.")
        return 0
    print("\nFAIL: prices changed. If this is intended, a human adds the 'pricing-change-approved' label "
          "and the pricing owner reviews the numbers above.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
