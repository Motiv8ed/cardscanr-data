"""Produce explicit base-only alias evidence from legacy index + raw provider + current roster.
No physical-printing equivalence, collection migration, or deletion is authorized.
"""
from __future__ import annotations
import argparse, hashlib, json, pathlib, re, sqlite3, unicodedata
from collections import Counter
ROOT = pathlib.Path(__file__).resolve().parents[1]
SETS = (
    ("23237", "23237", "sv3pt5", "MEW", 165, 207),
    ("me03", "24587", "me3", "ME03", 88, 124),
    ("24448", "24448", "me2", "PFL", 94, 130),
)
REFERENCES = {
    "sv3pt5": "https://www.pokemon.com/static-assets/content-assets/cms2/pdf/trading-card-game/checklist/mew_web_cardlist_en.pdf",
    "me3": "https://pktcg.app/series/perfect-order/",
    "me2": "https://pktcg.app/series/phantasmal-flames/",
}
def digest(path): return hashlib.sha256(path.read_bytes()).hexdigest()
def read(path): return json.loads(path.read_text(encoding="utf-8"))
def name_key(name, number, total):
    name = str(name or "").replace("\u2640", " F").replace("\u2642", " M")
    name = "".join(c for c in unicodedata.normalize("NFKD", name.casefold()) if not unicodedata.combining(c))
    name = name.replace("'", "").replace("’", "").replace("ʼ", "")
    name = re.sub(r"[^a-z0-9]+", " ", name).strip()
    m = re.search(r"\s+(\d+)\s+(\d+)$", name)
    if m and (int(m.group(1)), int(m.group(2))) == (number,total):
        name = name[:m.start()]
    return name
def fraction(value):
    m=re.fullmatch(r"(\d+)\s*/\s*(\d+)",str(value))
    return (int(m.group(1)),int(m.group(2))) if m else None
def main():
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--source",type=pathlib.Path,required=True)
    ap.add_argument("--out",type=pathlib.Path,required=True)
    args=ap.parse_args()
    base=args.source/"public/v1/catalog/pokemon"
    db=base/"search/catalog_search_v1.sqlite"
    cn=sqlite3.connect(db.as_uri()+"?mode=ro",uri=True);cn.row_factory=sqlite3.Row
    setrows={x["id"]:x for x in read(base/"en/sets.json")["sets"]}
    report={"schemaVersion":"verified-base-alias-v1","scope":"base_card_only","physicalPrintingEquivalence":False,"sourceIndexSha256":digest(db),"sets":[],"aliases":[],"exceptions":[]}
    for old,provider,target,code,total,count in SETS:
        ppath=args.source/"public/v1/provider-catalog/pokewallet/cards/en"/(provider+".json")
        tpath=base/"en/cards"/(target+".json")
        pdoc=read(ppath);tdoc=read(tpath);ts=setrows[target]
        assert str(pdoc["providerSetId"])==provider and pdoc["providerSetCode"]==code
        assert pdoc["cardScanRLanguage"]=="en" and ts["printedTotal"]==total and ts["total"]==count
        assert len(pdoc["cards"])==len(tdoc["cards"])==count
        legacy=cn.execute("SELECT * FROM cards WHERE language='en' AND set_id=?",(old,)).fetchall()
        assert len(legacy)==count
        raw={x["providerCardId"]:x for x in pdoc["cards"]}
        targets={}
        for card in tdoc["cards"]:
            n=int(card["collectorNumber"]);assert n not in targets;targets[n]=card
        assert set(targets)==set(range(1,count+1))
        report["sets"].append({"legacySetId":old,"providerSetId":provider,"providerSetCode":code,"canonicalSetId":target,"printedTotal":total,"rosterCount":count,"providerSha256":digest(ppath),"canonicalSha256":digest(tpath),"reference":REFERENCES[target]})
        for row in legacy:
            rid=row["canonical_base_id"]; ids=json.loads(row["provider_ids_json"]); prov=raw[ids["pokewallet"]]
            n,t=fraction(row["collector_number"]);assert t==total and fraction(prov["cardNumber"])==(n,t)
            assert prov["cardScanRLanguage"]=="en" and str(prov["providerSetId"])==provider
            dst=targets[n]
            # Explicit descriptor evidence is never collapsed into a base alias.
            reason=None
            if any(row[k] for k in ("physical_printing_id","variant_signature","printing_class","stamp_type","card_size")) or prov.get("variants") or dst.get("availableVariants") or dst.get("physicalPrintingId"):
                reason="physical_variant_evidence"
            elif re.search(r"\b(metal card|stamped|jumbo card|oversized|staff|deck exclusive)\b",str(prov["name"]),re.I) and name_key(prov["name"],n,total)!=name_key(dst["name"],n,total):
                reason="distinct_physical_product"
            elif name_key(prov["name"],n,total)!=name_key(dst["name"],n,total) or name_key(row["canonical_english_name"],n,total)!=name_key(dst["name"],n,total):
                reason="name_conflict"
            elif prov["rarity"] != row["rarity"]:
                reason="legacy_provider_rarity_drift"
            elif row["rarity"]!=dst["rarity"] and not (target=="me3" and 89<=n<=99 and row["rarity"]=="Shiny Rare" and dst["rarity"]=="Illustration Rare"):
                reason="rarity_or_finish_requires_review"
            item={"legacyBaseId":rid,"canonicalBaseId":dst["canonicalBaseId"],"language":"en","legacySetId":old,"canonicalSetId":target,"printedNumber":row["collector_number"],"canonicalNumber":dst["collectorNumber"],"providerCardId":prov["providerCardId"],"providerName":prov["name"],"canonicalName":dst["name"],"providerRarity":row["rarity"],"canonicalRarity":dst["rarity"],"physicalPrintingEquivalence":False}
            if reason:
                item["reason"]=reason;report["exceptions"].append(item)
            else:
                item["decision"]="preferred_base_record";report["aliases"].append(item)
    cn.close()
    report["aliases"].sort(key=lambda x:x["legacyBaseId"])
    report["exceptions"].sort(key=lambda x:x["legacyBaseId"])
    report["summary"]={"legacyRowsReviewed":sum(x["rosterCount"] for x in report["sets"]),"baseAliases":len(report["aliases"]),"rarityCorrections":sum(x["providerRarity"]!=x["canonicalRarity"] for x in report["aliases"]),"exceptions":dict(Counter(x["reason"] for x in report["exceptions"])),"deletedRows":0}
    args.out.parent.mkdir(parents=True,exist_ok=True)
    args.out.write_text(json.dumps(report,ensure_ascii=True,indent=2)+"\n",encoding="utf-8")
    print(json.dumps(report["summary"],indent=2))
if __name__=="__main__": main()
