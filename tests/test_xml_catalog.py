import io
import unittest

from xml_catalog import xml_rows


class HomeScreenXmlTests(unittest.TestCase):
    def test_multiple_products_and_nested_fields(self):
        xml = b"""<?xml version="1.0" encoding="utf-8"?>
        <catalog><products>
          <product id="100"><reference>SKU-100</reference><ean13>1234567890123</ean13>
            <wholesale_price>9.99</wholesale_price><quantity>12</quantity>
            <images><image>https://img.example/1.jpg</image></images>
          </product>
          <product id="101"><reference>SKU-101</reference><wholesale_price>13.00</wholesale_price></product>
        </products></catalog>"""
        records = list(xml_rows(io.BytesIO(xml)))
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["id"], "100")
        self.assertEqual(records[0]["reference"], "SKU-100")
        self.assertEqual(records[0]["wholesale_price"], "9.99")
        self.assertEqual(records[0]["quantity"], "12")
        self.assertEqual(records[1]["reference"], "SKU-101")
        self.assertIn("https://img.example/1.jpg", records[0]["images"])

    def test_no_product_records_fails_safely(self):
        with self.assertRaisesRegex(ValueError, "No XML product records"):
            list(xml_rows(io.BytesIO(b"<catalog><empty/></catalog>")))

    def test_malformed_xml_fails_safely(self):
        with self.assertRaisesRegex(ValueError, "Invalid HomeScreen XML"):
            list(xml_rows(io.BytesIO(b"<catalog><product></catalog>")))


if __name__ == "__main__":
    unittest.main()
