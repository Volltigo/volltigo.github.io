"""Voltigo pricing: margin after real costs; fail closed when costs are unverified.

HomeScreen account-level fulfillment fees and courier contracts are not public.
Do NOT assume free packing, no supplier fee, or zero-cost delivery.
All per-order expense inputs below are *actual gross costs borne by Voltigo*
(including any unrecoverable VAT); full delivery cost is included conservatively
even if a buyer might reimburse it separately. Separate shipping revenue must
be reconciled at order level, not silently deducted from a product cost.
"""
import os
from decimal import Decimal, ROUND_CEILING, InvalidOperation


class PricingNotReady(ValueError):
    """Missing/invalid verified cost: never list or activate at a guessed price."""


def config_decimal(name, default):
    try:
        value = Decimal(str(os.environ.get(name, default)).strip())
    except (InvalidOperation, ValueError):
        raise PricingNotReady("Invalid numeric pricing setting: " + name)
    if not value.is_finite():
        raise PricingNotReady("Non-finite pricing setting: " + name)
    return value


TARGET_MARGIN = config_decimal("VOLTIGO_TARGET_MARGIN", "0.60")
PURCHASE_VAT_FACTOR = config_decimal("VOLTIGO_PURCHASE_VAT_FACTOR", "1.23")
SALE_VAT_FACTOR = config_decimal("VOLTIGO_SALE_VAT_FACTOR", "1")
ESTIMATED_FEE_RATE = config_decimal("VOLTIGO_ESTIMATED_FEE_RATE", "0.25")
# Temporary risk allowance is a budget, NOT a verified HomeScreen courier/packing tariff.
# User authorized provisional listing while the supplier fee schedule is pending.
PROVISIONAL_MODE = os.getenv("VOLTIGO_ALLOW_PROVISIONAL_COSTS", "0") == "1"

if not Decimal("0") < TARGET_MARGIN < Decimal("0.80"):
    raise PricingNotReady("Invalid target margin")
if not Decimal("1") <= PURCHASE_VAT_FACTOR <= Decimal("1.30"):
    raise PricingNotReady("Invalid supplier VAT factor")
if not Decimal("1") <= SALE_VAT_FACTOR <= Decimal("1.30"):
    raise PricingNotReady("Invalid sales VAT factor")
if not Decimal("0") <= ESTIMATED_FEE_RATE < Decimal("0.60"):
    raise PricingNotReady("Invalid initial Allegro fee estimate")


def _verified_cost(name):
    value = os.environ.get(name)
    if value is None or not value.strip():
        raise PricingNotReady("Missing verified fulfillment charge: " + name)
    try:
        charge = Decimal(value.strip())
    except (InvalidOperation, ValueError):
        raise PricingNotReady("Invalid verified charge: " + name)
    if not charge.is_finite() or charge < 0 or charge > Decimal("10000"):
        raise PricingNotReady("Out-of-range verified charge: " + name)
    return charge


def fulfillment_cost():
    if PROVISIONAL_MODE:
        # An explicit conservative reserve for unknown carrier, packing and order
        # charges. The true amounts MUST be reconciled before promising 60% net.
        return _verified_cost("VOLTIGO_PROVISIONAL_ORDER_COST_GROSS")
    packing = _verified_cost("VOLTIGO_HOMESCREEN_PACKING_GROSS")
    courier = _verified_cost("VOLTIGO_COURIER_SHIPPING_GROSS")
    supplier_flat = _verified_cost("VOLTIGO_HOMESCREEN_FEE_GROSS")
    other = _verified_cost("VOLTIGO_OTHER_ORDER_COST_GROSS")
    return packing + courier + supplier_flat + other


def supplier_fee_rate():
    rate = _verified_cost("VOLTIGO_PROVISIONAL_SUPPLIER_FEE_RATE" if PROVISIONAL_MODE
                          else "VOLTIGO_HOMESCREEN_FEE_RATE")
    if rate > Decimal("0.50"):
        raise PricingNotReady("Supplier fee rate too large")
    return rate


def pricing_ready():
    try:
        fulfillment_cost()
        supplier_fee_rate()
    except PricingNotReady as exc:
        return False, str(exc)
    return True, "provisional_cost_reserve_active" if PROVISIONAL_MODE else "verified_cost_inputs_present"


def round_up(value):
    return value.quantize(Decimal("0.01"), rounding=ROUND_CEILING)


def purchase_cost(cost_net):
    net = Decimal(cost_net)
    if not net.is_finite() or net <= 0:
        raise PricingNotReady("Missing valid supplier purchase price")
    supplier_gross = net * PURCHASE_VAT_FACTOR
    return supplier_gross + fulfillment_cost() + net * supplier_fee_rate()


def profit_margin(price_gross, cost_net, actual_fees):
    sale_net = Decimal(price_gross) / SALE_VAT_FACTOR
    if not sale_net.is_finite() or sale_net <= 0:
        return Decimal("-1"), Decimal("-1")
    commission = Decimal(actual_fees)
    if not commission.is_finite() or commission < 0:
        raise PricingNotReady("Invalid Allegro fee preview")
    profit = sale_net - purchase_cost(cost_net) - commission
    return profit / sale_net, profit


def initial_price(cost_net):
    denominator = (Decimal("1") - TARGET_MARGIN) / SALE_VAT_FACTOR - ESTIMATED_FEE_RATE
    if denominator <= 0:
        raise PricingNotReady("Estimated Allegro fee too high for margin target")
    return round_up(purchase_cost(cost_net) / denominator)


def required_price(cost_net, observed_gross, observed_fees):
    gross = Decimal(observed_gross)
    fees = Decimal(observed_fees)
    if not gross.is_finite() or gross <= 0 or not fees.is_finite() or fees < 0:
        raise PricingNotReady("Invalid Allegro fee preview")
    effective_fee_rate = fees / gross
    denominator = (Decimal("1") - TARGET_MARGIN) / SALE_VAT_FACTOR - effective_fee_rate
    if denominator <= 0:
        raise PricingNotReady("Allegro fees too high to achieve margin target")
    # Estimate only: the final price still needs another real Allegro fee-preview.
    return round_up(purchase_cost(cost_net) / denominator * Decimal("1.005"))
