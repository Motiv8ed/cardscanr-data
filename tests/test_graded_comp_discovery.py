from dataclasses import replace
from datetime import datetime, timezone

import pytest

from cardscanr_market_engine.graded_comp_discovery import observe_grade, group_graded_candidates
from cardscanr_market_engine.filters import filter_comps
from cardscanr_market_engine.models import MarketPriceKey, SoldComp


def comp(title, *, ident="1", condition="Graded", price=50):
    return SoldComp(ident, title, price, 0, price, "AUD",
                    datetime(2026, 12, 5, tzinfo=timezone.utc),
                    "https://example.test/itm/" + ident, condition)


@pytest.mark.parametrize("label,bucket", [
    ("PSA 10", "PSA:10:standard"),
    ("PSA9", "PSA:9:standard"),
    ("PSA GEM MT 10", "PSA:10:standard"),
    ("BGS 9.5", "BGS:9.5:standard"),
    ("CGC 10 Pristine", "CGC:10:pristine"),
    ("CGC 10", "CGC:10:standard"),
    ("BGS 10 Black Label", "BGS:10:black_label"),
    ("SGC 8.5", "SGC:8.5:standard"),
    ("ACE 8", "ACE:8:standard"),
])
def test_explicit_grade_buckets(label, bucket):
    assert observe_grade(comp("Wigglytuff Jungle 16/64 " + label)).bucket == bucket


@pytest.mark.parametrize("label", [
    "PSA", "graded", "PSA 9/10", "PSA 9-10", "PSA 9 or 10",
    "PSA 10 BGS 10", "PSA 10 candidate", "PSA 10?", "PSA 9.5",
    "PSA 8 OC", "CGC 9.5 Pristine", "CGC 10 Perfect Pristine", "not PSA 10",
])
def test_ambiguous_grade_is_never_bucketed(label):
    obs = observe_grade(comp("Wigglytuff Jungle 16/64 " + label))
    assert obs.status == "review"
    assert obs.bucket is None


def test_raw_and_missing_grade_not_inferred_from_card_number():
    assert observe_grade(comp("Wigglytuff 10/64 Jungle", condition="Raw")).status == "no_grade_signal"
    assert observe_grade(comp("Wigglytuff PSA 10", condition="Raw")).status == "review"


def test_one_page_groups_distinct_grades_and_deduplicates():
    a = comp("Wigglytuff 16/64 Jungle PSA 10", ident="a")
    b = comp("Wigglytuff 16/64 Jungle PSA 9", ident="b")
    c = comp("Wigglytuff 16/64 Jungle CGC 10", ident="c")
    d = comp("Wigglytuff 16/64 Jungle PSA 10 candidate", ident="d")
    e = comp("Wigglytuff 16/64 Jungle", ident="e", condition="Used")
    groups, review = group_graded_candidates([a, a, b, c, d, e])
    assert groups == {"PSA:10:standard":[a], "PSA:9:standard":[b], "CGC:10:standard":[c]}
    assert review == [d]


def test_conflicting_duplicate_grade_or_price_requires_review():
    a = comp("Wigglytuff 16/64 Jungle PSA 10", ident="a")
    b = replace(a, title="Wigglytuff 16/64 Jungle PSA 9")
    assert group_graded_candidates([a, b]) == ({}, [a,b])
    c = replace(a, sold_price=100)
    assert group_graded_candidates([a,c]) == ({}, [a,c])


def test_existing_raw_estimate_is_not_changed():
    key = MarketPriceKey("k", "pokemon", "Wigglytuff", "wigglytuff", "Jungle",
                         "base2", "16/64", "en", "raw", "raw", "au", "aud", "fixture")
    graded = comp("Wigglytuff Jungle 16/64 PSA 10", ident="graded", price=200)
    raw = comp("Wigglytuff Jungle 16/64 raw", ident="raw", condition="Used", price=5)
    result = filter_comps(key, [graded, raw])
    assert result[0].rejection_reason == "graded_for_raw_request"
    assert result[0].comp.raw_metadata["gradeDiscovery"]["bucket"] == "PSA:10:standard"
    assert result[1].included_in_estimate
    assert result[1].comp.raw_metadata["gradeDiscovery"]["bucket"] is None
