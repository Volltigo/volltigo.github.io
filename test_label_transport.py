from unittest import TestCase, main
from unittest.mock import patch
from label_transport import preview_linked_shipment, LabelError

ID = "ba88f0fb-acf3-438a-877e-580da50c0874"
ORDER_ID = "31896452-2de1-11e9-bced-352ab82ad9cd"
PDF = b"%PDF-1.4\nDOCUMENT\n%%EOF\n"
ORDER = {"validate_only": False, "products":[{"sku":"S","quantity":1}],
         "shipping_address":dict(firstname="A",lastname="B",address1="C",postcode="D",city="E",country="PL")}

class Answer:
    def __init__(self, value=None, mime="application/json", data=b"", status=200):
        self.value, self.data, self.status_code=value,data,status
        self.headers={"Content-Type":mime}
    def __enter__(self): return self
    def __exit__(self, *exc): return False
    def json(self): return self.value
    def iter_content(self, chunk_size): yield self.data

class Session:
    def __init__(self, waybill="W", supplier=200):
        self.waybill, self.supplier=waybill,supplier
        self.requests=[]
    def get(self, url, **kwargs):
        self.requests.append((url,kwargs))
        if "/checkout-forms/" in url: return Answer({"shipments":[{"waybill":self.waybill}]})
        return Answer({"id":ID,"packages":[{"waybill":"W"}]})
    def post(self, url, **kwargs):
        self.requests.append((url,kwargs))
        if url.endswith("/label"): return Answer(mime="application/pdf",data=PDF)
        return Answer({"valid":True,"shipping_label":{"valid":True,"attached":False}},status=self.supplier)

class TestLabel(TestCase):
    def run_preview(self, session):
        with patch.dict("os.environ",{"VOLTIGO_LABEL_PREVIEW":"1"}):
            return preview_linked_shipment(session,"allegro-key","supplier-key",ORDER_ID,ID,ORDER)
    def test_preview_never_places_order(self):
        session=Session()
        self.assertTrue(self.run_preview(session)["valid"])
        self.assertEqual(len(session.requests),4)
        self.assertTrue(session.requests[-1][1]["json"]["validate_only"])
        self.assertFalse(ORDER["validate_only"])
        self.assertNotIn("X-API-Key",session.requests[2][1]["headers"])
        self.assertNotIn("Authorization",session.requests[3][1]["headers"])
        self.assertTrue(all(not opts["allow_redirects"] for _,opts in session.requests))
    def test_no_link_no_pdf_or_vendor(self):
        session=Session(waybill="other")
        with self.assertRaises(LabelError): self.run_preview(session)
        self.assertEqual(len(session.requests),2)
    def test_supplier_403_stops(self):
        with self.assertRaisesRegex(LabelError,"403"): self.run_preview(Session(supplier=403))
    def test_disabled_has_no_io(self):
        session=Session()
        with patch.dict("os.environ",{"VOLTIGO_LABEL_PREVIEW":"0"}):
            with self.assertRaises(LabelError): preview_linked_shipment(session,"A","B",ORDER_ID,ID,ORDER)
        self.assertEqual(session.requests,[])

if __name__=="__main__": main()
