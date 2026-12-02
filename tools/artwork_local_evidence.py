"""Import verified local master evidence without altering catalogue or assets."""
import argparse
import hashlib
import json
import re
from pathlib import Path
from tools.artwork_job_ledger import ArtworkLedger

def ingest(ledger, card, sidecar):
    meta = json.loads(sidecar.read_text(encoding="utf-8"))
    identity = card["canonicalBaseId"]
    if not identity or meta.get("canonicalBaseId") != identity:
        raise ValueError("identity_mismatch")
    for key, expected in (("language", card["masterLang"]), ("setId", card["setId"]),
                          ("collectorNumber", card["collectorNumber"])):
        if not expected or str(meta.get(key, "")) != str(expected):
            raise ValueError("identity_mismatch:" + key)
    if meta.get("provenanceConfidence") != "CONFIRMED" or not all(
        meta.get(k) for k in ("sourceProvider", "originalSourceUrl", "matchBasis", "rightsBasis")):
        raise ValueError("missing_provenance")
    revision = meta.get("sha256", "")
    display = sidecar.parent / "display.webp"
    if not re.fullmatch(r"[0-9a-f]{64}", revision) or not display.is_file():
        raise ValueError("missing_asset")
    data = display.read_bytes()
    if data[:4] != b"RIFF" or data[8:12] != b"WEBP" or hashlib.sha256(data).hexdigest() != revision:
        raise ValueError("asset_integrity")
    source = json.dumps({k: meta[k] for k in ("sourceProvider", "originalSourceUrl",
                         "matchBasis", "rightsBasis")}, sort_keys=True)
    ledger.record(identity, revision, "verified", source)
    ledger.record(identity, revision, "downloaded", "sha256:" + revision)
    return identity

def run(master, ledger_path, cards, limit):
    from collections import Counter
    counts = Counter(c["canonicalBaseId"] for c in cards)
    index = {c["canonicalBaseId"]: c for c in cards if counts[c["canonicalBaseId"]] == 1}
    ledger = ArtworkLedger(ledger_path)
    result = {"examined": 0, "verified_local": 0, "rejected": 0, "unmatched": 0,
              "hosted_verified": 0, "render_verified": 0, "reasons": {}}
    for sidecar in master.rglob("asset.json"):
        if result["examined"] >= limit:
            break
        result["examined"] += 1
        try:
            cid = json.loads(sidecar.read_text(encoding="utf-8")).get("canonicalBaseId")
            if cid not in index:
                result["unmatched"] += 1
                continue
            ingest(ledger, index[cid], sidecar)
            result["verified_local"] += 1
        except (ValueError, OSError, KeyError, TypeError) as exc:
            result["rejected"] += 1
            reason = str(exc) if isinstance(exc, ValueError) and not isinstance(exc, json.JSONDecodeError) else type(exc).__name__
            result["reasons"][reason] = result["reasons"].get(reason, 0) + 1
    return result

def main():
    from tools.verify_en_jp_image_independence_closeout import iter_catalogue_cards
    p = argparse.ArgumentParser()
    p.add_argument("--master", required=True, type=Path)
    p.add_argument("--ledger", required=True, type=Path)
    p.add_argument("--limit", default=100, type=int)
    a = p.parse_args()
    if not a.master.is_dir() or not 1 <= a.limit <= 500:
        p.error("existing master directory and limit 1-500 required")
    result = run(a.master, a.ledger, iter_catalogue_cards(), a.limit)
    print(json.dumps(result, indent=2))
    return 0 if result["verified_local"] else 2

if __name__ == "__main__":
    raise SystemExit(main())
