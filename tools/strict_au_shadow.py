"""Offline AU strict matcher candidate. No provider, DB, scheduler or live imports.

The caller MUST independently verify catalogue identity and observed listing
fields from a trusted, immutable capture. This module cannot authenticate them.
Do not build VerifiedSale from query echoes, inferred defaults, legacy matcher
flags or unverified saved evidence. Not wired into the runtime.
"""
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re

from cardscanr_market_engine.filters import filter_comps
from cardscanr_market_engine.models import MarketPriceKey, SoldComp, EvaluatedComp


@dataclass(frozen=True)
class Printing:
    printing_id: str
    set_code: str
    full_number: str
    language: str
    variant: str
    condition: str


@dataclass(frozen=True)
class VerifiedSale:
    # Independent observed data, not the requested identity.
    identity: Printing
    listing_id: str
    listing_url: str
    sold_at: datetime
    paid_aud: Decimal
    capture_ref: str
    sold_single_verified: bool
    paid_amount_verified: bool


def clean(value):
    return isinstance(value, str) and bool(value) and value.strip() == value


def token(value):
    return value.strip().lower().replace("-", "_").replace(" ", "_") if isinstance(value, str) else ""


def lang(value):
    value = token(value)
    return {"jp": "ja", "jpn": "ja", "japanese": "ja", "english": "en", "eng": "en"}.get(value, value)


def condition(value):
    value = token(value)
    return {"nm": "near_mint", "lp": "lightly_played", "mp": "moderately_played",
            "hp": "heavily_played", "dmg": "damaged"}.get(value, value)


def amount(value):
    try:
        x = Decimal(str(value))
        return x if x.is_finite() and x > 0 and x == x.quantize(Decimal("0.01")) else None
    except (InvalidOperation, ValueError, TypeError):
        return None


def aware(value):
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def complete(identity):
    return (
        isinstance(identity, Printing)
        and all(clean(v) for v in (identity.printing_id, identity.set_code, identity.full_number,
                                   identity.language, identity.variant, identity.condition))
        and all(token(v) not in {"unknown", "none", "unreviewed", "unspecified", "raw"}
                for v in (identity.printing_id, identity.set_code, identity.language))
        # Initial lane: printed numerator/denominator, explicit ordinary raw finish.
        # Hold special/graded/promo and nonfraction numbers for separate contracts.
        and re.fullmatch(r"[A-Za-z]*[0-9]+[A-Za-z]*/[A-Za-z]*[0-9]+[A-Za-z]*", identity.full_number)
        and token(identity.variant) in {"non_holo", "holo", "reverse_holo"}
        and condition(identity.condition) in {"near_mint", "lightly_played", "moderately_played",
                                              "heavily_played", "damaged"}
    )


def same_printing(a, b):
    return complete(a) and complete(b) and (
        a.printing_id, a.set_code, a.full_number, lang(a.language), token(a.variant), condition(a.condition)
    ) == (
        b.printing_id, b.set_code, b.full_number, lang(b.language), token(b.variant), condition(b.condition)
    )


def strict_reason(key, canonical, comp, proof, as_of):
    if key.game.lower() != "pokemon" or key.market_country.upper() != "AU" or key.currency.upper() != "AUD":
        return "strict_scope_mismatch"
    if not complete(canonical):
        return "strict_canonical_identity_incomplete"
    # An existing key may not be silently enriched by a caller's guessed identity.
    key_identity = Printing(key.raw.get("physical_printing_id", ""), key.set_code or "",
                            key.collector_number, key.language, key.variant, key.condition)
    if not same_printing(key_identity, canonical):
        return "strict_key_catalogue_mismatch"
    if not isinstance(proof, VerifiedSale) or not clean(proof.capture_ref):
        return "strict_missing_independent_capture"
    if proof.sold_single_verified is not True or proof.paid_amount_verified is not True:
        return "strict_unverified_sold_or_paid_amount"
    if not same_printing(canonical, proof.identity):
        return "strict_observed_printing_mismatch"
    if not clean(proof.listing_id) or not re.fullmatch(r"[0-9]{9,15}", proof.listing_id):
        return "strict_invalid_listing_id"
    url = "https://www.ebay.com.au/itm/" + proof.listing_id
    if proof.listing_url != url or comp.listing_url != url or comp.source_listing_id not in {
            proof.listing_id, "ebay-" + proof.listing_id}:
        return "strict_listing_link_mismatch"
    if comp.currency.upper() != "AUD" or amount(comp.sold_price) is None or amount(comp.sold_price) != amount(proof.paid_aud):
        return "strict_paid_amount_mismatch"
    if not all(aware(t) for t in (as_of, comp.sold_date, proof.sold_at)):
        return "strict_missing_sold_date"
    if comp.sold_date != proof.sold_at or proof.sold_at > as_of or proof.sold_at.year < 1995:
        return "strict_sold_date_mismatch"
    # Missing raw condition cannot inherit the query's condition.
    if condition(comp.condition_text) != condition(proof.identity.condition):
        return "strict_condition_evidence_missing_or_conflicting"
    return None


