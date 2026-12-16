"""Unified supplier preflight. Does not publish or place orders.
All prices are gross PLN. Purchase price is for one supplier sellable unit;
delivery, other fees, fixed fees and market total are for one complete pack.
Only independently verified supplier data may enter a future publication worker.
"""
import os
from decimal import Decimal
from flask import jsonify, request
from fourkom import quote, MIN_PROFIT_GROSS
from pricing import pricing_ready

SUPPLIERS = {
    "homescreen": {"name": "HomeScreen", "feed_var": "HOMESCREEN_CSV_URL",
                   "order_mode": "api_after_verification"},
    "4kom": {"name": "4KOM", "feed_var": "FOURKOM_FEED_URL",
             "order_mode": "manual_only"},
    "tfo": {"name": "TelForceOne", "feed_var": "TFO_CSV_URL",
            "order_mode": "manual_only"},
}


def evaluate(row):
    supplier = str(row.get("supplier", "")).strip().lower()
    if supplier not in SUPPLIERS:
        raise ValueError("Unknown supplier")
    policy = SUPPLIERS[supplier]
    if not str(row.get("sku", "")).strip():
        raise ValueError("Supplier SKU required")
    minimum = MIN_PROFIT_GROSS if supplier == "4kom" else row["minimum_profit_per_unit_gross"]
    result = quote(row, min_profit_per_unit=minimum)
    result.update(supplier=supplier, sku=str(row["sku"]).strip(),
                  order_mode=policy["order_mode"], publish=False)
    if result["eligible_for_review"] and not (
        row.get("fulfillment_verified") is True
        and row.get("shipping_method_verified") is True
        and row.get("pricing_policy_verified") is True
    ):
        result.update(status="FULFILLMENT_OR_POLICY_UNVERIFIED",
                      eligible_for_review=False)
    return result


def preflight(rows):
    results = []
    for row in rows:
        try:
            if not isinstance(row, dict):
                raise ValueError("Expected object")
            results.append(evaluate(row))
        except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
            results.append({"supplier":str(row.get("supplier","")) if isinstance(row,dict) else "",
                            "sku":str(row.get("sku","")) if isinstance(row,dict) else "",
                            "status":"INVALID_INPUT", "eligible_for_review":False, "publish":False})
    # One candidate per EAN and pack size, never combine stock from suppliers.
    winners = {}
    for result in results:
        if not result.get("eligible_for_review"):
            continue
        key = (result["ean"], result["pack_size"])
        score = (Decimal(result["gross_surplus"]), result["available_packs"])
        old = winners.get(key)
        if old is None or score > old[0]:
            winners[key] = (score, result)
    selected = {id(v[1]) for v in winners.values()}
    for result in results:
        result["selected_for_review"] = id(result) in selected
    return results


def register_suppliers(app, protected):
    @app.get("/api/suppliers/status")
    @protected
    def suppliers_status():
        ready, reason = pricing_ready()
        return jsonify(mode="preflight_only", automatic_publication=False,
                       suppliers=[dict(id=k, name=p["name"],
                                       feed_configured=bool(os.getenv(p["feed_var"])),
                                       order_mode=p["order_mode"],
                                       missing_feed_variable=None if os.getenv(p["feed_var"]) else p["feed_var"])
                                  for k,p in SUPPLIERS.items()],
                       homescreen_pricing_ready=ready, homescreen_pricing_reason=reason)

    @app.post("/api/suppliers/preflight")
    @protected
    def suppliers_preflight():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict) or not isinstance(payload.get("products"), list):
            return jsonify(error="Expected products list"), 400
        if len(payload["products"]) > 500:
            return jsonify(error="Maximum 500 per batch"), 400
        return jsonify(mode="preflight_only", results=preflight(payload["products"]))
