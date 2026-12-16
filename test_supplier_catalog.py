import unittest
from decimal import Decimal
from supplier_catalog import parse_csv

class CatalogTests(unittest.TestCase):
    def test_gross_price(self):
        rows,rejected = parse_csv(b"sku;ean;name;stock;cena brutto\nAB;6942297140202;Test;36;12,30\n")
        self.assertEqual(rejected,0)
        self.assertEqual(rows[0][-1],36)
        self.assertEqual(Decimal(rows[0][-2]),Decimal("12.30"))

    def test_net_requires_explicit_vat(self):
        with self.assertRaises(ValueError):
            parse_csv(b"sku;ean;name;stock;cena netto\nAB;6942297140202;Test;36;10\n")

    def test_net_with_vat(self):
        rows,_ = parse_csv(b"sku;ean;name;stock;cena netto;vat\nAB;6942297140202;Test;36;10;23\n")
        self.assertEqual(Decimal(rows[0][-2]),Decimal("12.30"))

    def test_duplicate_sku_refused(self):
        with self.assertRaises(RuntimeError):
            parse_csv(b"sku;ean;name;stock;cena brutto\nAB;6942297140202;Test;36;10\nAB;6942297140202;Test;5;10\n")

    def test_invalid_stock_refused(self):
        with self.assertRaises(ValueError):
            parse_csv(b"sku;ean;name;stock;cena brutto\nAB;6942297140202;Test;36.5;10\n")
