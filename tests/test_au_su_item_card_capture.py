"""Offline rendered AU result-card extraction regression; no provider traffic."""
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlparse

import pytest
from cardscanr_market_engine.providers.post_sold_capture_cdp import COLLECT_CANDIDATES_JS
from cardscanr_market_engine.providers.ebay_browser_provider import collect_candidate_dicts, is_price_range_text

ORIGIN="https://www.ebay.com.au/sch/i.html"
def make_card(i, price="AU $12.00", sold="Sold 12 Dec 2026", condition="Pre-owned", extra="", href=None):
    return (
        f'<li class="su-item-card"><a href="{href or "https://www.ebay.com.au/itm/"+str(i)}">'
        '<div class="su-item-card__title">Charizard Base Set 4/102 Holo</div></a>'
        f'<span class="su-item-card__price">{price}</span>'
        f'<span class="signal">{sold}</span><div class="su-item-card__subtitle">{condition}</div>{extra}</li>'
    )

def render_fixture(page, html):
    # Fulfil the synthetic AU document from memory; abort all other requests.
    page.route("**/*",lambda r:r.fulfill(status=200,content_type="text/html",body=html) if r.request.url==ORIGIN else r.abort())
    page.goto(ORIGIN)
    try:
        direct=page.evaluate(COLLECT_CANDIDATES_JS,{"maxResults":200})
        assert direct==collect_candidate_dicts(page,max_results=200)
        return direct
    finally:
        page.unroute("**/*")

def launch():
    playwright=pytest.importorskip("playwright.sync_api")
    chrome=Path(os.environ.get("ProgramFiles","C:/Program Files"))/"Google/Chrome/Application/chrome.exe"
    if not chrome.is_file():
        pytest.skip("installed Chrome required")
    return playwright,chrome

def test_au_su_item_card_extraction():
    p,chrome=launch()
    a=123456789010
    html='<ul class="srp-results">'+''.join((
        make_card(a),
        make_card(a+1,price="AU $1.00 to AU $15.00",condition="Near Mint"),
        make_card(a+2,sold="Active"),
        make_card(a+3,extra='<span class="su-item-card__price">AU $7.00</span>'),
        make_card(a+4,extra=f'<a href="https://www.ebay.com.au/itm/{a+99}">other</a>'),
        make_card(a+5,href="https://www.ebay.com.au.example/itm/123456789015"),
        make_card(a+6,extra='<span class="signal">Sold 11 Dec 2026</span>'),
        make_card(a+7,extra='<div class="su-item-card__subtitle">Lightly Played</div>',condition="Near Mint"),
        make_card(a+8,extra='<span class="su-item-card__price" style="display:none">AU $999.00</span>'),
        make_card(a+9,price='<s>AU $15.00</s>',extra='<span class="su-item-card__price">AU $10.00</span>'),
        make_card(a),
    ))+'</ul>'+make_card(a+10)+'<a href="https://www.ebay.com.au/itm/123456789099">recommendation</a>'
    with p.sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=str(chrome),headless=True,args=["--disable-background-networking"])
        try:
            page=browser.new_page(service_workers="block")
            rows=render_fixture(page,html)
            by_id={int(r["href"].split("/")[-1]):r for r in rows}
            assert set(by_id)=={a,a+1,a+7,a+8}
            assert len(rows)==4
            assert by_id[a]["priceText"]=="AU $12.00"
            assert by_id[a]["conditionText"]=="pre-owned"
            assert by_id[a]["soldDateText"]=="Sold 12 Dec 2026"
            assert by_id[a]["titleSource"]=="su-item-card__title"
            assert is_price_range_text(by_id[a+1]["priceText"])
            assert by_id[a+1]["conditionText"]=="near mint"
            assert by_id[a+7]["conditionText"]==""
            assert by_id[a+8]["priceText"]=="AU $12.00"
        finally:
            browser.close()

def test_saved_au_captures():
    root=os.environ.get("CSR_AU_CAPTURE_ROOT")
    if not root:
        pytest.skip("operator-supplied local capture root required")
    from bs4 import BeautifulSoup
    p,chrome=launch()
    total=0
    captures=0
    ranges=0
    with p.sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=str(chrome),headless=True,args=["--disable-background-networking"])
        try:
            page=browser.new_page(service_workers="block")
            dirs=sorted((x for x in Path(root).iterdir() if x.is_dir()),key=lambda x:x.stat().st_mtime,reverse=True)[:30]
            for d in dirs:
                for meta in sorted(d.rglob("*_meta.json"),key=lambda x:x.stat().st_mtime,reverse=True)[:1]:
                    m=json.loads(meta.read_text(encoding="utf-8-sig"))
                    if urlparse(m.get("target_url","")).hostname not in ("www.ebay.com.au","ebay.com.au"):
                        continue
                    if m.get("status")!="SUCCESS" or m.get("target_match") is not True or not m.get("sold_state",{}).get("SOLD_STATE_VERIFIED"):
                        continue
                    hp=meta.with_name(meta.name.removesuffix("_meta.json")+".html")
                    assert hp.resolve()==Path(m["html_path"]).resolve()
                    b=hp.read_bytes()
                    assert hashlib.sha256(b).hexdigest()==m["html_sha256"]
                    soup=BeautifulSoup(b,"html.parser")
                    cards=soup.select(".srp-results li.su-item-card")
                    if not cards:
                        continue
                    # Replay saved result markup only; strip executable/remote embeds.
                    # Not a full CSS/browser-state or independent paid-sale verification.
                    for card in cards:
                        for node in card.select("script,style,link,iframe,object,embed,img,video,audio,source"):
                            node.decompose()
                    html='<ul class="srp-results">'+''.join(map(str,cards))+'</ul>'
                    rows=render_fixture(page,html)
                    assert len(rows)>0
                    assert all(r["priceText"] and r["soldDateText"].startswith("Sold ") and r["titleSource"]=="su-item-card__title" for r in rows)
                    total+=len(rows)
                    ranges+=sum(is_price_range_text(r["priceText"]) for r in rows)
                    captures+=1
                if captures>=5:
                    break
            assert captures==5
            print(f"SAVED_AU_REPLAY captures={captures} rows={total} ranges={ranges}")
        finally:
            browser.close()
