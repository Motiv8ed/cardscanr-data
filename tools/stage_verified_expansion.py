#!/usr/bin/env python3
"""Stage verified NEW numbered expansions; never modify the live Vault or publish."""
from __future__ import annotations

import argparse
from contextlib import closing
import hashlib
import json
import re
import shutil
import sqlite3
import tempfile
from pathlib import Path

TABLES = ("sets", "cards", "image_sources")
LANGUAGE = {"en": "en", "jp": "ja"}
SAFE_SET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}")
HEX = re.compile(r"[a-f0-9]{64}")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
                    encoding="utf-8")


def readonly(path):
    require(path.is_file(), f"Missing database: {path}")
    conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def contained(root, path):
    root, path = root.resolve(), path.resolve()
    require(path.is_relative_to(root), "Asset path escaped private input root")
    require(path.is_file(), f"Missing asset: {path}")
    return path


def check_file(path, expected):
    require(isinstance(expected, str) and HEX.fullmatch(expected), "Invalid SHA256")
    require(digest(path) == expected, f"Asset SHA256 mismatch: {path.name}")


def validate_bundle(bundle, delta):
    manifest = read_json(bundle / "integration-manifest.json")
    require(manifest["summary"]["productionWrites"] == 0, "Not a private candidate")
    entries = manifest["cards"]
    require(0 < len(entries) <= 10000, "Invalid batch size")
    cards = {r["canonical_printing_id"]: dict(r) for r in delta.execute("SELECT * FROM cards")}
    sets = [dict(r) for r in delta.execute("SELECT * FROM sets")]
    links = [dict(r) for r in delta.execute("SELECT * FROM image_sources")]
    require(len(cards) == len(entries) == len(links), "Card/link count mismatch")
    require(delta.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "Invalid delta")
    require(not delta.execute("PRAGMA foreign_key_check").fetchall(), "Orphaned image")
    link_by_id = {r["canonical_printing_id"]: r for r in links}
    require(set(link_by_id) == set(cards), "Multiple or missing links per card")
    seen, hashes, scopes = set(), set(), {}
    for e in entries:
        key = e["canonicalBaseId"]
        require(key not in seen and key in cards, "Duplicate or missing canonical ID")
        seen.add(key)
        card, link = cards[key], link_by_id[key]
        lang, sid = e["language"], e["setId"]
        require(lang in LANGUAGE and SAFE_SET.fullmatch(sid), "Invalid set scope")
        require(card["language"] == LANGUAGE[lang] == e["vaultLanguage"], "Language mismatch")
        require(card["set_id"] == sid and card["canonical_base_id"] == key
                and e["canonicalPrintingIdCandidate"] == key, "Canonical identity mismatch")
        parts = key.split("|")
        number = e["collectorNumber"]
        match = re.fullmatch(r"(\d{1,4})/(\d{1,4})", number)
        require(match is not None and card["printed_collector_number"] == number,
                "Missing or conflicting printed number")
        n, denominator = map(int, match.groups())
        require(n > 0 and denominator > 0 and len(parts) == 5
                and parts[:3] == ["pokemon", lang, sid] and bool(parts[4])
                and ((lang == "en" and parts[3].isdigit() and int(parts[3]) == n)
                     or (lang == "jp" and parts[3] == number)), "Canonical number mismatch")
        require(card["provider_card_id"] == e["providerCardId"], "Provider ID mismatch")
        evidence = json.loads(card["source_metadata_json"])
        require(evidence["identityVerification"] in {
            "automatic_cross_source_visual_similarity", "assistant_visual_review_same_card_artwork"
        }, "Unverified identity")
        require(evidence["canonicalBaseId"] == key and evidence["sha256"] == e["sourceSHA256"]
                and evidence["secondSourceSHA256"] != ""
                and HEX.fullmatch(evidence["secondSourceSHA256"]), "Missing cross-source evidence")
        require(card["mirror_permission_status"] == link["rights_status"] == e["rightsStatus"] == "unverified"
                and e["publicationStatus"] == "not_published", "Rights escalation refused")
        require(link["image_url"] == e["sourceImageUrl"] == evidence["imageUrl"]
                and link["local_sha256"] == e["sourceSHA256"]
                and link["reference_status"] == "verified_identity", "Source link mismatch")
        original = contained(bundle.parent / "artwork-private-review", Path(e["originalPath"]))
        check_file(original, e["sourceSHA256"])
        require(e["sourceSHA256"] not in hashes, "Duplicate original image")
        hashes.add(e["sourceSHA256"])
        require(set(e["derivatives"]) == {"thumb", "display"}, "Missing derivative")
        for kind, asset in e["derivatives"].items():
            path = contained(bundle / "preview-assets", bundle / asset["path"])
            require(path.suffix.lower() == ".webp", "Invalid derivative type")
            require(path.stat().st_size == asset["bytes"], "Derivative size mismatch")
            check_file(path, asset["sha256"])
        scopes.setdefault((lang, sid), []).append((n, denominator, card["pack_id"]))
    require(seen == set(cards), "Unmapped delta card")
    require(len(sets) == len(scopes), "Set count mismatch")
    for row in sets:
        lang = next((k for k, v in LANGUAGE.items() if v == row["language"]), None)
        scope = (lang, row["set_id"])
        require(scope in scopes, "Unexpected set")
        nums = scopes.pop(scope)
        metadata = json.loads(row["source_metadata_json"])
        total, printed = metadata["numberedTotal"], metadata["printedTotal"]
        require(type(total) is int and type(printed) is int and 0 < printed <= total <= 10000,
                "Invalid expected roster")
        require(sorted(x[0] for x in nums) == list(range(1, total + 1))
                and all(x[1] == printed and x[2] == row["pack_id"] for x in nums),
                "Incomplete or duplicate numbered roster")
    require(not scopes, "Unregistered scope")
    return entries, cards, sets, link_by_id


