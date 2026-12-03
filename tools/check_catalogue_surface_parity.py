#!/usr/bin/env python3
"""Compare a sealed website build with the Android packs the app will download.

No network, database mutations, or inferred aliases. Base card coverage and
specific physical printings are different checks. Extra app records are not
deletion candidates.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import defaultdict
from contextlib import closing
from pathlib import Path

LANGS = {"en": "en", "jp": "ja"}


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def read_json(path: Path):
    return json.loads(path.read_bytes())


def website_records(dist: Path, language: str) -> dict[str, dict]:
    directory = dist / "assets" / "catalogue" / language
    manifest = read_json(directory / "manifest.json")
    require(manifest.get("language") == language, f"unexpected website language: {language}")
    by_id: dict[str, dict] = {}
    for path in sorted((directory / "name").glob("*.json")):
        rows = read_json(path)
        require(isinstance(rows, list), f"expected website row array: {path.name}")
        for row in rows:
            require(isinstance(row, dict), "invalid website row")
            identity = row.get("id")
            require(isinstance(identity, str) and identity, f"invalid website identity: {path.name}")
            require(row.get("lang") in (None, language), f"wrong language for website ID {identity}")
            previous = by_id.setdefault(identity, row)
            require(previous == row, f"conflicting web representations: {identity}")
    require(bool(by_id), f"no website identity shards for {language}")
    require(len(by_id) == manifest.get("cardCount"), f"website manifest/card row mismatch for {language}")
    return by_id


def pack_records(path: Path, descriptor: dict, expected_lang: str) -> dict[str, set[str]]:
    require(descriptor.get("packId") == expected_lang, f"wrong pack for {expected_lang}")
    require(path.stat().st_size == descriptor.get("rawSqliteBytes"), f"{expected_lang} pack byte count mismatch")
    with path.open("rb") as handle:
        actual = hashlib.file_digest(handle, "sha256").hexdigest()
    require(actual == descriptor.get("sha256"), f"{expected_lang} pack SHA-256 mismatch")

    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        require(db.execute("PRAGMA quick_check").fetchone() == ("ok",), f"{expected_lang} pack failed quick_check")
        results = db.execute(
            "SELECT canonical_base_id, canonical_printing_id, language FROM cards"
        ).fetchall()
        require(len(results) == descriptor.get("recordCount"), f"{expected_lang} pack record count mismatch")
        require(db.execute("SELECT count(*) FROM cards_fts").fetchone()[0] == len(results),
                f"{expected_lang} pack FTS count mismatch")

    by_base: defaultdict[str, set[str]] = defaultdict(set)
    for base, printing, lang in results:
        allowed_lang = ("ja", "jp") if expected_lang == "ja" else ("en",)
        require(lang in allowed_lang, f"unexpected pack language {lang} in {expected_lang}")
        require(isinstance(base, str) and base and isinstance(printing, str) and printing,
                f"incomplete canonical identity in {expected_lang}")
        by_base[base].add(printing)
    return dict(by_base)


def parse_crosswalk(payload) -> dict[str, str]:
    require(isinstance(payload, list), "crosswalk must be an array")
    answers = {}
    targets = set()
    for row in payload:
        require(isinstance(row, dict), "invalid crosswalk entry")
        website_id, app_id, evidence = (
            row.get("websiteId"), row.get("appCanonicalBaseId"), row.get("evidence")
        )
        require(all(isinstance(x, str) and x.strip() for x in (website_id, app_id, evidence)),
                "crosswalk aliases require exact source, target and evidence")
        require(website_id != app_id and website_id not in answers and app_id not in targets,
                "crosswalk must be a one-to-one map of nonidentical IDs")
        answers[website_id] = app_id
        targets.add(app_id)
    return answers


def audit(web_by_lang: dict, app_by_lang: dict, aliases: dict, release_id: str) -> dict:
    result: dict = {"appReleaseId": release_id, "languages": {}, "websiteIdentityParity": True}
    unused = set(aliases)
    for lang in LANGS:
        web, app = web_by_lang[lang], app_by_lang[lang]
        matched_bases = set()
        missing_base, missing_print = [], []
        exact = 0
        equivalent = 0
        for web_id, row in sorted(web.items()):
            target = aliases.get(web_id, web_id)
            if web_id in aliases:
                require(web_id not in app, f"obsolete crosswalk for existing exact ID: {web_id}")
                require(target in app and target not in web,
                        f"crosswalk target absent or already represented in the {lang} pack: {target}")
                unused.remove(web_id)
            if target not in app:
                missing_base.append(web_id)
                continue
            matched_bases.add(target)
            if target == web_id:
                exact += 1
            else:
                equivalent += 1
            printing = row.get("ppid")
            if printing is not None and printing != "":
                require(isinstance(printing, str), f"invalid website printing ID: {web_id}")
                if printing not in app[target]:
                    missing_print.append({"websiteId": web_id, "physicalPrintingId": printing})
        result["languages"][lang] = {
            "websiteListings": len(web),
            "appUniqueBaseIds": len(app),
            "exactWebsiteIdMatches": exact,
            "reviewedAliasMatches": equivalent,
            "websiteArtworkPlaceholders": sum(r.get("artPlaceholder") is True for r in web.values()),
            "unmatchedWebsiteBaseIds": missing_base,
            "unmatchedWebsitePrintings": missing_print,
            "appOnlyBaseIds": sorted(set(app) - matched_bases),
        }
        if missing_base or missing_print:
            result["websiteIdentityParity"] = False
    require(not unused, "crosswalk refers to nonexistent website identities")
    return result


def selected_missing(result: dict, identities) -> list[str]:
    require(isinstance(identities, list)
            and all(isinstance(x, str) and x.strip() for x in identities),
            "release IDs must be a JSON array of exact website IDs")
    require(len(identities) > 0 and len(set(identities)) == len(identities),
            "release must specify nonempty unique website IDs")
    return sorted(set(identities) & {
        identity for lang in result["languages"].values()
        for identity in lang["unmatchedWebsiteBaseIds"]
        + [row["websiteId"] for row in lang["unmatchedWebsitePrintings"]]
    })


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("website-dist", "app-manifest", "en-pack", "ja-pack", "report"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--crosswalk", type=Path)
    parser.add_argument("--required-website-ids", type=Path,
                        help="Reject a new release when these exact website IDs are missing from the app.")
    parser.add_argument("--require-parity", action="store_true", help="Require complete audited website coverage.")
    a = parser.parse_args(argv)
    manifest = read_json(a.app_manifest)
    require(isinstance(manifest.get("catalogueReleaseId"), str) and manifest["catalogueReleaseId"],
            "missing app release identity")
    descriptors = manifest.get("packs")
    require(isinstance(descriptors, list), "invalid Android pack manifest")
    descriptor_by_id = {x["packId"]: x for x in descriptors}
    require(len(descriptor_by_id) == len(descriptors) and {"en", "ja"} <= set(descriptor_by_id),
            "missing or duplicate EN/JA descriptors")
    web = {lang: website_records(a.website_dist, lang) for lang in LANGS}
    app = {
        "en": pack_records(a.en_pack, descriptor_by_id["en"], "en"),
        "jp": pack_records(a.ja_pack, descriptor_by_id["ja"], "ja"),
    }
    aliases = parse_crosswalk(read_json(a.crosswalk)) if a.crosswalk else {}
    result = audit(web, app, aliases, manifest["catalogueReleaseId"])
    if a.required_website_ids:
        ids = read_json(a.required_website_ids)
        blocking = selected_missing(result, ids)
        require(all(x in web["en"] or x in web["jp"] for x in ids), "release ID missing from website input")
        result["missingRequiredWebsiteIds"] = blocking
    else:
        blocking = []
    require(not a.report.exists(), "report already exists; choose a new path")
    a.report.parent.mkdir(parents=True, exist_ok=True)
    with a.report.open("x", encoding="utf-8") as out:
        json.dump(result, out, ensure_ascii=False, indent=2)
        out.write("\n")
    summary = {k: {
        n: len(v) if isinstance(v, list) else v for n, v in d.items()
    } for k, d in result["languages"].items()}
    print(json.dumps({"appReleaseId": result["appReleaseId"], "languages": summary,
                      "websiteIdentityParity": result["websiteIdentityParity"],
                      "missingRequiredWebsiteIds": len(blocking)}))
    return 2 if blocking or (a.require_parity and not result["websiteIdentityParity"]) else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, KeyError, TypeError, OSError, sqlite3.Error) as exc:
        print(f"Parity inputs failed validation: {exc}", file=sys.stderr)
        sys.exit(1)
