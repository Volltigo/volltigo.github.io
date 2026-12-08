"""Single source of truth for Voltigo pricing.

The owner chose a 30% net margin on the selling price AFTER supplier cost,
real Allegro commissions/fees, and logistics. Do not copy BaseLinker price rules.
Sales VAT currently excluded from the price formula per owner instruction.
Purchase VAT is conservatively included unless deductibility is explicitly set.
"""
import os
from decimal import Decimal, ROUND_CEILING, InvalidOperation


def setting(name, default):
    try:
        return Decimal(os.getenv(name, default))
    except (InvalidOperation, ValueError):
        raise RuntimeError("Invalid pricing configuration: " + name)


TARGET_MARGIN = setting("VOLTIGO_TARGET_MARGIN", "0.30")
PURCHASE_VAT_FACTOR = setting("VOLTIGO_PURCHASE_VAT_FACTOR", "1.23")
SALE_VAT_FACTOR = setting("VOLTIGO_SALE_VAT_FACTOR", "1")
LOGISTICS_COST = setting("VOLTIGO_LOGISTICS_COST", "8.00")
ESTIMATED_FEE_RATE = setting("VOLTIGO_ESTIMATED_FEE_RATE", "0.25")

if not Decimal("0") < TARGET_MARGIN < Decimal("0.80"):
    raise RuntimeError("Target margin outside safe bounds")
if not Decimal("1") <= PURCHASE_VAT_FACTOR <= Decimal("1.30"):
    raise RuntimeError("Invalid purchase VAT factor")
if not Decimal("1") <= SALE_VAT_FACTOR <= Decimal("1.30"):
    raise RuntimeError("Invalid sales VAT factor")
if LOGISTICS_COST < 0 or not Decimal("0") <= ESTIMATED_FEE_RATE < Decimal("0.60"):
    raise RuntimeError("Invalid logistics/fee assumptions")


def round_up(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def purchase_cost(cost_net):
    return Decimal(cost_net) * PURCHASE_VAT_FACTOR + LOGISTICS_COST


def profit_margin(price_gross, cost_net, actual_fees):
    sale_net = Decimal(price_gross) / SALE_VAT_FACTOR
    if sale_net <= 0:
        return Decimal("-1"), Decimal("-1")
    profit = sale_net - purchase_cost(cost_net) - Decimal(actual_fees)
    return profit / sale_net, profit


def initial_price(cost_net):
    # A cautious starting estimate. Actual Allegro fee preview must validate
    # every offer before it becomes ACTIVE; never rely only on this estimate.
    denominator = (Decimal("1") - TARGET_MARGIN) / SALE_VAT_FACTOR - ESTIMATED_FEE_RATE
    if denominator <= 0:
        raise ValueError("Commission estimate leaves no profitable price")
    return round_up(purchase_cost(cost_net) / denominator)


def required_price(cost_net, observed_gross, observed_fees):
    gross = Decimal(observed_gross)
    if gross <= 0:
        raise ValueError("Missing sale price for fee calculation")
    # Fee-preview is category/offer-specific; use measured effective fee rate.
    effective_fee_rate = Decimal(observed_fees) / gross
    denominator = (Decimal("1") - TARGET_MARGIN) / SALE_VAT_FACTOR - effective_fee_rate
    if denominator <= 0:
        raise ValueError("Fees too high to achieve target margin")
    # Small cushion to allow fee-preview rounding and tier discontinuities.
    return round_up(purchase_cost(cost_net) / denominator * Decimal("1.005"))
