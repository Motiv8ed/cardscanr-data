"""Offline graded-price previews over already captured sold listings.

Preserve the exact physical print variant and normal comparable filters. The
grade condition is separate from the print variant. No database writes, queue
operations, cache publication or marketplace navigation are allowed here.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
import math
import re
from urllib.parse import urlsplit

from .config import MarketEngineConfig
from .filters import (filter_comps, _padded_normalized_identity, _collector_number_match_info,
                      _set_identity_match_info, _card_name_matches, NON_HOLO_RE)
from .fingerprints import fingerprint_from_price_key, normalize_market_variant
from .graded_comp_discovery import group_graded_candidates
from .models import MarketPriceKey, PricingStats, SoldComp
from .pricing_stats import calculate_pricing_stats

# A generic raw/graded key is not an exact physical printing.
SUPPORTED_PRINTS = frozenset({"non_holo", "holo", "reverse_holo"})
# These descriptors require a more specific catalogue identity than a generic
# finish key can provide. Do not silently aggregate them into ordinary prints.
PRINT_AMBIGUITY = re.compile(
    r"\b(?:1st|first)\s+edition\b|\b(?:shadowless|unlimited|stamped|staff|"
    r"promo|misprint|error card|master\s*ball|pok[eé]\s*ball|cracked ice)\b", re.I,
)


@dataclass(frozen=True)
class GradedPricePreview:
    fingerprint: str
    bucket: str
    variant: str
    stats: PricingStats
    accepted_listing_ids: tuple[str, ...]


def _valid_sale(comp: SoldComp, now: datetime) -> bool:
    try:
        url = urlsplit(comp.listing_url)
        return bool(
            url.scheme == "https"
            and url.netloc.lower() in {"www.ebay.com.au", "www.ebay.com", "www.ebay.co.uk",
                                      "www.ebay.ca", "www.ebay.de", "www.ebay.fr",
                                      "www.ebay.it", "www.ebay.es"}
            and url.path.startswith("/itm/")
            and comp.source_listing_id.isdigit()
            and url.path.rstrip("/").split("/")[-1] == comp.source_listing_id
            and comp.sold_date is not None
            and comp.sold_date.tzinfo is not None
            and comp.sold_date <= now
            and all(math.isfinite(x) for x in (comp.sold_price, comp.shipping_price, comp.total_price))
            and comp.sold_price > 0 and comp.shipping_price >= 0
            and abs(comp.total_price - comp.sold_price - comp.shipping_price) <= 0.02
        )
    except (TypeError, ValueError, AttributeError, OverflowError):
        return False


def preview_graded_prices(key: MarketPriceKey, comps: list[SoldComp], *,
                          now: datetime, config: MarketEngineConfig) -> list[GradedPricePreview]:
    variant = normalize_market_variant(key.variant)
    if variant not in SUPPORTED_PRINTS:
        return []
    groups, _ = group_graded_candidates(comps)
    previews = []
    for bucket, rows in sorted(groups.items()):
        eligible = [
            row for row in rows
            if _valid_sale(row, now)
            and not PRINT_AMBIGUITY.search(row.title + " " + row.condition_text)
            and not PRINT_AMBIGUITY.search(str(row.raw_metadata.get("rawTextSnippet") or ""))
            and (variant != "non_holo" or NON_HOLO_RE.search(row.title.lower()))
        ]
        # Never change the underlying physical variant. The condition contains
        # the complete grader/grade/tier identity in the existing fingerprint.
        graded_key = replace(key, condition="graded:" + bucket.lower())
        evaluated = filter_comps(graded_key, eligible, graded_bucket=bucket)
        # Require strong independent collector number and set evidence. Never
        # admit a name-only match, even if the graded label is unambiguous.
        strict = [
            replace(item, included_in_estimate=False, rejection_reason="weak_graded_identity")
            if item.included_in_estimate and (
                _collector_number_match_info(key, _padded_normalized_identity(item.comp))["quality"] != "full"
                or not _set_identity_match_info(key, _padded_normalized_identity(item.comp))["matches"]
                or not _card_name_matches(key, _padded_normalized_identity(item.comp))
            ) else item for item in evaluated
        ]
        stats = calculate_pricing_stats(strict, now=now, config=config)
        if not stats.included_count:
            continue
        previews.append(GradedPricePreview(
            fingerprint_from_price_key(graded_key), bucket, variant, stats,
            tuple(sorted(item.comp.source_listing_id for item in strict if item.included_in_estimate)),
        ))
    return previews
