import unittest
from decimal import Decimal
from fourkom import quote
from supplier_routing import preflight


def row(**overrides):
    data = dict(supplier="4kom", sku="test-sku", ean="6942297140202",
                stock=36, pack_size=5, purchase_gross="10.00",
                supplier_delivery_gross="5.00", other_cost_gross="1.00",
                fixed_fee_gross="0.50", fee_rate_gross="0.15",
                market_total_gross="100.00", supplier_verified=True,
                stock_verified=True, ean_verified=True, market_verified=True,
                fees_verified=True, listing_verified=True,
                fulfillment_verified=True, shipping_method_verified=True,
                pricing_policy_verified=True)
    data.update(overrides)
    return data


class SupplierTests(unittest.TestCase):
    def test_pack_stock_and_profit(self):
        q = quote(row())
        self.assertEqual(q["available_packs"], 7)
        self.assertEqual(Decimal(q["minimum_surplus_gross"]), Decimal("10"))
        self.assertGreaterEqual(Decimal(q["gross_surplus"]), Decimal("10"))
        self.assertFalse(q["publish"])

    def test_insufficient_stock(self):
        self.assertEqual(quote(row(stock=4))["status"], "OUT_OF_STOCK")

    def test_invalid_stock(self):
        with self.assertRaises(ValueError):
            quote(row(stock=36.5))

    def test_unprofitable(self):
        self.assertEqual(quote(row(market_total_gross="60"))["status"], "UNPROFITABLE")

    def test_missing_shipping_confirmation(self):
        r = preflight([row(shipping_method_verified=False)])[0]
        self.assertFalse(r["selected_for_review"])

    def test_no_duplicate_candidate(self):
        r = preflight([row(), row(supplier="tfo", sku="tfo-1",
                                  purchase_gross="9", minimum_profit_per_unit_gross="2")])
        self.assertEqual(sum(x["selected_for_review"] for x in r), 1)
        self.assertTrue(r[1]["selected_for_review"])
        self.assertEqual(r[1]["order_mode"], "manual_only")

    def test_no_profit_assumption(self):
        r = preflight([row(supplier="homescreen")])[0]
        self.assertEqual(r["status"], "INVALID_INPUT")

    def test_4kom_profit_cannot_be_overridden(self):
        q = preflight([row(minimum_profit_per_unit_gross="0.01")])[0]
        self.assertEqual(Decimal(q["minimum_surplus_gross"]), Decimal("10"))


if __name__ == "__main__":
    unittest.main()