def strict_filter(key, canonical, comps, proofs, as_of):
    """Offline candidate screen; preserve all legacy rejections.
    proofs is keyed by canonical numeric listing id; no guessing missing proofs.
    Repeated accepted listing IDs are rejected, not counted twice.
    """
    # First apply the legacy safety screen per listing. Rejected weak evidence
    # must not participate in outlier computation for the strict subset.
    results = []
    ids = set()
    for comp in comps:
        old = filter_comps(key, [comp])[0]
        listing_id = re.sub(r"^ebay-", "", comp.source_listing_id)
        reason = old.rejection_reason or strict_reason(key, canonical, comp, proofs.get(listing_id), as_of)
        if reason is None and listing_id in ids:
            reason = "strict_duplicate_listing"
        if reason is None:
            ids.add(listing_id)
        results.append(replace(old, included_in_estimate=reason is None, rejection_reason=reason))
    # Use existing outlier logic only over the surviving strict evidence.
    # Reapply the existing filter to survivors, preserving its original decisions.
    survivors = [r.comp for r in results if r.included_in_estimate]
    screened = iter(filter_comps(key, survivors))
    return [next(screened) if r.included_in_estimate else r for r in results]


def self_test():
    now = datetime(2026, 12, 16, tzinfo=timezone.utc)
    sold = datetime(2026, 12, 15, tzinfo=timezone.utc)
    ident = Printing("synthetic-print-1", "base1", "4/102", "en", "holo", "near_mint")
    key = MarketPriceKey("key1", "pokemon", "Charizard", "charizard", "Base Set", "base1",
                         "4/102", "en", "holo", "near_mint", "au", "aud", "fixture",
                         {"physical_printing_id": ident.printing_id})
    item = "100000000000"
    url = "https://www.ebay.com.au/itm/" + item
    comp = SoldComp("ebay-" + item, "English Charizard Base Set 4/102 Holo Near Mint Pokemon Card",
                    20., 0., 20., "AUD", sold, url, "Near Mint", {})
    proof = VerifiedSale(ident, item, url, sold, Decimal("20"), "fixture-capture", True, True)
    cases = []
    def check(name, actual, expected):
        assert actual == expected, (name, actual, expected)
        cases.append(name)
    def outcome(k=key, c=comp, p=proof, identity=ident):
        return strict_filter(k, identity, [c], {item: p} if p else {}, now)[0].included_in_estimate
    check("positive explicit full printing", outcome(), True)
    check("no independent proof", outcome(p=None), False)
    check("unknown variant", outcome(identity=replace(ident, variant="unknown")), False)
    check("missing key physical id", outcome(k=replace(key, raw={})), False)
    check("short key number cannot inherit full number", outcome(k=replace(key, collector_number="4")), False)
    check("wrong observed denominator", outcome(p=replace(proof, identity=replace(ident, full_number="4/101"))), False)
    check("wrong observed set", outcome(p=replace(proof, identity=replace(ident, set_code="base2"))), False)
    check("wrong observed language", outcome(p=replace(proof, identity=replace(ident, language="ja"))), False)
    check("wrong observed finish", outcome(p=replace(proof, identity=replace(ident, variant="reverse_holo"))), False)
    check("wrong observed condition", outcome(p=replace(proof, identity=replace(ident, condition="lp"))), False)
    check("missing listing condition", outcome(c=replace(comp, condition_text="")), False)
    check("unverified paid amount", outcome(p=replace(proof, paid_amount_verified=False)), False)
    check("unverified single sold item", outcome(p=replace(proof, sold_single_verified=False)), False)
    check("paid amount mismatch", outcome(p=replace(proof, paid_aud=Decimal("21"))), False)
    check("nonfinite amount", outcome(p=replace(proof, paid_aud=Decimal("NaN"))), False)
    check("missing sold date", outcome(c=replace(comp, sold_date=None)), False)
    check("future sale date", outcome(c=replace(comp, sold_date=now.replace(year=2027)), p=replace(proof, sold_at=now.replace(year=2027))), False)
    check("URL mismatch", outcome(c=replace(comp, listing_url=url+"?x")), False)
    check("wrong currency", outcome(c=replace(comp, currency="USD")), False)
    check("pick your card", outcome(c=replace(comp, title=comp.title+" Pick your card")), False)
    check("mixed lot", outcome(c=replace(comp, title=comp.title+" Mixed lot")), False)
    check("graded raw mismatch", outcome(c=replace(comp, title=comp.title+" PSA 10")), False)
    check("obscured best offer", outcome(c=replace(comp, raw_metadata={"bestOfferAccepted": True})), False)
    check("duplicate ID only counted once", sum(r.included_in_estimate for r in strict_filter(key, ident, [comp, comp], {item: proof}, now)), 1)
    check("non-AU key not admitted", outcome(k=replace(key, market_country="GB")), False)
    return cases


if __name__ == "__main__":
    print("PASS_COUNT=" + str(len(self_test())))
