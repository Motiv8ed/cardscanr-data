"""Offline regressions for distinct ordinary-search and sold-page contracts."""
import os
import subprocess
import sys
from types import ModuleType
import unittest
from pathlib import Path
from unittest.mock import patch

from cardscanr_market_engine.browser_lifecycle_policy import (
    ordinary_search_matches_job_query, url_matches_job_query,
)


def _import_offline_x11():
    # The tests patch every GUI observation and never open a display. Windows
    # CI need not install an X11 client merely to test this polling logic.
    try:
        from tools import linux_x11_ebay_search
    except ModuleNotFoundError as exc:
        if exc.name != "Xlib":
            raise
        stub = ModuleType("Xlib")
        stub.X = ModuleType("Xlib.X")
        stub.display = ModuleType("Xlib.display")
        with patch.dict(sys.modules, {"Xlib": stub}):
            from tools import linux_x11_ebay_search
    return linux_x11_ebay_search


class SearchStageTests(unittest.TestCase):
    def test_ordinary_search_not_sold_evidence_in_four_markets(self):
        for market, host in (("AU","ebay.com.au"),("US","ebay.com"),("GB","ebay.co.uk"),("CA","ebay.ca")):
            with self.subTest(market=market):
                url=f"https://www.{host}/sch/i.html?_nkw=Golbat+42+Pokemon"
                self.assertTrue(ordinary_search_matches_job_query("Golbat 42 Pokemon",url,market))
                self.assertFalse(url_matches_job_query("Golbat 42 Pokemon",url))
                self.assertFalse(ordinary_search_matches_job_query("Golbat 43 Pokemon",url,market))

    def test_wrong_host_path_query_and_ambiguity_rejected(self):
        for url in (
            "https://www.ebay.com.au.evil.test/sch/i.html?_nkw=Golbat+42",
            "https://www.ebay.com/sch/i.html?_nkw=Golbat+42",
            "https://www.ebay.com.au/ebaylive/search?_nkw=Golbat+42",
            "https://www.ebay.com.au/error?_nkw=Golbat+42",
            "http://www.ebay.com.au/sch/i.html?_nkw=Golbat+42",
            "https://www.ebay.com.au:123/sch/i.html?_nkw=Golbat+42",
            "https://user@www.ebay.com.au/sch/i.html?_nkw=Golbat+42",
            "https://www.ebay.com.au/sch/i.html?_nkw=Golbat+43",
            "https://www.ebay.com.au/sch/i.html?_nkw=Golbat+42&_nkw=Golbat+43",
            "https://www.ebay.com.au/sch/i.html?_nkw=Golbat+42&_NKW=Golbat+43",
        ):
            with self.subTest(url=url):
                self.assertFalse(ordinary_search_matches_job_query("Golbat 42",url,"AU"))

    def test_sold_contract_preserved(self):
        url="https://www.ebay.com.au/sch/i.html?_nkw=Golbat+42&LH_Sold=1"
        self.assertTrue(url_matches_job_query("Golbat 42",url))
        self.assertFalse(url_matches_job_query("Golbat 43",url))

    def test_wait_results_accepts_delayed_matching_ordinary_url(self):
        x11 = _import_offline_x11()
        stale="https://www.ebay.com.au/sch/i.html?_nkw=Jolteon+89"
        correct="https://www.ebay.com.au/sch/i.html?_nkw=Golbat+42"
        with patch.dict(os.environ,{"CARDSCANR_MARKET":"AU"}), \
             patch.object(x11,"title",return_value="Golbat 42 for sale | eBay"), \
             patch.object(x11,"cdp_active_url",side_effect=[stale,stale,correct,correct]), \
             patch.object(x11,"time"):
            receipt=x11.wait_results("Golbat 42",timeout=2)
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["url"],correct)
        self.assertFalse(url_matches_job_query("Golbat 42",correct))

    def test_wait_results_never_accepts_wrong_query_or_challenge(self):
        x11 = _import_offline_x11()
        url="https://www.ebay.com.au/sch/i.html?_nkw=Golbat+43"
        with patch.dict(os.environ,{"CARDSCANR_MARKET":"AU"}), \
             patch.object(x11,"title",return_value="Golbat 42 for sale | eBay"), \
             patch.object(x11,"cdp_active_url",return_value=url),patch.object(x11,"time"):
            self.assertFalse(x11.wait_results("Golbat 42",timeout=1)["ok"])
        with patch.object(x11,"title",return_value="Security measure | eBay"), \
             patch.object(x11,"cdp_active_url",return_value=url),patch.object(x11,"time"):
            result=x11.wait_results("Golbat 42",timeout=1)
        self.assertFalse(result["ok"])
        self.assertTrue(result["challenge"])

    def test_tracked_shell_scripts_are_lf(self):
        root=Path(__file__).resolve().parents[1]
        names=subprocess.check_output(["git","ls-files","*.sh"],cwd=root,text=True).splitlines()
        self.assertTrue(names)
        for name in names:
            self.assertNotIn(b"\r",(root/name).read_bytes(),name)
        self.assertIn("*.sh text eol=lf",(root/".gitattributes").read_text())


if __name__=="__main__":
    unittest.main()
