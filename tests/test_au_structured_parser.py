"""Offline regression for AU structured parser; no provider requests."""
from dataclasses import replace
import pytest
from cardscanr_market_engine.marketplaces import resolve_marketplace_config
from cardscanr_market_engine.models import MarketPriceKey, ProviderRequest
from cardscanr_market_engine.providers.query_builder import build_provider_search_query
from cardscanr_market_engine.providers.ebay_browser_provider import parse_candidate_dict
from cardscanr_market_engine.filters import filter_comps


def parse(changes=None, requested="near_mint"):
    m = resolve_marketplace_config(market_country="AU", currency="AUD", marketplace="ebay")
    k = MarketPriceKey("fixture", "pokemon", "Charizard", "charizard", "Base Set", "base1",
                       "4/102", "en", "holo", requested, "au", "aud", "fixture",
                       {"physical_printing_id": "synthetic"})
    r = ProviderRequest(k,m.market_country,m.currency,m.marketplace,m.provider_marketplace_id,
                        m.provider_domain,m.search_locale,m.display_name,m)
    q = build_provider_search_query(r)
    row = dict(source=".srp-results li.su-item-card", href="https://www.ebay.com.au/itm/123456789010",
               title="English Charizard Base Set 4/102 Holo Pokemon Card", titleSource="su-item-card__title",
               priceText="AU $12.00", soldDateText="Sold 12 Dec 2026", conditionText="Near Mint",
               text="Sold 12 Dec 2026\nEnglish Charizard Base Set 4/102 Holo Pokemon Card\nAU $12.00\nNear Mint")
    row.update(changes or {})
    return k, parse_candidate_dict(row,request=r,search_query=q,index=0)


def test_structured_display_candidate():
    k,c = parse()
    assert c is not None
    assert c.sold_price == 12 and c.currency == "AUD"
    assert c.raw_metadata["priceSource"] == "structured"
    assert c.raw_metadata["displayAmountOnly"] is True
    assert c.raw_metadata["preciseConditionObserved"] is True
    assert not c.raw_metadata.get("paidAmountVerified")


@pytest.mark.parametrize("changes",[
    {"priceText":""},
    {"soldDateText":""},
    {"priceText":"AU $1.00 to AU $12.00"},
    {"priceText":"US $12.00"},
    {"priceText":"$12.00"},
    {"priceText":"AU $0.00"},
    {"soldDateText":"Active"},
    {"soldDateText":"Sold 31 Feb 2026"},
    {"soldDateText":"Sold 1 Jan 2099"},
    {"soldDateText":"Sold 1 Jan 1990"},
    {"text":"Best offer accepted"},
    {"text":"x"*600+" Best offer accepted"},
    {"text":"Price is unavailable"},
    {"conditionText":"Pre-owned"},
    {"conditionText":"Brand new"},
    {"conditionText":""},
    {"conditionText":"Lightly Played"},
    {"title":""},
    {"titleSource":"scored-lines"},
    {"href":"https://www.ebay.com.au.evil.test/itm/123456789010"},
    {"href":"https://www.ebay.com.au/itm/123"},
])
def test_reject_unqualified_new_layout(changes):
    assert parse(changes)[1] is None


def test_unresolved_requested_condition():
    assert parse(requested="raw")[1] is None


def test_other_explicit_matching_condition():
    assert parse({"conditionText":"Lightly Played"},requested="lightly_played")[1] is not None


def test_legacy_fixture_preserves_fallback():
    _,c = parse({"source":"fixture","titleSource":"s-item__title","priceText":"","soldDateText":""})
    assert c is not None
    assert c.raw_metadata["priceSource"] == "fallback"
