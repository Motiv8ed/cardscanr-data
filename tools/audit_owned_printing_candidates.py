"""Read-only exact-ID owned-card candidate audit. No mutations.
Input is an array of distinct ownership tuples, output aggregate counts only.
A base candidate is not a verified printing or a price-ready identity.
"""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import re
import sqlite3

def txt(v):
    return v.strip() if isinstance(v,str) else ""

def lang(v):
    t=txt(v).lower()
    return {"jp":"ja","jpn":"ja","english":"en","japanese":"ja"}.get(t,t)

def num(v):
    return "/".join(re.sub(r"^0+(?=\d)","",p.upper()) for p in re.sub(r"\s+","",txt(v)).split("/"))

def resolved(v):
    return txt(v).lower() not in {"","raw","unknown","unreviewed","unspecified","none","n/a","-"}

def index_cards(rows):
    index=defaultdict(list)
    for r in rows:
        ids={txt(r["canonical_base_id"])}
        providers=json.loads(r["provider_ids_json"] or "{}")
        if isinstance(providers,dict):
            ids.update(txt(v) for v in providers.values() if isinstance(v,str))
        for i in ids-{""}:
            index[i].append(r)
    return index

def classify(o,index):
    candidates=index.get(txt(o.get("card_id")),[])
    if not candidates:
        return "no_exact_id_candidate"
    if not all(resolved(o.get(k)) for k in ("set_id","language","collector_number")):
        return "owned_set_language_number_missing"
    candidates=[r for r in candidates if txt(r["set_id"])==txt(o["set_id"]) and lang(r["language"])==lang(o["language"])]
    if not candidates:
        return "set_or_language_conflict"
    wanted=num(o["collector_number"])
    candidates=[r for r in candidates if num(r["collector_number"])==wanted or ("/" not in wanted and wanted==num(r["collector_number"]).split("/")[0])]
    if not candidates:
        return "collector_number_conflict"
    if len(candidates)!=1:
        return "ambiguous_exact_id"
    r=candidates[0]
    if not resolved(o.get("variant")) or not resolved(o.get("condition")):
        return "base_candidate_variant_or_condition_unresolved"
    if not resolved(r["physical_printing_id"]):
        return "base_candidate_catalogue_printing_missing"
    if not resolved(o.get("physical_printing_id")):
        return "base_candidate_owned_printing_missing"
    if txt(o["physical_printing_id"])!=txt(r["physical_printing_id"]):
        return "physical_printing_conflict"
    return "same_printing_id_candidate_needs_variant_authority"

def sha(path):
    h=hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda:f.read(1024*1024),b""):
            h.update(b)
    return h.hexdigest()

def self_test():
    r={"canonical_base_id":"canonical","provider_ids_json":'{"provider":"legacy"}',"set_id":"s1","language":"jp","collector_number":"004/102","physical_printing_id":"p1"}
    o={"card_id":"legacy","set_id":"s1","language":"ja","collector_number":"4","variant":"holo","condition":"near_mint","physical_printing_id":"p1"}
    good="same_printing_id_candidate_needs_variant_authority"
    cases=[
        (o,[r],good),
        ({**o,"card_id":"canonical"},[r],good),
        ({**o,"card_id":"other"},[r],"no_exact_id_candidate"),
        ({**o,"set_id":"s2"},[r],"set_or_language_conflict"),
        ({**o,"language":"en"},[r],"set_or_language_conflict"),
        ({**o,"collector_number":"4/165"},[r],"collector_number_conflict"),
        ({**o,"collector_number":"004/102"},[r],good),
        (o,[r,{**r,"canonical_base_id":"other"}],"ambiguous_exact_id"),
        ({**o,"variant":"raw"},[r],"base_candidate_variant_or_condition_unresolved"),
        ({**o,"condition":"unknown"},[r],"base_candidate_variant_or_condition_unresolved"),
        ({**o,"physical_printing_id":None},[r],"base_candidate_owned_printing_missing"),
        (o,[{**r,"physical_printing_id":None}],"base_candidate_catalogue_printing_missing"),
        ({**o,"physical_printing_id":"wrong"},[r],"physical_printing_conflict"),
        ({**o,"language":None},[r],"owned_set_language_number_missing")]
    for i,(owned,rows,expected) in enumerate(cases):
        assert classify(owned,index_cards(rows))==expected,i
    return len(cases)

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--self-test",action="store_true")
    p.add_argument("--db",type=Path)
    p.add_argument("--owned-json",type=Path)
    p.add_argument("--expected-sha256")
    p.add_argument("--diagnostic-unsealed",action="store_true")
    a=p.parse_args()
    if a.self_test:
        print("PASS_COUNT="+str(self_test()))
        return
    if not a.db or not a.owned_json or not a.expected_sha256 or not re.fullmatch(r"[0-9a-fA-F]{64}",a.expected_sha256):
        p.error("database, ownership input and independent SHA256 required")
    path=a.db.resolve()
    before=sha(path)
    matched=before==a.expected_sha256.lower()
    if not matched and not a.diagnostic_unsealed:
        raise SystemExit("catalogue hash mismatch: refused")
    wal=Path(str(path)+"-wal")
    if wal.exists() and wal.stat().st_size:
        raise SystemExit("catalogue has active WAL: refused")
    items=json.loads(a.owned_json.read_text(encoding="utf-8-sig"))
    if not isinstance(items,list) or any(not isinstance(i,dict) for i in items):
        raise SystemExit("invalid ownership input")
    c=sqlite3.connect(path.as_uri()+"?mode=ro&immutable=1",uri=True)
    c.row_factory=sqlite3.Row
    try:
        rows=c.execute("select canonical_base_id,provider_ids_json,set_id,language,collector_number,physical_printing_id from cards").fetchall()
        index=index_cards(rows)
        result=dict(sorted(Counter(classify(o,index) for o in items).items()))
    finally:
        c.close()
    if sha(path)!=before or (wal.exists() and wal.stat().st_size):
        raise SystemExit("catalogue changed during audit: discarded")
    print(json.dumps({"manifest_hash_matches":matched,"catalogue_sha256":before,"catalogue_rows":len(rows),"owned_tuples":len(items),"candidate_counts":result,"authoritative_price_ready":0},sort_keys=True))

if __name__=="__main__":
    main()
