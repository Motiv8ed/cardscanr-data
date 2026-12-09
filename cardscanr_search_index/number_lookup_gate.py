"""Indexed collector lookup and structural/performance release audit."""
from __future__ import annotations
import sqlite3
import statistics
import time
from .normalization import normalize_collector_number

INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS idx_cards_number_all ON cards(normalized_collector_number)",
    "CREATE INDEX IF NOT EXISTS idx_cards_number_language ON cards(normalized_collector_number,language)",
    "CREATE INDEX IF NOT EXISTS idx_cards_number_set ON cards(set_id,normalized_collector_number)",
)

def install_number_indexes(db: sqlite3.Connection) -> None:
    for sql in INDEX_SQL:
        db.execute(sql)

def normalize_stored_numbers(db: sqlite3.Connection) -> int:
    """Repair derived search keys only; preserve every ID and printed number."""
    rows=db.execute("SELECT canonical_base_id,normalized_collector_number FROM cards").fetchall()
    changes=[(normalize_collector_number(n),cid) for cid,n in rows if n!=normalize_collector_number(n)]
    db.executemany("UPDATE cards SET normalized_collector_number=? WHERE canonical_base_id=?",changes)
    return len(changes)

def number_query(number: str, *, language: str | None=None, set_id: str | None=None, limit: int=50):
    """Exact normalized full number, no denominator-stripping or name guesses."""
    number=normalize_collector_number(number)
    if not number or not any(c.isdigit() for c in number):
        raise ValueError("collector_number_required")
    if not 1 <= limit <= 200:
        raise ValueError("invalid_limit")
    clauses=["normalized_collector_number=?"]
    args=[number]
    if language:
        clauses.append("language=?");args.append(language)
    if set_id:
        clauses.append("set_id=?");args.append(set_id)
    return "SELECT canonical_base_id,language,set_id FROM cards WHERE "+" AND ".join(clauses)+" LIMIT ?",tuple(args+[limit])

def audit_pack(db: sqlite3.Connection, *, sample_limit: int=50, p95_budget_ms: float=200.0) -> dict:
    """Read-only audit. Timings are DB-only, not network or UI latency."""
    count=db.execute("SELECT count(*) FROM cards").fetchone()[0]
    missing=db.execute("""SELECT count(*) FROM cards WHERE coalesce(trim(canonical_base_id),'')=''
        OR coalesce(trim(language),'')='' OR coalesce(trim(set_id),'')=''
        OR coalesce(trim(normalized_collector_number),'')=''""").fetchone()[0]
    duplicate=count-db.execute("SELECT count(DISTINCT canonical_base_id) FROM cards").fetchone()[0]
    orphan=db.execute("SELECT count(*) FROM cards c WHERE NOT EXISTS (SELECT 1 FROM sets s WHERE s.set_id=c.set_id AND s.language=c.language)").fetchone()[0]
    samples=db.execute("""SELECT language,set_id,normalized_collector_number FROM cards
        WHERE normalized_collector_number GLOB '*[0-9]*' ORDER BY canonical_base_id LIMIT ?""",(sample_limit,)).fetchall()
    checks={}
    for mode in ("all_languages","language","set_number"):
        timings=[];unindexed=0;empty=0
        for lang,sid,n in samples:
            kw={} if mode=="all_languages" else {"language":lang} if mode=="language" else {"language":lang,"set_id":sid}
            q,args=number_query(n,**kw)
            plan=" ".join(str(x[3]) for x in db.execute("EXPLAIN QUERY PLAN "+q,args))
            if "SEARCH" not in plan or "normalized_collector_number=?" not in plan:unindexed+=1
            t=time.perf_counter();rows=db.execute(q,args).fetchall();timings.append((time.perf_counter()-t)*1000)
            if not rows:empty+=1
        times=sorted(timings)
        checks[mode]={"queries":len(times),"unindexed_queries":unindexed,"empty_hits":empty,
            "median_ms":round(statistics.median(times),3) if times else None,
            "p95_ms":round(times[max(0,(95*len(times)+99)//100-1)],3) if times else None}
    failures=[]
    for key,value in (("missing_identity",missing),("duplicate_ids",duplicate),("orphan_set_references",orphan)):
        if value:failures.append(key)
    if count and not samples:failures.append("no_numeric_samples")
    for mode,c in checks.items():
        if c["unindexed_queries"] or c["empty_hits"] or (c["p95_ms"] is not None and c["p95_ms"]>p95_budget_ms):failures.append(mode)
    return {"cards":count,"missing_identity":missing,"duplicate_ids":duplicate,"orphan_set_references":orphan,
        "search":checks,"failures":failures,"pass":not failures,"coverage_verified":False}
