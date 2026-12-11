import unittest
from decimal import Decimal as D
from unittest.mock import patch
import business_model as b

class BusinessModelTest(unittest.TestCase):
    def test_candidate_covers_target_and_reserve(self):
        with patch.object(b,"purchase_cost",return_value=D("70")),patch.object(b,"SALE_VAT_FACTOR",D("1")):
            p=b.candidate_price(D("100"),D("50"),D("10"))
            self.assertEqual(p,D("86.21"))
            self.assertGreaterEqual(b.contribution(p,D("50"),p*D(".1")),D("5"))
    def test_no_candidate_if_fees_exceed_revenue(self):
        self.assertIsNone(b.candidate_price(D("100"),D("50"),D("100")))
    def test_policy_cannot_write_prices(self):
        self.assertFalse(b.POLICY["price_writes"])
    def test_targets(self):
        self.assertEqual([b.target_profit(D(x)) for x in ("10","60","150","300")],[D(x) for x in ("5","10","15","30")])

if __name__=="__main__":
    unittest.main()
