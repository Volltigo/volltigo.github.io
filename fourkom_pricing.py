"""4KOM pricing and read-only catalog screening; no Allegro publishing.
Inputs are verified, normalized data from an authorized supplier and market source.
All money is PLN; gross sales and supplier costs use 23% VAT by default.
"""
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
import csv
from datetime import datetime, timezone, timedelta

D = Decimal
CENT = D("0.01")

def dec(value):
    v = D(str(value).replace(",", "."))
    if not v.is_finite() or v < 0:
        raise ValueError("Invalid nonnegative number")
    return v

def money_up(v):
    return v.quantize(CENT, rounding=ROUND_CEILING)

def money_down(v):
    return v.quantize(CENT, rounding=ROUND_FLOOR)

def valid_gtin(ean):
    ean = str(ean).strip()
    if len(ean) not in (8, 12, 13, 14) or not ean.isascii() or not ean.isdigit():
        return False
    return (sum(int(x) * (3 if i % 2 == 0 else 1)
                for i, x in enumerate(reversed(ean[:-1]))) + int(ean[-1])) % 10 == 0

def canonical_gtin(ean):
    if not valid_gtin(ean):
        raise ValueError("Invalid GTIN")
    return str(ean).strip().zfill(14)

def quote(*, purchase_gross, stock, fee_net_rate=None, market_total_gross=None,
          shipping_gross=None, fee_fixed_net=0, reserve_net=None,
          market_observed_at=None, market_source=None, vat_factor="1.23",
          handling_small_gross="19.90", shipping_waived=False,
          delivery_compatible=False, supplier_costs_confirmed=False):
    """Price of one unit, with all buyer delivery revenue included.
    fee_net_rate is NET Allegro fee divided by gross buyer total.
    No publication readiness without confirmed actual costs and fresh market data.
    Conservative threshold treatment at exactly 100/400 until supplier confirms.
    """
    c = dec(purchase_gross)
    s = dec(stock)
    if c == 0 or s < 1:
        return {"status": "blocked", "reason": "unavailable_or_invalid_cost"}
    if (fee_net_rate is None or shipping_gross is None or reserve_net is None
            or not supplier_costs_confirmed or not delivery_compatible):
        return {"status": "blocked", "reason": "unconfirmed_costs_or_delivery"}
    vat, rate = dec(vat_factor), dec(fee_net_rate)
    if vat < 1 or rate * vat >= 1:
        raise ValueError("Invalid VAT or fee")
    handling = dec(handling_small_gross) if c <= 100 else D(0)
    shipping = D(0) if shipping_waived and c > 400 else dec(shipping_gross)
    minimum = D(3 if c <= 30 else 5 if c <= 100 else 8 if c <= 250 else 12 if c <= 500 else 20)
    other = dec(fee_fixed_net) + dec(reserve_net)
    floor = money_up((c + handling + shipping + vat * (minimum + other)) / (1 - vat * rate))
    result = {"status": "blocked", "minimum_total_gross": str(floor),
              "target_profit_net": str(minimum), "handling_gross": str(handling),
              "shipping_gross": str(shipping)}
    if market_total_gross is None or not market_observed_at or not market_source:
        return dict(result, reason="missing_verified_market_data")
    now = datetime.now(timezone.utc)
    observed = datetime.fromisoformat(market_observed_at.replace("Z", "+00:00"))
    if observed.tzinfo is None or observed > now + timedelta(minutes=5) or now - observed > timedelta(hours=24):
        return dict(result, reason="stale_market_data")
    price = money_down(max(D(0), dec(market_total_gross) - CENT))
    profit = (price - c - handling - shipping) / vat - price * rate - other
    return dict(result, status="candidate" if price >= floor and profit >= minimum else "blocked",
                reason="review_before_publication" if price >= floor and profit >= minimum else "below_profit_floor",
                proposed_total_gross=str(price), profit_net=str(money_down(profit)))

def screen_catalog(rows, existing_eans=()):
    """Normalized CSV rows; retain one candidate per GTIN, never overwrite HS.
    Required: sku, ean, purchase_gross, stock. Optional market/cost fields.
    This is screening only. No order placement or listing publication.
    """
    existing = {canonical_gtin(e) for e in existing_eans if valid_gtin(e)}
    results = []
    best = {}
    for row in rows:
        rec = {"supplier": "4KOM", "sku": row.get("sku"), "ean": row.get("ean")}
        try:
            ean = canonical_gtin(row["ean"])
            rec["ean"] = ean
            if not row.get("sku"):
                raise ValueError("Missing SKU")
            if ean in existing:
                rec.update(status="blocked", reason="existing_ean_compare_suppliers")
            else:
                rec.update(quote(purchase_gross=row["purchase_gross"], stock=row["stock"],
                    fee_net_rate=row.get("fee_net_rate") or None,
                    market_total_gross=row.get("market_total_gross") or None,
                    shipping_gross=row.get("shipping_gross") or None,
                    fee_fixed_net=row.get("fee_fixed_net") or "0",
                    reserve_net=row.get("reserve_net") or None,
                    market_observed_at=row.get("market_observed_at"),
                    market_source=row.get("market_source"),
                    shipping_waived=row.get("shipping_waived") == "true",
                    delivery_compatible=row.get("delivery_compatible") == "true",
                    supplier_costs_confirmed=row.get("supplier_costs_confirmed") == "true"))
                if rec["status"] == "candidate":
                    old = best.get(ean)
                    if old is None or dec(rec["profit_net"]) > dec(old["profit_net"]):
                        if old is not None:
                            old.update(status="blocked", reason="duplicate_ean")
                        best[ean] = rec
                    else:
                        rec.update(status="blocked", reason="duplicate_ean")
        except (ValueError, KeyError, ArithmeticError, TypeError):
            rec.update(status="blocked", reason="invalid_data")
        results.append(rec)
    return results

if __name__ == "__main__":
    import argparse
    import json
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("normalized_catalog")
    parser.add_argument("--existing-eans", help="One existing GTIN per line")
    args = parser.parse_args()
    existing = []
    if args.existing_eans:
        with open(args.existing_eans, encoding="utf-8-sig") as f:
            existing = f.read().splitlines()
    with open(args.normalized_catalog, encoding="utf-8-sig", newline="") as f:
        print(json.dumps(screen_catalog(csv.DictReader(f), existing), ensure_ascii=False))
