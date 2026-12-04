"""Read-only evidence benchmark for English Pokemon 151 on eBay Australia."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from html.parser import HTMLParser
import json
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit

from ..filters import _reject_reason
from ..fingerprints import normalize_text
from .set_sweep_matcher import SetSweepCatalogueCard, _price_key_for_card, _sold_comp_from_row
from .sold_row_html import SoldResultsRow

HOST = "www.ebay.com.au"
FIELDS = {f"{base}__{slot}": slot for base in ("s-card", "s-item")
          for slot in ("title", "caption", "price")}
VOID = frozenset("area base br col embed hr img input link meta param source track wbr".split())
MONEY = re.compile(r"(?:AU\s*\$|A\$)\s*(\d+(?:,\d{3})*(?:\.\d{2})?)", re.I)
SOLD_DATE = re.compile(r"\bSold\s+(\d{1,2}\s+[A-Za-z]{3}\s+20\d{2})\b")
COLLECTOR = re.compile(r"(?<![\w/])0*(\d{1,3})\s*/\s*165(?!\d)")
SET = re.compile(r"\b(?:pokemon\s+(?:tcg\s+)?151|(?:scarlet|violet|sv)\W+(?:(?:and|violet|sv)\W+)*151|sv3pt5)\b")
ENGLISH = re.compile(r"\b(?:english|eng|en)\b")
OTHER = re.compile(r"\b(?:pick|choose|select|bundle|lot of|playset|set of|master ball|poke ball|pokeball|complete your)\b")
FINISH = re.compile(r"\b(?:reverse holo(?:foil)?|reverse|rh|non[- ]?holo(?:foil)?|non[- ]?foil|holo(?:foil)?)\b")
LISTING = re.compile(r"/itm/(?:[^/?]+/)?(\d{9,15})/?$")


class Cards(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []
        self.rows = []
        self.fields = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        classes = set((attrs.get("class") or "").split())
        if self.fields is None:
            if tag in {"li", "div"} and classes.intersection({"s-card", "s-item"}):
                self.fields = defaultdict(list)
                self.stack = [(tag, "")]
            return
        if tag == "a":
            url = urlsplit(attrs.get("href") or "")
            if not url.netloc or (url.scheme in {"", "https"} and url.netloc == HOST):
                m = LISTING.fullmatch(url.path)
                if m:
                    self.fields["ids"].append(m[1])
        if tag in VOID:
            return
        field = next((FIELDS[v] for v in sorted(classes) if v in FIELDS), "")
        if tag in {"s", "del", "script", "style"}:
            field = "ignore"
        self.stack.append((tag, field))

    def handle_endtag(self, tag):
        if self.fields is None or tag in VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                if not i:
                    self.rows.append(self.fields)
                    self.fields = None
                break

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        self.handle_endtag(tag)

    def handle_data(self, data):
        if self.fields is None or not data.strip() or any(f == "ignore" for _, f in self.stack):
            return
        data = data.strip()
        self.fields["all"].append(data)
        field = next((f for _, f in reversed(self.stack) if f), None)
        if field:
            self.fields[field].append(data)


def limited(path, limit=12 * 1024 * 1024):
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError("oversize offline input")
    return data


def read_capture(path):
    meta = json.loads(limited(path, 128 * 1024).decode("utf-8-sig"))
    origin = urlsplit(str(meta.get("targetUrl") or ""))
    if not (origin.scheme == "https" and origin.netloc == HOST and origin.path.startswith("/sch/")
            and parse_qs(origin.query).get("LH_Sold") == ["1"] and meta.get("captureOrigin") == "LIVE_BROWSER_CAPTURE"):
        raise ValueError("not a saved AU Sold capture")
    data = limited(path.with_suffix(".html"))
    if sha256(data).hexdigest() != meta.get("sha256"):
        raise ValueError("capture digest mismatch")
    stamp = datetime.fromisoformat(str(meta["captureTimestampUtc"]).replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("unbound capture time")
    return data.decode("utf-8"), stamp.astimezone(timezone(timedelta(hours=10))).date()


def audit(captures, catalogue):
    if catalogue.get("setId") != "sv3pt5" or catalogue.get("language") != "en":
        raise ValueError("requires the English Pokemon 151 catalogue")
    index = defaultdict(list)
    for c in catalogue["cards"]:
        m = re.fullmatch(r"0*(\d{1,3})(?:/165)?", str(c.get("collectorNumber", "")))
        if m and c.get("name") and c.get("canonicalBaseId") and c.get("language") == "en":
            index[int(m[1])].append(c)
    counts = Counter()
    observations = defaultdict(set)
    all_pages = []
    for html, captured_day in captures:
        parser = Cards()
        parser.feed(html)
        parser.close()
        ids_on_page = set()
        all_pages.append(ids_on_page)
        for row in parser.rows:
            counts["markupRows"] += 1
            ids = set(row["ids"])
            title = " ".join(row["title"])
            norm = normalize_text(title)
            money_text = " ".join(row["price"])
            money = MONEY.fullmatch(money_text)
            sold = SOLD_DATE.search(" ".join(row["caption"]))
            if len(ids) != 1 or not money or not sold:
                continue
            counts["datedAudRows"] += 1
            if OTHER.search(norm) or "best offer" in normalize_text(" ".join(row["all"])):
                continue
            try:
                sold_day = datetime.strptime(sold[1], "%d %b %Y").date()
            except ValueError:
                continue
            if not timedelta(0) <= captured_day - sold_day <= timedelta(days=90):
                continue
            numbers = {int(v) for v in COLLECTOR.findall(title)}
            finishes = {v.lower().replace("-", " ") for v in FINISH.findall(norm)}
            if len(numbers) != 1 or not (SET.search(norm) and ENGLISH.search(norm)) or len(finishes) != 1:
                continue
            num = next(iter(numbers))
            if len(index[num]) != 1:
                continue
            c = index[num][0]
            grade = next(iter(finishes))
            finish = "reverse_holo" if grade == "rh" or grade.startswith("reverse") else ("non_holo" if grade.startswith("non") else "holo")
            if not re.search(r"(?<!\w)" + re.escape(normalize_text(c["name"])) + r"(?!\w)", norm):
                continue
            item_id = next(iter(ids))
            price = float(money[1].replace(",", ""))
            if price <= 0:
                continue
            card = SetSweepCatalogueCard(c["canonicalBaseId"], c["name"], c.get("normalizedName") or c["name"],
                                         "Scarlet & Violet 151", "sv3pt5", f"{num}/165", "en", finish, "raw",
                                         c.get("rarity") or "")
            comp = SoldResultsRow(title, price, None, sold[1], False, f"https://{HOST}/itm/{item_id}", money_text, "")
            if _reject_reason(_price_key_for_card(card), _sold_comp_from_row(comp, index=0)):
                continue
            observations[item_id].add((c["canonicalBaseId"], finish, price, sold_day))
            ids_on_page.add(item_id)

    valid = {key: next(iter(v)) for key, v in observations.items() if len(v) == 1}

    def count_printings(ids):
        sales = Counter(valid[ident][:2] for ident in ids if ident in valid)
        return sum(count >= 2 for count in sales.values())

    return {
        "mode": "OFFLINE_NO_WRITES",
        "pages": len(all_pages),
        "rows": dict(counts),
        "uniqueStrictSaleIds": len(valid),
        "conflictingListingIds": len(observations) - len(valid),
        "qualifyingPrintingsAcrossPages": count_printings(valid),
        "qualifyingPrintingsPerPage": [count_printings(ids) for ids in all_pages],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalogue", required=True, type=Path)
    parser.add_argument("captures", type=Path, nargs="+")
    args = parser.parse_args()
    if len(args.captures) > 30 or len(set(args.captures)) != len(args.captures):
        parser.error("pass 1 to 30 distinct capture receipts")
    catalogue = json.loads(limited(args.catalogue).decode("utf-8-sig"))
    print(json.dumps(audit((read_capture(f) for f in args.captures), catalogue), sort_keys=True))


if __name__ == "__main__":
    main()
