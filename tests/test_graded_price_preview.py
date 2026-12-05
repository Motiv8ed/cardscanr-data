from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from cardscanr_market_engine.graded_price_preview import preview_graded_prices
from cardscanr_market_engine.models import MarketPriceKey, SoldComp
from cardscanr_market_engine.filters import filter_comps

NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)
CONFIG = SimpleNamespace(high_confidence_hours=24, medium_confidence_hours=12,
                         low_confidence_hours=6, no_comps_hours=3)
KEY = MarketPriceKey("key", "pokemon", "Wigglytuff", "wigglytuff", "Jungle", "base2",
                     "16/64", "en", "holo", "raw", "au", "aud",
                     "pokemon|en|base2|16/64|wigglytuff|holo|raw|au|aud")


def sale(ident, label, price=100, **changes):
    result = SoldComp(str(ident), "Wigglytuff Jungle 16/64 Holo " + label,
                      price, 0, price, "AUD", NOW - timedelta(days=1),
                      "https://www.ebay.com.au/itm/" + str(ident), "Used")
    return replace(result, **changes)


def preview(comps, key=KEY):
    return preview_graded_prices(key, comps, now=NOW, config=CONFIG)


def test_separate_price_estimates_per_company_grade_and_tier():
    rows = [sale(1, "PSA 10", 100), sale(2, "PSA 10", 120), sale(3, "PSA 9", 30),
            sale(4, "CGC 10", 60), sale(5, "CGC 10 Pristine", 150),
            sale(6, "raw", 5)]
    results = {p.bucket: p for p in preview(rows)}
    assert {k: v.stats.median_price for k,v in results.items()} == {
        "PSA:10:standard": 110, "PSA:9:standard": 30,
        "CGC:10:standard": 60, "CGC:10:pristine": 150}
    assert len({x.fingerprint for x in results.values()}) == 4
    assert all("|holo|graded:" in x.fingerprint for x in results.values())
    assert results["PSA:10:standard"].accepted_listing_ids == ("1", "2")
    raw = filter_comps(KEY, rows)
    assert [r.comp.source_listing_id for r in raw if r.included_in_estimate] == ["6"]


@pytest.mark.parametrize("changes", [
    {"title":"Wigglytuff Jungle 16/64 Reverse Holo PSA 10"},
    {"title":"Wigglytuff Jungle 32/64 Holo PSA 10"},
    {"title":"Wigglytuff Base Set 16/64 Holo PSA 10"},
    {"title":"Pikachu Jungle 16/64 Holo PSA 10"},
    {"title":"Wigglytuff Jungle 16 Holo PSA 10"},
    {"title":"Wigglytuff Jungle 16/64 Holo PSA 10 First Edition"},
    {"title":"Wigglytuff Jungle 16/64 Holo PSA 10 candidate"},
    {"title":"Wigglytuff Jungle 16/64 Holo PSA 10 lot of 5 cards"},
    {"title":"Wigglytuff Jungle 16/64 Holo PSA 10 replica proxy"},
    {"currency":"USD"},
    {"sold_date":None},
    {"sold_date":NOW + timedelta(days=1)},
    {"sold_price":float("nan")},
    {"listing_url":"https://example.test/itm/1"},
    {"listing_url":"https://www.ebay.com.au/itm/999"},
    {"raw_metadata":{"priceRangeListing":True}},
    {"raw_metadata":{"soldPriceObscured":True}},
])
def test_bad_evidence_never_generates_preview(changes):
    assert preview([sale(1, "PSA 10", **changes)]) == []


def test_duplicate_listing_not_counted_twice():
    a = sale(1, "PSA 10")
    assert preview([a,a])[0].stats.sample_size == 1
    assert preview([a, replace(a, sold_price=150, total_price=150)]) == []


def test_unsupported_or_generic_physical_variant_not_priced():
    for variant in ["raw", "graded", "master_ball"]:
        assert preview([sale(1, "PSA 10")], replace(KEY, variant=variant)) == []


def test_stale_sales_are_historical_only():
    result = preview([sale(1, "PSA 10", sold_date=NOW-timedelta(days=365))])[0]
    assert result.stats.median_price == 100
    assert result.stats.recommended_price is None


def test_wrong_grade_does_not_enter_explicit_bucket():
    rows = filter_comps(KEY, [sale(1, "PSA 9"), sale(2, "raw")], graded_bucket="PSA:10:standard")
    assert all(r.rejection_reason == "wrong_or_uncertain_grade" for r in rows)


@pytest.mark.parametrize("changes", [
    {"shipping_price": 10, "total_price": 110},
    {"listing_url": "https://example.test/itm/1"},
    {"raw_metadata": {"soldPriceObscured": True}},
    {"raw_metadata": {"priceRangeListing": True}},
])
def test_conflicting_duplicate_sale_evidence_is_rejected_in_either_order(changes):
    a = sale(1, "PSA 10")
    b = replace(a, **changes)
    assert preview([a, b]) == []
    assert preview([b, a]) == []
