"""4KOM: gross-only pricing, isolated from the HomeScreen publication queue."""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR
import os
from flask import jsonify, request

CENT = D("0.01")
MIN_PROFIT_GROSS = D("2.00")

def amount(v):
    x = D(str(v))
    if not x.is_finite() or x < 0:
        raise ValueError("Invalid nonnegative amount")
    return x

def quote(row):
    ean = str(row.get("ean", "")).strip()
    if not (ean.isascii() and ean.isdigit() and len(ean) in (8,12,13,14)
            and sum(int(c)*(3 if i%2 else 1) for i,c in enumerate(reversed(ean)))%10 == 0):
        raise ValueError("Invalid EAN checksum")
    stock = int(row["stock"])
    purchase = amount(row["purchase_gross"])
    shipping = amount(row["supplier_delivery_gross"])
    other = amount(row["other_cost_gross"])
    fixed = amount(row["fixed_fee_gross"])
    rate = amount(row["fee_rate_gross"])
    market = amount(row["market_total_gross"]).quantize(CENT, rounding=ROUND_FLOOR)
    if rate >= 1:
        raise ValueError("Invalid fee rate")
    costs = purchase + shipping + other + fixed
    floor = ((costs + MIN_PROFIT_GROSS)/(1-rate)).quantize(CENT, rounding=ROUND_CEILING)
    target = max(floor, market-CENT)
    # Round commission up to avoid a sub-2 PLN result due to fee rounding.
    commission = (target*rate).quantize(CENT, rounding=ROUND_CEILING)
    surplus = target-costs-commission
    if surplus < MIN_PROFIT_GROSS:
        target += CENT
        commission = (target*rate).quantize(CENT, rounding=ROUND_CEILING)
        surplus = target-costs-commission
    verified = all(row.get(k) is True for k in ("supplier_verified","stock_verified",
        "ean_verified","market_verified","fees_verified","listing_verified"))
    status = ("OUT_OF_STOCK" if stock <= 0 else
        "UNVERIFIED" if not verified or market <= 0 else
        "UNPROFITABLE" if target > market or surplus < MIN_PROFIT_GROSS else "CANDIDATE")
    ok = status == "CANDIDATE"
    return {"ean":ean,"status":status,"minimum_total_gross":str(floor),
            "market_total_gross":str(market),"proposed_total_gross":str(target) if ok else None,
            "gross_surplus":str(surplus) if ok else None,
            "eligible_for_review":ok,"publish":False}

def register_4kom(app, protected):
    @app.get("/api/4kom/status")
    @protected
    def status_4kom():
        return jsonify({"supplier":"4KOM","currency":"PLN","basis":"gross",
            "minimum_surplus_gross":"2.00","feed_configured":bool(os.getenv("FOURKOM_FEED_URL")),
            "catalog_import_enabled":False,"market_integration_enabled":False,
            "automatic_publication":False,"mode":"calculation_only"})

    @app.post("/api/4kom/quote")
    @protected
    def quote_4kom():
        payload = request.get_json(silent=True)
        if not isinstance(payload,dict) or not isinstance(payload.get("products"),list):
            return jsonify({"error":"Expected products list"}),400
        if len(payload["products"]) > 500:
            return jsonify({"error":"Maximum 500 per batch"}),400
        results=[]
        for row in payload["products"]:
            try:
                results.append(quote(row))
            except (ValueError,TypeError,KeyError,ArithmeticError,AttributeError):
                results.append({"ean":str(row.get("ean","")) if isinstance(row,dict) else "",
                                "status":"INVALID_INPUT","publish":False})
        return jsonify({"mode":"calculation_only","results":results})
