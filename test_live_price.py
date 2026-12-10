import sqlite3
import unittest
from unittest.mock import patch
import monitoring as m

class LivePriceTest(unittest.TestCase):
    def test_only_active_actual_prices(self):
        c=sqlite3.connect(":memory:")
        c.row_factory=sqlite3.Row
        c.execute("CREATE TABLE products (sku TEXT, ean TEXT, name TEXT)")
        c.execute("INSERT INTO products VALUES ('SKU','5901234123457','Source')")
        offer={"id":"123","external":{"id":"SKU"},"name":"Actual title","sellingMode":{"price":{"amount":"29.99","currency":"PLN"}},"publication":{"status":"ACTIVE"}}
        with patch.object(m,"db",return_value=c),patch.object(m,"allegro_get",return_value=(200,{"offers":[offer,dict(offer,id="456",publication={"status":"INACTIVE"})]})):
            self.assertEqual(m.live_price_sample("t"),[{"id":"123","sku":"SKU","ean":"5901234123457","name":"Actual title","price":"29.99","currency":"PLN"}])
