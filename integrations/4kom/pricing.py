"""4KOM pricing prototype. No network access or publishing side effects.

All supplier and customer prices are gross PLN. Compare total delivered prices
for identical EANs. Fee rate is the effective commission on the total collected;
pass the effective deductible VAT factor for that fee, or 1 for conservative
non-deductible treatment. Never use unverified fees or market data to publish.
"""
from decimal import Decimal as D, ROUND_CEILING

def dec(value):
    v = D(str(value))
    if not v.is_finite():
        raise ValueError("Non-finite input")
    return v

def supplier_delivery(gross_basket, carrier_gross):
    basket, carrier = map(dec, (gross_basket, carrier_gross))
    if basket < 0 or carrier < 0:
        raise ValueError("Negative cost")
    # Conservative at the ambiguous exact thresholds until supplier confirms.
    if basket > D("400"):
        return D("0")
    return carrier + (D("19.90") if basket <= D("100") else D("0"))

def quote(*, purchase_gross, carrier_gross, fee_rate, minimum_profit_net,
          market_total_gross, stock, other_cost_net, purchase_vat_factor,
          delivery_vat_factor, sale_vat_factor, fee_vat_factor,
          market_verified=False, fees_verified=False):
    purchase, carrier, fee, profit, market, other, pv, dv, sv, fv = map(
        dec, (purchase_gross, carrier_gross, fee_rate, minimum_profit_net,
              market_total_gross, other_cost_net, purchase_vat_factor,
              delivery_vat_factor, sale_vat_factor, fee_vat_factor))
    if min(purchase, carrier, fee, profit, market, other) < 0 or min(pv,dv,sv,fv) < 1:
        raise ValueError("Invalid costs or VAT")
    denominator = 1/sv - fee/fv
    if denominator <= 0 or fee >= 1:
        raise ValueError("Invalid commission")
    shipping = supplier_delivery(purchase, carrier)
    cost = purchase/pv + shipping/dv + other
    floor = ((cost + profit)/denominator).quantize(D("0.01"), rounding=ROUND_CEILING)
    if stock <= 0:
        status = "OUT_OF_STOCK"
    elif not market_verified or not fees_verified or market <= 0:
        status = "UNVERIFIED"
    elif market < floor:
        status = "UNPROFITABLE"
    else:
        status = "CANDIDATE"
    return {"minimum_total_gross": str(floor), "supplier_shipping_gross": str(shipping),
            "market_total_gross": str(market), "status": status,
            "publish": False}
