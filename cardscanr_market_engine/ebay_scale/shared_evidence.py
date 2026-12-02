"""Offline-only multi-card evidence ledger. No fetching, publishing or live flags.

Input must be normalized, permitted sold evidence, not diagnostic HTML or
unverified captures. Only explicit EN/JP and supported finish identities are
accepted in this first conservative pilot. One listing ID can support only
one card; conflicting observations quarantine it across all batches.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from collections import defaultdict, Counter
from dataclasses import asdict, dataclass, replace
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from urllib.parse import urlsplit

from ..filters import (_reject_reason, _collector_number_match_info,
                       _set_identity_match_info, _padded_normalized_identity,
                       detect_listing_variant, _collector_key, _detected_collector_numbers, _card_name_matches)
from ..models import MarketPriceKey, SoldComp


@dataclass(frozen=True)
class EvidenceBatch:
    source_id: str
    comps: tuple[SoldComp, ...]
    permitted_sold_evidence: bool
    diagnostic_only: bool = False


_FINISH = {"non_holo": r"\b(?:non[- ]holo|non[- ]holographic)\b",
           "reverse_holo": r"\breverse[- ]holo(?:graphic)?\b",
           "holo": r"\bholo(?:graphic)?\b"}


def _eligible(comp: SoldComp, now: datetime) -> bool:
    try:
        url = urlsplit(comp.listing_url)
        ident = re.fullmatch(r"/itm/(?:[^/]+/)?(\d{9,15})/?", url.path)
        return bool(ident and url.scheme == "https" and url.netloc in {"www.ebay.com.au", "ebay.com.au"}
            and ident.group(1) == comp.source_listing_id and comp.currency == "AUD"
            and comp.sold_date is not None and comp.sold_date.utcoffset() is not None
            and now-timedelta(days=30) <= comp.sold_date <= now
            and all(math.isfinite(x) for x in (comp.sold_price, comp.shipping_price, comp.total_price))
            and .01 <= comp.sold_price <= 10_000_000 and 0 <= comp.shipping_price <= 10_000_000
            and abs(comp.total_price-comp.sold_price-comp.shipping_price) < .011
            and not any(comp.raw_metadata.get(k) for k in ("diagnosticOnly", "notAPricingDataSource", "bestOffer", "best_offer", "priceRangeListing", "price_range_listing", "soldPriceObscured", "askingPriceUsedAsSold", "unsold")))
    except (ValueError, TypeError, OverflowError):
        return False


class CatalogueIndex:
    """Strict full-number pilot; never accept a short or conflicting number."""
    def __init__(self, cards: tuple[MarketPriceKey, ...]):
        self.by_number = defaultdict(list)
        for card in cards:
            number = _collector_key(card.collector_number)
            if "/" in number:
                self.by_number[number].append(card)

    def candidates(self, title: str) -> tuple[MarketPriceKey, ...]:
        numbers, _ = _detected_collector_numbers(title)
        keys = {_collector_key(n) for n in numbers}
        # More than one full collector number can indicate a bundle or an
        # alternate printing. Keep this pilot conservative.
        if len(keys) != 1:
            return ()
        return tuple(self.by_number.get(next(iter(keys)), ()))


def _identity(comp: SoldComp, index: CatalogueIndex) -> list[str]:
    title = comp.title.lower()
    # Do not guess language, special ball patterns, grades or condition.
    if re.search(r"\b(?:master\s*ball|pok[e\u00e9]\s*ball|mirror|graded|psa|bgs|cgc)\b",title):
        return []
    languages = [lang for lang, pattern in (("en",r"\b(?:english|eng)\b"),("jp",r"\b(?:japanese|jpn|jp)\b")) if re.search(pattern,title)]
    if len(languages)!=1 or not re.search(r"\b(?:raw|ungraded)\b",title):
        return []
    finish = detect_listing_variant(title)
    if finish not in _FINISH or not re.search(_FINISH[finish],title):
        return []
    title_only = replace(comp, raw_metadata={})
    normalized = _padded_normalized_identity(title_only)
    # The index must not turn a listing with multiple explicit full numbers
    # into a uniquely matched sale merely because one number is in scope.
    matches=[]
    for card in index.candidates(normalized):
        if (card.game != "pokemon" or card.market_country != "AU" or card.currency != "AUD"
            or card.language not in {languages[0], "ja" if languages[0]=="jp" else "en"}
            or card.variant != finish or card.condition != "raw"):
            continue
        number=_collector_number_match_info(card,normalized)
        set_info=_set_identity_match_info(card,normalized)
        if number["quality"]!="full" or not set_info["matches"] or set_info["conflict"]:
            continue
        # Require bounded set-name/code evidence in the listing title itself.
        # Metadata can veto a candidate, but cannot manufacture its identity.
        set_name=set_info.get("requested_set_name") or ""
        set_code=set_info.get("requested_set_code") or ""
        if not any(token and re.search(r"(?<![\w])"+re.escape(token)+r"(?![\w])",normalized) for token in (set_name,set_code)):
            continue
        if not _card_name_matches(card,normalized):
            continue
        if _reject_reason(card,title_only) is None and _reject_reason(card,comp) is None:
            matches.append(card.fingerprint)
    return matches


def _digest(value) -> str:
    # Persist hashes, not original listing text or raw provider payloads.
    def encode_extra(obj):
        if isinstance(obj,datetime):
            return {"datetime":obj.isoformat()}
        raise TypeError("Unsupported evidence digest value")
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":"),ensure_ascii=True,default=encode_extra).encode()).hexdigest()


class SharedEvidenceLedger:
    def __init__(self, path: Path, *, catalogue_release: str):
        if not catalogue_release.strip():raise ValueError("CATALOGUE_RELEASE_REQUIRED")
        self.path=path
        self.catalogue_release=catalogue_release
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript("""CREATE TABLE IF NOT EXISTS ledger_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS batches(id TEXT PRIMARY KEY, digest TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sales(id TEXT PRIMARY KEY, card TEXT NOT NULL, cents INTEGER NOT NULL,
                    sold_at TEXT NOT NULL, batch TEXT NOT NULL, quarantined INTEGER NOT NULL DEFAULT 0);
                CREATE INDEX IF NOT EXISTS recent_sales ON sales(quarantined,sold_at);""")
            db.execute("BEGIN IMMEDIATE")
            prior=db.execute("SELECT value FROM ledger_meta WHERE key='release'").fetchone()
            if prior is None:
                if db.execute("SELECT 1 FROM batches LIMIT 1").fetchone() or db.execute("SELECT 1 FROM sales LIMIT 1").fetchone():
                    raise ValueError("UNVERSIONED_LEDGER_REQUIRES_REBUILD")
                db.execute("INSERT INTO ledger_meta VALUES ('release',?)",(catalogue_release,))
            elif prior[0]!=catalogue_release:
                raise ValueError("CATALOGUE_RELEASE_MISMATCH")

    def ingest(self, batch: EvidenceBatch, catalogue: tuple[MarketPriceKey,...], *, now: datetime) -> dict:
        if not batch.permitted_sold_evidence or batch.diagnostic_only or not batch.source_id.strip():
            raise ValueError("PERMITTED_NORMALIZED_SOLD_EVIDENCE_REQUIRED")
        if now.utcoffset() is None or len({c.fingerprint for c in catalogue})!=len(catalogue):
            raise ValueError("UNAMBIGUOUS_CATALOGUE_AND_AWARE_CLOCK_REQUIRED")
        catalogue_digest=_digest(sorted(_digest(asdict(c)) for c in catalogue))
        # Bind every row, including rejected evidence, to the immutable source ID.
        # Ageing alone cannot change the identity of an already ingested batch.
        digest=_digest(sorted(_digest(asdict(c)) for c in batch.comps))
        counts=Counter(); observations=[]
        index=CatalogueIndex(catalogue)
        for comp in batch.comps:
            counts["rows"]+=1
            if not _eligible(comp,now):
                counts["ineligible"]+=1;continue
            matches=_identity(comp,index)
            if len(matches)!=1:
                counts["ambiguous" if matches else "unmatched"]+=1;continue
            observations.append((comp.source_listing_id,matches[0],round(comp.sold_price*100),comp.sold_date.astimezone(timezone.utc).isoformat()))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            prior=db.execute("SELECT value FROM ledger_meta WHERE key='catalogue_digest'").fetchone()
            if prior is None:
                db.execute("INSERT INTO ledger_meta VALUES ('catalogue_digest',?)",(catalogue_digest,))
            elif prior[0]!=catalogue_digest:
                raise ValueError("CATALOGUE_CONTENT_CHANGED_WITHIN_RELEASE")
            old=db.execute("SELECT digest FROM batches WHERE id=?",(batch.source_id,)).fetchone()
            if old:
                if old[0]!=digest:raise ValueError("BATCH_CONTENT_CHANGED")
                return {"replayed":True,"inserted":0,"livePricesWritten":0}
            db.execute("INSERT INTO batches VALUES (?,?)",(batch.source_id,digest))
            for listing,card,cents,sold_at in observations:
                prior=db.execute("SELECT card,cents,sold_at,quarantined FROM sales WHERE id=?",(listing,)).fetchone()
                if prior is None:
                    db.execute("INSERT INTO sales(id,card,cents,sold_at,batch) VALUES (?,?,?,?,?)",(listing,card,cents,sold_at,batch.source_id));counts["inserted"]+=1
                elif prior[:3]!=(card,cents,sold_at):
                    db.execute("UPDATE sales SET quarantined=1 WHERE id=?",(listing,));counts["conflicts"]+=1
                else:counts["duplicate"]+=1
        return {**counts,"replayed":False,"livePricesWritten":0}

    def candidates(self, *, now: datetime) -> dict:
        """Shadow estimates only: >=5 distinct recent sales and narrow spread."""
        if now.utcoffset() is None:raise ValueError("AWARE_CLOCK_REQUIRED")
        groups=defaultdict(list)
        with closing(sqlite3.connect(self.path)) as db:
            lower=(now-timedelta(days=30)).astimezone(timezone.utc).isoformat()
            upper=now.astimezone(timezone.utc).isoformat()
            for card,cents,stamp in db.execute("SELECT card,cents,sold_at FROM sales WHERE quarantined=0 AND sold_at BETWEEN ? AND ?",(lower,upper)):
                if now-timedelta(days=30)<=datetime.fromisoformat(stamp)<=now:groups[card].append(cents)
        ready={};needs={}
        for card,values in groups.items():
            if len(values)<5 or max(values)/min(values)>2.5:
                needs[card]=len(values);continue
            ready[card]={"distinctSales":len(values),"shadowMedianAUD":round(median(values)/100,2)}
        return {"catalogueRelease":self.catalogue_release,"distinctCardsWithEvidence":len(groups),"shadowReadyCards":len(ready),"candidates":ready,
                "insufficientOrWideSpread":needs,"livePricesWritten":0}
