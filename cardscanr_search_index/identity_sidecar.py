"""Private identity-index pilot. Read-only source, explicit provenance, no ID rewrite."""
from __future__ import annotations

import argparse
import collections
from contextlib import closing
import hashlib
import json
import re
import sqlite3
import statistics
import time
import unicodedata
from pathlib import Path

NUMBER = re.compile(r"([A-Z]{0,8})([0-9]{1,9})(?:\s*/\s*([0-9]{1,9}))?")

def lang(value):
    value = str(value or "").strip().lower()
    return {"jp": "ja", "jap": "ja", "eng": "en"}.get(value, value)

def number(value):
    text = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
    m = NUMBER.fullmatch(text)
    if not m or (m[3] is not None and int(m[3]) == 0):
        return None
    return m[1] + str(int(m[2])), int(m[3]) if m[3] else None

def registry_map(document):
    out = collections.defaultdict(list)
    for row in document["sets"]:
        if row.get("setId") and row.get("language"):
            out[(lang(row["language"]), row["setId"])].append(row)
    return out

def resolve(row, registry):
    language = lang(row.get("language"))
    set_id = row.get("set_id") or ""
    identity = registry.get((language, set_id), [])
    flags = []
    observed = [number(row.get(k)) for k in ("printed_collector_number", "collector_number", "local_number") if row.get(k)]
    valid = [v for v in observed if v is not None]
    locals_ = {v[0] for v in valid}
    local = next(iter(locals_)) if len(locals_) == 1 and len(valid) == len(observed) else None
    if local is None:
        flags.append("unresolved_local_number")
    totals = {v[1] for v in valid if v[1] is not None}
    # Source set_total is metadata, not independently verified printed evidence.
    declared = {t for t in (row.get("set_total"),) if isinstance(t, int) and t > 0}
    registered = {t for item in identity for t in item.get("printedTotals", []) if isinstance(t,int) and t > 0}
    total = None
    provenance = "unknown"
    if len(totals) == 1 and (not registered or totals <= registered) and (not declared or totals == declared):
        total = next(iter(totals))
        provenance = "source_full_number"
    elif not totals and len(registered) == 1 and (not declared or declared == registered):
        total = next(iter(registered))
        provenance = "registry_single_total"
    elif totals or declared or registered:
        flags.append("unresolved_or_conflicting_total")
    else:
        flags.append("missing_total")
    codes = {str(item["printedCode"]).upper() for item in identity if item.get("printedCode")}
    code = next(iter(codes)) if len(codes) == 1 else None
    if code is None:
        flags.append("unverified_printed_code")
    native = row.get("native_card_name") or row.get("localized_name") or ""
    if language == "ja" and not re.search(r"[\u3040-\u30ff\u3400-\u9fff]", native):
        flags.append("unverified_japanese_name")
    if not native:
        flags.append("missing_name")
    if local is None:
        total = None
        provenance = "unknown"
    return (row["canonical_base_id"], language, set_id, local, total, provenance,
            code, str(row.get("set_code") or ""), native, json.dumps(flags))

