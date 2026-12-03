#!/usr/bin/env python3
"""Build local EN/JA app packs and website shards from one verified SQLite source.

This is deliberately a local paired build, not a publisher. It never changes
either live surface. Run it on the governed catalogue input, not a copy of a
consumer's partial download, for a whole-catalogue candidate.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from tools.check_catalogue_surface_parity import audit, pack_records, require, website_records

WEB_LANG = {"en": "en", "ja": "jp", "jp": "jp"}

WEB_SCHEMA = """
CREATE TABLE cards(
  canonical_base_id TEXT PRIMARY KEY, language TEXT NOT NULL,
  set_id TEXT NOT NULL, collector_number TEXT NOT NULL,
  local_number TEXT, set_total INTEGER,
  canonical_english_name TEXT, localized_name TEXT, set_name TEXT NOT NULL,
  rarity TEXT, thumbnail_url TEXT, large_image_url TEXT, physical_printing_id TEXT
);
CREATE TABLE sets(set_id TEXT NOT NULL, language TEXT NOT NULL,
                  printed_total INTEGER, PRIMARY KEY(set_id, language));
"""


def sha(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def issued(value) -> str:
    return str(value or "").strip()


def write_web_adapter(source: Path, destination: Path) -> dict:
    require(not destination.exists(), "web adapter destination already exists")
    with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as db:
        db.row_factory = sqlite3.Row
        require(db.execute("PRAGMA quick_check").fetchone()[0] == "ok", "canonical input does not pass quick_check")
        rows = [dict(r) for r in db.execute(
            "SELECT * FROM cards WHERE language IN ('en','ja','jp') ORDER BY canonical_base_id"
        )]
        set_rows = [dict(r) for r in db.execute(
            "SELECT * FROM sets WHERE language IN ('en','ja','jp')"
        )]
    seen = set()
    counts = {"en": 0, "jp": 0}
    output = []
    for r in rows:
        base, printing = issued(r["canonical_base_id"]), issued(r["canonical_printing_id"])
        lang = WEB_LANG[r["language"]]
        require(r["language"] != "jp", "canonical app source must use ja for Japanese rows")
        require(base and printing and base not in seen,
                "nonunique canonical base on website: separate alternate-printing model required")
        seen.add(base)
        set_id = issued(r["set_id"])
        number = issued(r.get("printed_collector_number")) or issued(r.get("collector_number"))
        native = issued(r.get("native_card_name")) or issued(r.get("localized_name"))
        english = issued(r.get("english_card_name")) or issued(r.get("canonical_english_name"))
        set_name = (issued(r.get("native_set_name")) if lang == "jp" else issued(r.get("english_set_name"))) or issued(r.get("set_name"))
        require(set_id and number and set_name and (native if lang == "jp" else english or native),
                f"missing printed identity: {base}")
        require(lang != "jp" or native != english or issued(r.get("native_name_status")) == "official",
                f"Japanese name needs native or official evidence: {base}")
        counts[lang] += 1
        output.append((
            base, lang, set_id, number, number.split("/")[0], r.get("set_total"),
            english or native, native or english, set_name, r.get("rarity"),
            r.get("image_thumbnail_url") or r.get("thumbnail_url"),
            r.get("image_display_url") or r.get("large_image_url"),
            printing if printing != base else None,
        ))
    require(all(counts.values()), "paired build needs both English and Japanese records")

    totals = {}
    for s in set_rows:
        key = (issued(s["set_id"]), WEB_LANG[s["language"]])
        total = s.get("printed_total")
        if key in totals:
            require(totals[key] == total, f"conflicting printed set total: {key}")
        totals[key] = total
    with closing(sqlite3.connect(destination)) as dst, dst:
        dst.executescript(WEB_SCHEMA)
        dst.executemany("INSERT INTO cards VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)", output)
        dst.executemany("INSERT INTO sets VALUES(?,?,?)", [(k[0], k[1], n) for k, n in sorted(totals.items())])
    return counts


def run(args) -> dict:
    from cardscanr_search_index.catalogue_packs import build_all_packs

    require(args.website_builder.name == "build_catalogue_shards.py"
            and args.website_builder.is_file(), "use the checked-out CardScanR website shard builder")
    require(not args.output.exists(), "output must be a new local directory")
    require(sha(args.source_db) == args.source_sha, "canonical input SHA-256 mismatch")
    args.output.mkdir(parents=True)
    source = args.source_db.resolve()
    web_input = args.output / "website-input.sqlite"
    projected = write_web_adapter(source, web_input)
    website = args.output / "website"
    subprocess.run([
        sys.executable, "-B", str(args.website_builder.resolve()), "--db", str(web_input),
        "--out", str(website / "assets" / "catalogue"), "--languages", "en,jp",
    ], check=True)
    packs = args.output / "packs"
    manifest = build_all_packs(
        source_db=source, output_dir=packs, languages=["en", "ja"],
        catalogue_release_id=args.release_id, include_sealed=True,
    )
    require(manifest.get("classification") == "PASS", "app pack builder rejected the candidate")
    require(sha(source) == args.source_sha, "canonical input changed during build")
    p = {x["packId"]: x for x in manifest["packs"]}
    app = {lang: pack_records(Path(p[pack]["sqlitePath"]), p[pack], pack)
           for lang, pack in (("en", "en"), ("jp", "ja"))}
    web = {lang: website_records(website, lang) for lang in ("en", "jp")}
    result = audit(web, app, {}, args.release_id)
    require(result["websiteIdentityParity"]
            and not any(v["appOnlyBaseIds"] for v in result["languages"].values()),
            "paired outputs disagree in card or printing identities")
    require(all(len(web[k]) == projected[k] for k in web), "one surface lost canonical release rows")
    missing_live = {}
    if args.existing_website:
        for lang in ("en", "jp"):
            live_ids = set(website_records(args.existing_website, lang))
            missing_live[lang] = len(live_ids - set(web[lang]))
        require(not any(missing_live.values()), f"candidate would omit existing website listings: {missing_live}")
    missing_app = {}
    prior_app = (args.existing_app_manifest, args.existing_en_pack, args.existing_ja_pack)
    if any(prior_app):
        require(all(prior_app), "specified app floor needs manifest plus both exact pack files")
        prior = json.loads(args.existing_app_manifest.read_bytes())
        prior_desc = {x["packId"]: x for x in prior["packs"]}
        for lang, pack, path in (("en", "en", args.existing_en_pack), ("jp", "ja", args.existing_ja_pack)):
            old_ids = pack_records(path, prior_desc[pack], pack)
            missing_app[lang] = sum(
                not printings <= app[lang].get(base, set())
                for base, printings in old_ids.items()
            )
        require(not any(missing_app.values()), f"candidate would omit existing app identities: {missing_app}")
    receipt = {"classification": "PAIRED_PREVIEW_ONLY", "canonicalSourceSha256": args.source_sha,
               "releaseId": args.release_id, "counts": projected,
               "websiteBuilderSha256": sha(args.website_builder),
               "appPackSha256": {k: p[k]["sha256"] for k in ("en", "ja")},
               "websiteIdentityParity": True, "existingWebsiteOmissions": missing_live,
               "existingAppOmissions": missing_app}
    (args.output / "paired-catalogue-receipt.json").write_text(
        json.dumps(receipt, indent=2) + "\n", encoding="utf-8",
    )
    return receipt


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    for option in ("source-db", "website-builder", "output"):
        p.add_argument("--" + option, type=Path, required=True)
    p.add_argument("--source-sha", required=True)
    p.add_argument("--release-id", required=True)
    p.add_argument("--existing-website", type=Path,
                   help="Reject candidates that would lose an existing sealed website ID.")
    p.add_argument("--existing-app-manifest", type=Path)
    p.add_argument("--existing-en-pack", type=Path)
    p.add_argument("--existing-ja-pack", type=Path)
    args = p.parse_args(argv)
    try:
        print(json.dumps(run(args)))
        return 0
    except (ValueError, KeyError, OSError, subprocess.CalledProcessError, sqlite3.Error) as exc:
        print(f"Paired catalogue build held: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