def stage(vault, bundle, output):
    vault, bundle, output = map(lambda p: Path(p).resolve(), (vault, bundle, output))
    require(not output.exists(), "Output exists; refusing overwrite")
    require(not output.is_relative_to(vault.parent), "Output must be outside live Vault directory")
    require(not output.is_relative_to(bundle), "Output must be outside input bundle")
    require(output.parent.is_dir(), "Output parent must exist")
    with closing(readonly(bundle / "vault-delta-private.sqlite")) as delta:
        entries, cards, sets, links = validate_bundle(bundle, delta)
    with tempfile.TemporaryDirectory(prefix=".expansion-stage-", dir=output.parent) as work:
        staged = Path(work) / "candidate"
        staged.mkdir()
        snapshot = staged / "vault-candidate.sqlite"
        with closing(readonly(vault)) as source, closing(sqlite3.connect(snapshot)) as target:
            source.backup(target)
            target.row_factory = sqlite3.Row
            target.execute("PRAGMA foreign_keys=ON")
            baseline = {t: target.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in TABLES}
            # Refuse any existing set or identity, including a replay: no duplicate insertion,
            # overwrites, or silent cross-provider identity merges. Resolve separately.
            for row in sets:
                require(not target.execute(
                    "SELECT 1 FROM sets WHERE language=? AND lower(set_id)=lower(?)",
                    (row["language"], row["set_id"])).fetchone(), "Existing set; merge/replay refused")
            for key in cards:
                require(not target.execute("SELECT 1 FROM cards WHERE canonical_printing_id=? OR canonical_base_id=?",
                                           (key, key)).fetchone(), "Existing canonical identity")
            def insert(table, row):
                # Column names come only from the fixed destination schema.
                cols = [r[1] for r in target.execute(f"PRAGMA table_info({table})")]
                require(set(cols) == set(row), f"Schema drift: {table}")
                target.execute(f"INSERT INTO {table} ({','.join(cols)}) VALUES ({','.join('?' for _ in cols)})",
                               [row[c] for c in cols])
            with target:
                for row in sets:
                    insert("sets", row)
                for e in entries:
                    key = e["canonicalBaseId"]
                    card, link = cards[key], links[key].copy()
                    folder = staged / "private-new-images" / e["language"] / e["setId"] / e["sourceSHA256"]
                    folder.mkdir(parents=True)
                    original = contained(bundle.parent / "artwork-private-review", Path(e["originalPath"]))
                    dest = folder / ("original" + original.suffix.lower())
                    shutil.copyfile(original, dest)
                    check_file(dest, e["sourceSHA256"])
                    for kind, asset in e["derivatives"].items():
                        dest_asset = folder / (kind + ".webp")
                        shutil.copyfile(contained(bundle / "preview-assets", bundle / asset["path"]), dest_asset)
                        check_file(dest_asset, asset["sha256"])
                    link["local_relpath"] = dest.relative_to(staged).as_posix()
                    link["local_download_status"] = "downloaded_private_review"
                    insert("cards", card)
                    insert("image_sources", link)
                expected = {"sets": len(sets), "cards": len(cards), "image_sources": len(links)}
                for t in TABLES:
                    require(target.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                            == baseline[t] + expected[t], f"Unexpected row count: {t}")
                require(target.execute("PRAGMA integrity_check").fetchone()[0] == "ok", "Snapshot integrity failure")
                require(not target.execute("PRAGMA foreign_key_check").fetchall(), "Snapshot FK failure")
            # A candidate snapshot is NOT a runtime replacement: previous local image paths
            # still refer to the original Vault tree, not this bundle.
            report = {"classification": "PRIVATE_EXPANSION_SNAPSHOT_NOT_ACTIVATABLE",
                      "baselineCounts": baseline, "added": expected,
                      "sourceManifestSha256": digest(bundle / "integration-manifest.json"),
                      "snapshotSha256": None, "productionWrites": 0,
                      "publicationAuthorized": False,
                      "rollback": "Discard this candidate; original Vault was opened read-only."}
        # Both SQLite handles are closed before directory rename on Windows.
        report["snapshotSha256"] = digest(snapshot)
        write_json(staged / "receipt.json", report)
        require(not output.exists(), "Output appeared during staging")
        staged.rename(output)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", required=True, type=Path)
    parser.add_argument("--bundle", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(stage(args.vault, args.bundle, args.output), indent=2))


if __name__ == "__main__":
    main()
