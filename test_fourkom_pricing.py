import unittest
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from fourkom_pricing import quote, screen_catalog, valid_gtin

class PricingTests(unittest.TestCase):
    def setUp(self):
        self.args = dict(purchase_gross="50", stock=10, fee_net_rate=".15",
                         market_total_gross="119", shipping_gross="12.90",
                         reserve_net="2", market_source="authorized_price_feed",
                         market_observed_at=datetime.now(timezone.utc).isoformat(),
                         supplier_costs_confirmed=True, delivery_compatible=True)

    def test_candidate(self):
        q = quote(**self.args)
        self.assertEqual(q["status"], "candidate")
        self.assertGreaterEqual(Decimal(q["profit_net"]), Decimal("5"))
        self.assertEqual(q["proposed_total_gross"], "118.99")

    def test_below_floor(self):
        self.assertEqual(quote(**dict(self.args, market_total_gross="80"))["reason"], "below_profit_floor")

    def test_cost_guards(self):
        self.assertEqual(quote(**dict(self.args, supplier_costs_confirmed=False))["status"], "blocked")
        self.assertEqual(quote(**dict(self.args, stock=0))["status"], "blocked")

    def test_stale_market(self):
        old = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        self.assertEqual(quote(**dict(self.args, market_observed_at=old))["reason"], "stale_market_data")

    def test_thresholds(self):
        self.assertEqual(quote(**dict(self.args, purchase_gross="100"))["handling_gross"], "19.90")
        self.assertEqual(quote(**dict(self.args, purchase_gross="100.01"))["handling_gross"], "0")
        self.assertEqual(quote(**dict(self.args, purchase_gross="400", shipping_waived=True))["shipping_gross"], "12.90")

    def test_existing_ean(self):
        self.assertTrue(valid_gtin("4006381333931"))
        q = screen_catalog([{"sku":"X","ean":"4006381333931"}], ["04006381333931"])
        self.assertEqual(q[0]["reason"], "existing_ean_compare_suppliers")

if __name__ == "__main__":
    unittest.main()
