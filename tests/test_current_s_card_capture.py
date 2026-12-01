"""Local rendered DOM regression for modern sold-card markup, no network."""
from pathlib import Path
import os

import pytest

from cardscanr_market_engine.providers.post_sold_capture_cdp import COLLECT_CANDIDATES_JS
from cardscanr_market_engine.providers.ebay_browser_provider import collect_candidate_dicts, is_price_range_text


def test_current_s_card_capture():
    playwright = pytest.importorskip("playwright.sync_api")
    chrome = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe"
    if not chrome.is_file():
        pytest.skip("installed Chrome required for offline rendered fixture")

    def card(number, price, *, sold=True):
        return (
            '<li class="s-card"><a href="https://www.ebay.com.au/itm/' + str(number) + '">'
            '<div class="s-card__title">Golduck 55/165 Pokemon 151</div></a>'
            '<span class="s-card__subtitle">Pre-owned</span>'
            + ('<div class="s-card__caption">Sold 1 Dec 2026</div>' if sold else '')
            + '<div class="su-card-container__attributes__primary">'
            '<div class="s-card__attribute-row">' + price + '</div></div></li>'
        )

    def span(value):
        return '<span class="s-card__price">' + value + '</span>'

    html = '<ul class="srp-results">' + ''.join((
        card(123456789010, span("AU $3.50")),
        card(123456789011, span("AU $1.00") + span("to") + span("AU $15.00")),
        card(123456789012, span("AU $9.00"), sold=False),
        card(123456789013, span("AU $2.00") + span("AU $7.00")),
    )) + '</ul><a href="https://www.ebay.com.au/itm/123456789014">Unrelated recommendation AU $99.00</a>'
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(executable_path=str(chrome), headless=True,
                                   args=["--disable-background-networking"])
        try:
            page = browser.new_page()
            page.route("**/*", lambda route: route.abort())
            page.set_content(html)
            direct = page.evaluate(COLLECT_CANDIDATES_JS, {"maxResults": 20})
            wrapped = collect_candidate_dicts(page, max_results=20)
            assert direct == wrapped
            assert len(direct) == 2
            assert direct[0]["priceText"] == "AU $3.50"
            assert direct[0]["soldDateText"] == "Sold 1 Dec 2026"
            assert direct[0]["titleSource"] == "s-card__title"
            assert direct[1]["priceText"] == "AU $1.00 to AU $15.00"
            assert is_price_range_text(direct[1]["priceText"])
        finally:
            browser.close()
