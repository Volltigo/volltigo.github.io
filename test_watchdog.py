import sqlite3
import unittest
from unittest.mock import patch, Mock
import watchdog as w

class WatchdogTest(unittest.TestCase):
    def test_only_transient_exhausted_drafts_are_retried(self):
        c=sqlite3.connect(":memory:")
        c.execute("CREATE TABLE allegro_queue (sku TEXT, status TEXT, offer_id TEXT, attempted_count INTEGER, updated_at TEXT, reason TEXT)")
        for sku,state,oid,n,reason in [
            ("net","retry","",6,"Read timed out"),
            ("gpsr","retry","",6,"Brak danych producenta"),
            ("linked","retry","123",6,"HTTP 429"),
            ("live","processing","",6,"HTTP 429"),
            ("fresh","retry","",3,"HTTP 429"),
        ]:
            c.execute("INSERT INTO allegro_queue VALUES (?,?,?,?,datetime('now','-2 hours'),?)",(sku,state,oid,n,reason))
        self.assertEqual(w.requeue_transient(c),1)
        self.assertEqual(dict(c.execute("SELECT sku,attempted_count FROM allegro_queue")),{"net":0,"gpsr":6,"linked":6,"live":6,"fresh":3})
    def test_worker_restarts_only_after_exit_and_backoff(self):
        old=Mock()
        old.is_alive.return_value=True
        spec={"target":lambda:None,"args":(),"thread":old,"next_start":0,"starts":1}
        with patch.object(w,"WORKERS",{"a":spec}),patch.object(w.threading,"Thread") as make:
            w.ensure_workers(100)
            make.assert_not_called()
            old.is_alive.return_value=False
            w.ensure_workers(105)
            make.assert_called_once()
            self.assertEqual(spec["starts"],2)
            spec["thread"].is_alive.return_value=False
            w.ensure_workers(110)
            make.assert_called_once()
