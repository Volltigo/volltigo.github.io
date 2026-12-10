import unittest
from unittest.mock import patch
import autolister as a

class IdentityTest(unittest.TestCase):
    def setUp(self):
        a._IDENTITY_CACHE.clear()
    def test_exact_ean_ignores_different_title(self):
        hit={"id":"p1","name":"Protective cover"}
        detail={"id":"p1","name":"Protective cover","ean":"5901234123457"}
        with patch.object(a,"_lookup_product_candidates",return_value=(200,[hit])), patch.object(a,"allegro_get",return_value=(200,detail)) as get:
            self.assertEqual(a.non_blocking_product_search("t","5901234123457","Etui ochronne"),("p1",""))
            self.assertEqual(a.non_blocking_product_search("t","5901234123457","Etui ochronne"),("p1",""))
            get.assert_called_once()
    def test_conflicting_ean_is_blocked(self):
        hit={"id":"p1","name":"Etui"}
        with patch.object(a,"_lookup_product_candidates",return_value=(200,[hit])), patch.object(a,"allegro_get",return_value=(200,{"id":"p1","ean":"5901234123464"})):
            self.assertIsNone(a.non_blocking_product_search("t","5901234123457","Etui")[0])
    def test_mpn_resolves_duplicate_ean(self):
        first={"id":"p1","name":"Etui"}
        second={"id":"p2","name":"Cover"}
        with patch.object(a,"_lookup_product_candidates",side_effect=[(200,[first,second]),(200,[second])]), patch.object(a,"allegro_get",return_value=(200,{"id":"p2","ean":"5901234123457","name":"Cover"})):
            self.assertEqual(a.non_blocking_product_search("t","5901234123457","Etui","ABC123"),("p2",""))
    def test_ambiguous_ean_is_blocked(self):
        with patch.object(a,"_lookup_product_candidates",return_value=(200,[{"id":"p1","name":"Etui"},{"id":"p2","name":"Etui"}])):
            self.assertIsNone(a.non_blocking_product_search("t","5901234123457","Etui")[0])
    def test_conflicting_variants_are_blocked(self):
        hit={"id":"p1","name":"Etui black"}
        with patch.object(a,"_lookup_product_candidates",return_value=(200,[hit])), patch.object(a,"allegro_get",return_value=(200,{"id":"p1","name":"Etui black","ean":"5901234123457"})):
            self.assertIsNone(a.non_blocking_product_search("t","5901234123457","Etui white")[0])
