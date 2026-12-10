#!/usr/bin/env python3
"""Build a private additive canonical registry candidate, never publish."""
from __future__ import annotations
import argparse
import collections
import json
import shutil
import sqlite3
import sys
import tempfile
import unicodedata
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.stage_verified_expansion import validate_bundle, readonly, require, write_json, digest
from cardscanr_search_index.catalogue_reader import iter_catalogue_cards

def norm(s):
    return "".join(c for c in unicodedata.normalize("NFKC", s).casefold() if c.isalnum())

def stage_registry(source, bundle, live_search, output):
    source, bundle, live_search, output = (Path(x).resolve() for x in (source, bundle, live_search, output))
    require(not output.exists() and output.parent.is_dir(), "Output exists or parent missing")
    require(not output.is_relative_to(source) and not output.is_relative_to(bundle),
            "Output must be separate from input")
    with closing(readonly(bundle / "vault-delta-private.sqlite")) as delta:
        entries, cards, sets, links = validate_bundle(bundle, delta)
    original = {r.canonical_base_id: r for r in iter_catalogue_cards(source)}
    require(bool(original), "Empty canonical baseline")
    with closing(readonly(live_search)) as live:
        live_ids = dict(live.execute("select canonical_base_id,language from cards"))
    expected = {e["canonicalBaseId"] for e in entries}
    require(not expected.intersection(original) and not expected.intersection(live_ids),
            "Existing new-card identity; manual reconciliation needed")
    with tempfile.TemporaryDirectory(prefix=".registry-stage-", dir=output.parent) as temp:
        staged = Path(temp) / "candidate"
        staged.mkdir()
        cat = staged / "public" / "v1" / "catalog" / "pokemon"
        for lang in ("en", "jp"):
            src = source / "catalog" / "pokemon" / lang
            shutil.copytree(src, cat / lang)
        groups = collections.defaultdict(list)
        for e in entries:
            groups[e["language"], e["setId"]].append(e)
        for s in sets:
            lang = "jp" if s["language"] == "ja" else s["language"]
            sid = s["set_id"]
            scope = groups[lang, sid]
            path = cat / lang / "sets.json"
            registry = json.loads(path.read_text(encoding="utf-8"))
            set_meta = json.loads(s["source_metadata_json"])
            set_name = s["native_set_name"]
            require(not any(norm(str(x.get("id",""))) == norm(sid) or
                            norm(str(x.get("name",""))) == norm(set_name)
                            for x in registry["sets"]), "Existing registry set/alias")
            new_file = cat / lang / "cards" / (sid + ".json")
            require(not new_file.exists(), "Existing unregistered set file")
            records = []
            for e in sorted(scope, key=lambda x: int(x["collectorNumber"].split("/")[0])):
                key = e["canonicalBaseId"]
                card = cards[key]
                parts = key.split("|")
                evidence = json.loads(card["source_metadata_json"])
                # Candidate metadata only. No mirror permission or public artwork URLs.
                require(bool(card["english_card_name"]) and bool(card["native_card_name"]),
                        "Missing name")
                records.append({
                    "canonicalBaseId": key, "game": "pokemon", "language": lang,
                    "setId": sid, "setName": set_name, "collectorNumber": parts[3],
                    "name": card["english_card_name"], "displayName": card["english_card_name"],
                    "originalName": card["native_card_name"], "normalizedName": parts[4],
                    "rarity": card["rarity"], "availableVariants": [],
                    "imageCached": False, "imageSmall": None, "imageLarge": None,
                    "imageUrl": None, "imageUrlSmall": None, "imageUrlLarge": None,
                    "providerIds": {}, "pricingReferences": {},
                    "authorityStatus": "ROSTER_AUTHORITY_PENDING",
                    "candidateEvidence": {
                        "provider": "scrydex", "providerCardId": e["providerCardId"],
                        "sourceNameAliases": evidence["sourceNameAliases"],
                        "imageIdentityVerified": True, "publicationRights": "unverified",
                        "printedCollectorNumber": e["collectorNumber"],
                    },
                })
            registry["sets"].append({
                "id": sid, "name": set_name, "printedTotal": set_meta["printedTotal"],
                "total": len(records), "releaseDate": s["release_date"],
                "ptcgoCode": sid, "imageCached": False, "logoUrl": None, "symbolUrl": None,
            })
            registry["setCount"] = len(registry["sets"])
            registry["cardCount"] = int(registry["cardCount"]) + len(records)
            write_json(new_file, {
                "schemaVersion": "1.0.0", "game": "pokemon", "language": lang,
                "setId": sid, "setName": set_name, "cardCount": len(records),
                "catalogueStatus": "private_authority_review_pending", "cards": records,
            })
            write_json(path, registry)
        # Standard reader must NOT expose authority-pending candidate cards.
        candidate = {r.canonical_base_id: r for r in iter_catalogue_cards(staged / "public" / "v1")}
        require(candidate == original, "Existing searchable catalogue changed")
        repo_only = set(original) - set(live_ids)
        live_only = set(live_ids) - set(original)
        report = {
            "classification": "PRIVATE_CANONICAL_REGISTRY_CANDIDATE_NOT_RELEASE_READY",
            "registeredCandidateCards": len(expected), "registeredCandidateSets": len(sets),
            "originalRepositorySearchCounts": dict(collections.Counter(r.language for r in original.values())),
            "liveSnapshotSearchCounts": dict(collections.Counter(live_ids.values())),
            "liveIdentitiesAbsentFromRepository": dict(collections.Counter(live_ids[k] for k in live_only)),
            "repositoryIdentitiesAbsentFromLiveSnapshot": dict(collections.Counter(original[k].language for k in repo_only)),
            "unchangedRepositorySearchRecords": len(original),
            "productionWrites": 0, "publicationAuthorized": False,
            "blockers": ["roster authority review", "reconcile live/repository identities",
                         "approved artwork publication and release gates"],
            "sourceManifestSha256": digest(bundle / "integration-manifest.json"),
        }
        write_json(staged / "registry-receipt.json", report)
        require(not output.exists(), "Output appeared while staging")
        staged.rename(output)
    return report

def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--bundle", required=True, type=Path)
    p.add_argument("--live-search", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    args = p.parse_args()
    print(json.dumps(stage_registry(args.source,args.bundle,args.live_search,args.output),indent=2))

if __name__ == "__main__":
    main()
