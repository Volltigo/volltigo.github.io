import unittest
from unittest.mock import Mock, patch
import allegro_throttle as gate

class RateTest(unittest.TestCase):
    def test_429_pauses_every_worker(self):
        with patch.object(gate, "_pause_until",0), patch.object(gate, "_interval",0.2), patch.object(gate.time,"monotonic",return_value=100):
            gate.observe(Mock(status_code=429,headers={"Retry-After":"90"}))
            self.assertEqual(gate._pause_until,190)
            self.assertGreater(gate._interval,0.2)
    def test_get_retry_but_not_write(self):
        rejected=Mock(status_code=429)
        accepted=Mock(status_code=200)
        for method, expected in [("GET",2),("POST",1)]:
            with patch.object(gate,"_original",side_effect=[rejected,accepted]) as req, patch.object(gate,"wait_turn"), patch.object(gate,"observe"):
                gate.gated_request(None,method,"https://api.allegro.pl/test")
                self.assertEqual(req.call_count,expected)
    def test_other_hosts_not_throttled(self):
        with patch.object(gate,"_original") as req, patch.object(gate,"wait_turn") as wait:
            gate.gated_request(None,"GET","https://b2b.homescreen.pl/test")
            req.assert_called_once()
            wait.assert_not_called()
