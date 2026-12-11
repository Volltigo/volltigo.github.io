"""Fail-closed per-EAN price calculation. No external API or publishing side effects."""
from decimal import Decimal as D, ROUND_CEILING, ROUND_FLOOR

MIN_PROFIT_NET = D("2.00")
CENT = D("0.01")

def dec(value):
    v = D(str(value))
    if not v.is_finite():
        raise ValueError("Non-finite input")
    return v

def quote(*, purchase_gross, supplier_delivery_gross, fee_rate,
          market_total_gross, stock, other_cost_net, purchase_vat_factor,
          delivery_vat_factor, sale_vat_factor, fee_vat_factor,
          minimum_profit_net=MIN_PROFIT_NET, market_verified=False,
          fees_verified=False, supplier_verified=False, stock_verified=False,
          ean_verified=False, listing_verified=False):
    purchase, shipping, fee, profit, market, other, pv, dv, sv, fv = map(
        dec, (purchase_gross, supplier_delivery_gross, fee_rate, minimum_profit_net,
              market_total_gross, other_cost_net, purchase_vat_factor,
              delivery_vat_factor, sale_vat_factor, fee_vat_factor))
    if min(purchase, shipping, fee, profit, market, other) < 0 or min(pv,dv,sv,fv) < 1:
        raise ValueError("Invalid costs or VAT")
    profit = max(profit, MIN_PROFIT_NET)
    denominator = 1/sv - fee/fv
    if denominator <= 0 or fee >= 1:
        raise ValueError("Invalid commission")
    cost = purchase/pv + shipping/dv + other
    floor = ((cost + profit)/denominator).quantize(CENT, rounding=ROUND_CEILING)
    market = market.quantize(CENT, rounding=ROUND_FLOOR)
    target = max(floor, market - CENT)
    verified = all((market_verified, fees_verified, supplier_verified,
                    stock_verified, ean_verified, listing_verified))
    if stock <= 0:
        status = "OUT_OF_STOCK"
    elif not verified or market <= 0:
        status = "UNVERIFIED"
    elif market < floor:
        status = "UNPROFITABLE"
    else:
        status = "CANDIDATE"
    eligible = status == "CANDIDATE"
    return {"minimum_total_gross": str(floor),
            "supplier_shipping_gross": str(shipping),
            "market_total_gross": str(market),
            "proposed_total_gross": str(target) if eligible else None,
            "estimated_profit_net_before_income_tax": str(
                (target*denominator-cost).quantize(CENT, rounding=ROUND_FLOOR)
            ) if eligible else None,
            "status": status, "eligible_for_draft": eligible,
            "publish": False}

# Caller must verify freshness, exact EAN/variant, stock, supplier costs,
# shipping charged to customer, platform fees and listing requirements;
# compare like-for-like total delivered price. Other cost includes expected
# returns, handling, fixed platform charges, and all other per-order costs.
# Never turn eligibility into live publication without an independent
# recheck immediately before the API call. No automatic publication here.
