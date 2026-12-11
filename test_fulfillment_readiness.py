import unittest
from unittest.mock import patch
import homescreen_orders as hs

class ReadinessTest(unittest.TestCase):
    def complete(self):
        return {"gdpr":True,"own_labels":True,"auto_send":True,
                "parcel_profiles":{"TEST":[20,15,8,0.5]},
                "invoice":dict.fromkeys(("firstname","lastname","address1","postcode","city","vat_number"),"TEST")}
    @patch.object(hs,"api_key",return_value="test")
    def test_complete(self, key):
        self.assertTrue(hs.ready(self.complete()))
    @patch.object(hs,"api_key",return_value="test")
    def test_each_gate(self,key):
        for name in ("gdpr","own_labels","auto_send","parcel_profiles","invoice"):
            cfg=self.complete()
            cfg.pop(name)
            self.assertFalse(hs.ready(cfg),name)
    @patch.object(hs,"api_key",return_value="")
    def test_no_key(self,key):
        self.assertFalse(hs.ready(self.complete()))
    @patch.object(hs,"api_key",return_value="test")
    def test_no_false_consent(self,key):
        cfg=self.complete()
        cfg["gdpr"]="true"
        self.assertFalse(hs.ready(cfg))

if __name__=="__main__":
    unittest.main()
