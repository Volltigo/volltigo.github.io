import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
import autopublish as bulk

class BulkTest(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/"test.sqlite"
        self.stub=patch.object(bulk,"db",self.connect)
        self.stub.start()
        self.addCleanup(self.stub.stop)
        self.addCleanup(self.temp.cleanup)
        with self.connect() as c:
            c.execute("CREATE TABLE allegro_queue (sku TEXT PRIMARY KEY, offer_id TEXT, status TEXT, reason TEXT, updated_at TEXT)")
            c.executemany("INSERT INTO allegro_queue VALUES (?,?, 'batch_ready', '', '')",[(str(i),str(10000+i)) for i in range(1001)])
    def connect(self):
        c=sqlite3.connect(self.path)
        c.row_factory=sqlite3.Row
        return c
    def counts(self):
        with self.connect() as c:
            return dict(c.execute("SELECT status,count(*) FROM allegro_queue GROUP BY status"))
    def test_batch_cap_and_report(self):
        cid=bulk.reserve_batch()
        batch=bulk.pending_batch()
        self.assertEqual(cid,batch["id"])
        rows=json.loads(batch["payload"])
        self.assertEqual(len(rows),1000)
        self.assertEqual(self.counts(),{"batch_ready":1,"bulk_pending":1000})
        resp=Mock(status_code=201)
        with patch.object(bulk,"allegro_get",return_value=(404,{})), patch.object(bulk.requests,"put",return_value=resp) as put:
            bulk.process_batch("test",batch)
            payload=put.call_args.kwargs["json"]
            self.assertEqual(payload["publication"]["action"],"ACTIVATE")
            self.assertEqual(len(payload["offerCriteria"][0]["offers"]),1000)
        self.assertEqual(bulk.pending_batch()["state"],"submitted")
        results=[{"offer":{"id":r["offer_id"]},"status":"SUCCESS"} for r in rows[:-1]]
        self.assertFalse(bulk.complete_batch(cid,rows,results))
        self.assertEqual(self.counts()["bulk_pending"],1000)
        results.append({"offer":{"id":rows[-1]["offer_id"]},"status":"FAIL","errors":[{"userMessage":"Brak wymaganych danych"}]})
        with patch.object(bulk,"allegro_get",side_effect=[(200,{"completedAt":"now"}),(200,{"tasks":results})]):
            bulk.process_batch("test",bulk.pending_batch())
        self.assertEqual(self.counts(),{"activating":999,"batch_ready":1,"draft":1})
        self.assertIsNone(bulk.pending_batch())
        with self.connect() as c:
            self.assertEqual(c.execute("SELECT reason FROM allegro_queue WHERE status='draft'").fetchone()[0],"Brak wymaganych danych")
    def test_verified_offers_have_priority_and_respect_capacity(self):
        with patch.object(bulk,"claim_batch") as claim:
            command, candidates=bulk.next_publication_work(3)
            self.assertTrue(command)
            self.assertEqual(candidates,[])
            claim.assert_not_called()
        self.assertEqual(self.counts(),{"batch_ready":998,"bulk_pending":3})

    def test_review_is_bounded_when_no_verified_offers(self):
        with self.connect() as c:
            c.execute("UPDATE allegro_queue SET status='ready'")
        with patch.object(bulk,"REVIEW_BATCH_SIZE",32):
            command,candidates=bulk.next_publication_work(1000)
        self.assertIsNone(command)
        self.assertEqual(len(candidates),32)
        self.assertEqual(self.counts(),{"checking":32,"ready":969})

    def test_pipeline_bounds_verified_backlog_and_total_capacity(self):
        with self.connect() as c:
            c.execute("UPDATE allegro_queue SET status='ready'")
            c.execute("UPDATE allegro_queue SET status='active' WHERE sku='0'")
            c.execute("UPDATE allegro_queue SET status='batch_ready' WHERE sku IN ('1','2')")
            c.execute("UPDATE allegro_queue SET status='checking' WHERE sku='3'")
            with patch.object(bulk,"REVIEW_BATCH_SIZE",4),patch.object(bulk,"MAX_PUBLISH",100):
                self.assertEqual(bulk.review_capacity(c),5)
            with patch.object(bulk,"REVIEW_BATCH_SIZE",4),patch.object(bulk,"MAX_PUBLISH",6):
                self.assertEqual(bulk.review_capacity(c),2)

    def test_rolling_publication_budget(self):
        with patch.object(bulk,"HOURLY_LIMIT",40):
            first=bulk.reserve_batch(30)
            self.assertTrue(first)
            second=bulk.reserve_batch(30)
            self.assertTrue(second)
            self.assertIsNone(bulk.reserve_batch())
        self.assertEqual(self.counts(),{"batch_ready":961,"bulk_pending":40})

    def test_429_retains_same_command(self):
        cid=bulk.reserve_batch()
        with patch.object(bulk,"allegro_get",return_value=(404,{})),patch.object(bulk.requests,"put",return_value=Mock(status_code=429)):
            bulk.process_batch("test",bulk.pending_batch())
        self.assertEqual(bulk.pending_batch()["id"],cid)
        self.assertEqual(bulk.pending_batch()["state"],"pending")
        self.assertEqual(self.counts()["bulk_pending"],1000)


class ThroughputTests(unittest.TestCase):
    def test_description_uses_text_not_markup(self):
        a={"sections":[{"items":[{"type":"TEXT","content":"<p>Etui <b>czarne</b></p>"}]}]}
        b={"sections":[{"items":[{"type":"TEXT","content":"<p>Etui czarne</p>"}]}]}
        self.assertTrue(bulk.same_description(a,b))
        b["sections"][0]["items"][0]["content"]="<p>Etui czerwone</p>"
        self.assertFalse(bulk.same_description(a,b))

    def test_supplier_description_uses_full_when_short_invalid(self):
        v=bulk.supplier_description({"description_short":"https://example.com","description":"<p>Etui czarne</p>"})
        self.assertEqual(bulk.description_text(v),"Etui czarne")

    def test_verified_ean_avoids_search(self):
        src={"ean":"5901234123457","name":"Etui czarne"}
        p={"id":"p1","ean":src["ean"],"name":src["name"]}
        with patch.object(bulk,"allegro_get",return_value=(200,p)),patch.object(bulk,"non_blocking_product_search") as lookup:
            matched,_,_=bulk.match_existing_product("t","p1",src,{})
            self.assertEqual(matched,"p1")
            lookup.assert_not_called()

    def test_conflicting_ean_never_fast_matches(self):
        src={"ean":"5901234123457","name":"Etui czarne"}
        p={"id":"p1","ean":"5901234123464","name":src["name"]}
        with patch.object(bulk,"allegro_get",return_value=(200,p)),patch.object(bulk,"non_blocking_product_search") as lookup:
            matched,_,_=bulk.match_existing_product("t","p1",src,{})
            self.assertIsNone(matched)
            lookup.assert_not_called()

if __name__=="__main__":
    unittest.main()
