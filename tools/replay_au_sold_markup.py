"""Offline replay of current AU eBay result-card markup.
No browser, navigation, network, database writes or paid-price claims.
Run python -m tools.replay_au_sold_markup --self-test or --root <capture root>.
Requires existing BeautifulSoup dependency. Only aggregate results emitted.
"""
import argparse
from collections import Counter
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
from urllib.parse import urlparse
from bs4 import BeautifulSoup

AU_HOSTS={"www.ebay.com.au","ebay.com.au"}

def text(node):
    return " ".join(node.get_text(" ",strip=True).split())

def item_id(href):
    u=urlparse(href)
    if u.scheme!="https" or u.hostname not in AU_HOSTS or u.username or u.password or u.port:
        return None
    m=re.fullmatch(r"/itm/(?:[^/]+/)?([0-9]{9,15})/?",u.path)
    return m.group(1) if m else None

def inspect_html(data):
    soup=BeautifulSoup(data,"html.parser")
    results=Counter()
    seen=set()
    for card in soup.select(".srp-results li.su-item-card"):
        results["modern_result_rows"]+=1
        ids={i for a in card.select("a[href]") if (i:=item_id(a["href"]))}
        if len(ids)!=1:
            results["missing_or_ambiguous_item_id"]+=1
            continue
        i=next(iter(ids))
        if i in seen:
            results["duplicate_item_id"]+=1
            continue
        seen.add(i)
        results["unique_direct_items"]+=1
        prices=card.select(".su-item-card__price")
        dates=[text(n) for n in card.select(".signal") if re.match(r"^Sold\s+\d",text(n),re.I)]
        conditions=[text(n).lower() for n in card.select(".su-item-card__subtitle")]
        if len(prices)!=1 or len(dates)!=1:
            results["missing_or_ambiguous_price_date"]+=1
            continue
        results["structured_price_and_sold_label"]+=1
        price=text(prices[0])
        if re.search(r"\bto\b",price,re.I):
            results["price_range_rejected"]+=1
            continue
        if re.search(r"best offer accepted",text(card),re.I):
            results["obscured_offer_rejected"]+=1
            continue
        # An explicit AUD marker is required; no market/currency guessing.
        match=re.fullmatch(r"(?:AU\s*\$|AUD\s*\$?)\s*(\d{1,3}(?:,\d{3})+|\d+)\.(\d{2})",price,re.I)
        if not match:
            results["explicit_aud_amount_missing"]+=1
            continue
        amount=Decimal(match.group(1).replace(",","")+"."+match.group(2))
        if amount<=0:
            results["nonpositive_price"]+=1
            continue
        results["explicit_aud_display_amount"]+=1
        precise=[c for c in conditions if c in {"near mint","lightly played","moderately played","heavily played","damaged"}]
        if len(precise)!=1:
            results["precise_condition_missing"]+=1
            continue
        results["display_amount_and_precise_condition"]+=1
    # No HTML search-result card establishes exact printing or actual paid price.
    results["independently_verified_paid_sales"]=0
    return results

def inspect_capture(meta_path):
    m=json.loads(meta_path.read_text(encoding="utf-8-sig"))
    if urlparse(m.get("target_url","")).hostname not in AU_HOSTS:
        return None
    if (m.get("status")!="SUCCESS" or m.get("target_match") is not True
        or m.get("authoritativeArtifact") is not True
        or m.get("sold_state",{}).get("SOLD_STATE_VERIFIED") is not True
        or m.get("sold_state",{}).get("activeListingContaminationPossible") is not False
        or not all(m.get(k) for k in ("job_id","attempt_id","price_key_id"))):
        raise ValueError("capture context not verified")
    expected=meta_path.with_name(meta_path.name.removesuffix("_meta.json")+".html")
    if Path(m["html_path"]).resolve()!=expected.resolve():
        raise ValueError("capture path mismatch")
    b=expected.read_bytes()
    if len(b)!=m["html_length_bytes"] or hashlib.sha256(b).hexdigest()!=m["html_sha256"]:
        raise ValueError("capture hash or length mismatch")
    return inspect_html(b)

def fixture(price="AU $12.00",date="Sold 12 Dec 2026",condition="Pre-owned",extra="",href="https://www.ebay.com.au/itm/100000000001"):
    return f'<li class="su-item-card"><a href="{href}">Card</a><span class="su-item-card__price">{price}</span><span class="signal">{date}</span><div class="su-item-card__subtitle">{condition}</div>{extra}</li>'

def self_test():
    def run(x):return inspect_html(('<ul class="srp-results">'+x+'</ul>').encode())
    checks=[
        (run(fixture())["structured_price_and_sold_label"],1),
        (run(fixture())["explicit_aud_display_amount"],1),
        (run(fixture())["precise_condition_missing"],1),
        (run(fixture(condition="Near Mint"))["display_amount_and_precise_condition"],1),
        (run(fixture(condition="Near Mint"))["independently_verified_paid_sales"],0),
        (run(fixture(price="AU $1.00 to AU $9.00"))["price_range_rejected"],1),
        (run(fixture(extra="Best offer accepted"))["obscured_offer_rejected"],1),
        (run(fixture(date="Active"))["missing_or_ambiguous_price_date"],1),
        (run(fixture(price="$12.00"))["explicit_aud_amount_missing"],1),
        (run(fixture(price="US $12.00"))["explicit_aud_amount_missing"],1),
        (run(fixture(href="https://www.ebay.com.au.evil.test/itm/100000000001"))["missing_or_ambiguous_item_id"],1),
        (run(fixture()+fixture())["duplicate_item_id"],1),
        (run(fixture(extra='<a href="https://www.ebay.com.au/itm/100000000002">other</a>'))["missing_or_ambiguous_item_id"],1),
        (run(fixture(extra='<span class="su-item-card__price">AU $4.00</span>'))["missing_or_ambiguous_price_date"],1),
        (run(fixture(price="AU $0.00"))["nonpositive_price"],1),
    ]
    assert all(a==b for a,b in checks),checks
    return len(checks)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--root",type=Path)
    p.add_argument("--max-captures",type=int,default=5)
    a=p.parse_args()
    if a.self_test:
        print("PASS_COUNT="+str(self_test()),flush=True)
        return
    if not a.root or not 1<=a.max_captures<=10:
        p.error("root and bounded max-captures required")
    total=Counter()
    accepted=0
    rejected=0
    dirs=sorted((x for x in a.root.iterdir() if x.is_dir()),key=lambda x:x.stat().st_mtime,reverse=True)[:30]
    for d in dirs:
        candidates=sorted(d.rglob("*_meta.json"),key=lambda x:x.stat().st_mtime,reverse=True)[:1]
        for meta in candidates:
            try:
                counts=inspect_capture(meta)
            except (ValueError,KeyError,OSError,TypeError,InvalidOperation):
                rejected+=1
                continue
            if counts is None:
                continue
            accepted+=1
            total.update(counts)
            if accepted>=a.max_captures:
                break
        if accepted>=a.max_captures:
            break
    print(json.dumps({"captures_replayed":accepted,"captures_rejected":rejected,"counts":dict(total)},sort_keys=True),flush=True)

if __name__=="__main__":
    main()
