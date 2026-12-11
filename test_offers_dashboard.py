import sqlite3
import unittest
from unittest.mock import patch
import offers_dashboard as d

class OffersDashboardTest(unittest.TestCase):
    def test_rate_persisted_and_stale(self):
        c=sqlite3.connect(":memory:")
        d.init(c)
        c.executemany("INSERT INTO voltigo_active_history VALUES (?,?)",[(1000,100),(2800,150)])
        self.assertEqual(d.rate(c,2800)["net_per_hour"],100)
        self.assertEqual(d.rate(c,2800)["net_change"],50)
        self.assertTrue(d.rate(c,3000)["stale"])
    def test_all_offers_without_status_filter(self):
        with patch.object(d,"allegro_get",return_value=(200,{"offers":[{"id":"123","name":"Etui","publication":{"status":"ACTIVE"}}],"totalCount":1})) as api:
            r,code=d.offer_page("test","ALL",0)
            self.assertEqual(code,200)
            self.assertEqual(r["offers"][0]["id"],"123")
            self.assertIsNone(r["next_offset"])
            self.assertNotIn("publication.status",api.call_args.args[2])
    def test_pagination_and_filter(self):
        offers=[{"id":str(i+1)} for i in range(100)]
        with patch.object(d,"allegro_get",return_value=(200,{"offers":offers,"totalCount":250})) as api:
            r,code=d.offer_page("test","ENDED",100)
            self.assertEqual(r["next_offset"],200)
            self.assertEqual(api.call_args.args[2]["publication.status"],"ENDED")
    def test_api_error_is_not_empty_list(self):
        with patch.object(d,"allegro_get",return_value=(429,{})):
            self.assertEqual(d.offer_page("test","ACTIVE",0),(None,429))