SCHEMA = """
CREATE TABLE identity(
 row_key INTEGER PRIMARY KEY, canonical_base_id TEXT NOT NULL, language TEXT NOT NULL,
 set_id TEXT NOT NULL, local_number TEXT, printed_total INTEGER, total_provenance TEXT NOT NULL,
 printed_code TEXT, source_set_code TEXT NOT NULL, native_name TEXT NOT NULL, flags_json TEXT NOT NULL
);
CREATE INDEX identity_local ON identity(language,local_number);
CREATE INDEX identity_number ON identity(language,local_number,printed_total);
CREATE INDEX identity_set ON identity(language,set_id,local_number,printed_total);
CREATE INDEX identity_code ON identity(language,printed_code,local_number,printed_total);
CREATE INDEX identity_base ON identity(canonical_base_id);
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

def sha256(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1024*1024), b""):
            h.update(block)
    return h.hexdigest()

def compile_index(source: Path, registry_file: Path, output: Path):
    if output.exists() or output.resolve() == source.resolve():
        raise ValueError("Output must be a new private file")
    registry = registry_map(json.loads(registry_file.read_text(encoding="utf-8-sig")))
    if Path(str(source)+"-wal").exists() and Path(str(source)+"-wal").stat().st_size > 0:
        raise ValueError("Use a checkpointed immutable source snapshot")
    before = sha256(source)
    registry_sha = sha256(registry_file)
    output.parent.mkdir(parents=True, exist_ok=True)
    temp = output.with_suffix(output.suffix + ".part")
    if temp.exists():
        raise ValueError("Existing partial output")
    stats = collections.Counter()
    try:
        with closing(sqlite3.connect(source.resolve().as_uri()+"?mode=ro", uri=True)) as src, closing(sqlite3.connect(temp)) as dst:
            src.row_factory = sqlite3.Row
            src.execute("BEGIN")
            dst.executescript(SCHEMA)
            for row in src.execute("SELECT * FROM cards"):
                result = resolve(dict(row),registry)
                dst.execute("INSERT INTO identity(canonical_base_id,language,set_id,local_number,printed_total,total_provenance,printed_code,source_set_code,native_name,flags_json) VALUES(?,?,?,?,?,?,?,?,?,?)",result)
                stats["source_rows"] += 1
                stats["normalized_local"] += result[3] is not None
                stats["evidenced_total"] += result[4] is not None
                stats["registry_printed_code"] += result[6] is not None
                stats.update(json.loads(result[-1]))
            dst.executemany("INSERT INTO meta VALUES(?,?)", [("schema","identity-pilot-1"),("source_sha256",before),("registry_sha256",registry_sha)])
            dst.commit()
            report = audit(dst)
            if dst.execute("PRAGMA quick_check").fetchone()[0] != "ok":
                raise ValueError("Invalid generated database")
        if sha256(source) != before or sha256(registry_file) != registry_sha:
            raise ValueError("Source changed during compilation")
        if report["indexed_rows"] != stats["source_rows"] or report["retrieval_failures"]:
            raise ValueError("Retrieval parity failed")
        temp.replace(output)
        return {**stats, **report, "source_sha256":before,"registry_sha256":registry_sha}
    finally:
        if temp.exists():
            temp.unlink()

def audit(db):
    rows = db.execute("SELECT row_key,language,set_id,local_number,printed_total FROM identity").fetchall()
    failures = 0
    checked = 0
    times = []
    for key,language,set_id,local,total in rows:
        if local is None:
            continue
        start=time.perf_counter_ns()
        matches = db.execute("SELECT row_key FROM identity WHERE language=? AND local_number=? AND printed_total IS ?",(language,local,total)).fetchall()
        times.append((time.perf_counter_ns()-start)/1e6)
        exact = db.execute("SELECT row_key FROM identity WHERE language=? AND set_id=? AND local_number=? AND printed_total IS ?",(language,set_id,local,total)).fetchall()
        checked += 1
        if (key,) not in matches or (key,) not in exact:
            failures += 1
    times.sort()
    return {"indexed_rows":len(rows),"retrieval_checked":checked,"retrieval_failures":failures,
            "unsearchable_local":len(rows)-checked,"query_p50_ms":round(statistics.median(times),4) if times else None,
            "query_p95_ms":round(times[int((len(times)-1)*.95)],4) if times else None,
            "ambiguous_set_number_groups":db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM identity WHERE local_number IS NOT NULL GROUP BY language,set_id,local_number,printed_total HAVING COUNT(DISTINCT canonical_base_id)>1)").fetchone()[0]}

def main():
    p=argparse.ArgumentParser()
    p.add_argument("source",type=Path)
    p.add_argument("registry",type=Path)
    p.add_argument("output",type=Path)
    a=p.parse_args()
    print(json.dumps(compile_index(a.source,a.registry,a.output),indent=2))
if __name__ == "__main__":
    main()
