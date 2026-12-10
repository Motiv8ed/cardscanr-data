"""Regression tests for the private new-expansion staging contract."""
import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from tools.stage_verified_expansion import stage

SCHEMA = """
CREATE TABLE sets (pack_id TEXT NOT NULL, set_id TEXT NOT NULL, language TEXT,
native_set_name TEXT, release_date TEXT, source_metadata_json TEXT NOT NULL,
PRIMARY KEY(pack_id,set_id));
CREATE TABLE cards (canonical_printing_id TEXT PRIMARY KEY,canonical_base_id TEXT NOT NULL,
pack_id TEXT NOT NULL,manifest_origin TEXT NOT NULL,language TEXT NOT NULL,set_id TEXT NOT NULL,
printed_collector_number TEXT,native_card_name TEXT,english_card_name TEXT,native_set_name TEXT,
rarity TEXT,release_date TEXT,provider_card_id TEXT,provider_set_id TEXT,mirror_permission_status TEXT,
original_thumbnail_url TEXT,original_display_url TEXT,source_metadata_json TEXT NOT NULL);
CREATE TABLE image_sources (canonical_printing_id TEXT NOT NULL,image_url TEXT NOT NULL,
source_kind TEXT NOT NULL,image_host TEXT,rights_status TEXT NOT NULL,reference_status TEXT NOT NULL,
local_download_status TEXT NOT NULL,local_relpath TEXT,local_sha256 TEXT,last_http_status INTEGER,
provenance_sha256 TEXT,PRIMARY KEY(canonical_printing_id,image_url),
FOREIGN KEY(canonical_printing_id) REFERENCES cards(canonical_printing_id));
"""


def hash_bytes(data):
    return hashlib.sha256(data).hexdigest()


class ExpansionStageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        live = root / "live"
        live.mkdir()
        self.vault = live / "vault.sqlite"
        self.bundle = root / "bundle"
        self.bundle.mkdir()
        self.delta = self.bundle / "vault-delta-private.sqlite"
        self.out = root / "candidate"
        self.manifest = self.bundle / "integration-manifest.json"
        self.original = root / "artwork-private-review" / "1.png"
        self.original.parent.mkdir()
        # Synthetic bytes exercise the hash/identity contract, not image decoding.
        self.original.write_bytes(b"original-card")
        sha = hash_bytes(b"original-card")
        key = "pokemon|jp|m7|001/001|sample"
        url = "https://example.invalid/m7-1"
        self.entry = {
            "canonicalBaseId": key, "canonicalPrintingIdCandidate": key,
            "language": "jp", "vaultLanguage": "ja", "setId": "m7",
            "collectorNumber": "001/001", "providerCardId": "m7_ja-1",
            "sourceSHA256": sha, "originalPath": str(self.original),
            "sourceImageUrl": url, "rightsStatus": "unverified",
            "publicationStatus": "not_published", "derivatives": {}
        }
        for kind in ("thumb", "display"):
            path = self.bundle / "preview-assets" / (kind + ".webp")
            path.parent.mkdir(exist_ok=True)
            data = kind.encode()
            path.write_bytes(data)
            self.entry["derivatives"][kind] = {"path": path.relative_to(self.bundle).as_posix(),
                                               "bytes": len(data), "sha256": hash_bytes(data)}
        self.save_manifest()
        evidence = {"identityVerification": "automatic_cross_source_visual_similarity",
                    "canonicalBaseId": key, "sha256": sha, "secondSourceSHA256": "a" * 64,
                    "imageUrl": url}
        for path in (self.vault, self.delta):
            c = sqlite3.connect(path)
            c.executescript(SCHEMA)
            c.close()
        c = sqlite3.connect(self.delta)
        with c:
            c.execute("INSERT INTO sets VALUES (?,?,?,?,?,?)",
                      ("p", "m7", "ja", "test set", "2026/11/27",
                       json.dumps({"numberedTotal": 1, "printedTotal": 1})))
            c.execute("INSERT INTO cards VALUES (" + ",".join("?" * 18) + ")",
                      (key, key, "p", "private_candidate", "ja", "m7", "001/001", "native",
                       "sample", "test set", None, "2026/11/27", "m7_ja-1", "m7_ja",
                       "unverified", url, url, json.dumps(evidence)))
            c.execute("INSERT INTO image_sources VALUES (" + ",".join("?" * 11) + ")",
                      (key, url, "provider_display", "example.invalid", "unverified",
                       "verified_identity", "downloaded_private_review", None, sha, 200, "b"*64))
        c.close()
        self.baseline = self.vault.read_bytes()

    def save_manifest(self):
        self.manifest.write_text(json.dumps({"summary": {"productionWrites": 0},
                                             "cards": [self.entry]}), encoding="utf-8")

    def assert_unchanged(self):
        self.assertEqual(self.vault.read_bytes(), self.baseline)

    def test_new_set_snapshot_and_original_unchanged(self):
        result = stage(self.vault, self.bundle, self.out)
        self.assertEqual(result["added"], {"sets": 1, "cards": 1, "image_sources": 1})
        self.assertFalse(result["publicationAuthorized"])
        c = sqlite3.connect(self.out / "vault-candidate.sqlite")
        row = c.execute("SELECT language FROM cards").fetchone()
        path, rights = c.execute("SELECT local_relpath,rights_status FROM image_sources").fetchone()
        c.close()
        self.assertEqual(row, ("ja",))
        self.assertEqual(rights, "unverified")
        self.assertEqual((self.out / path).read_bytes(), self.original.read_bytes())
        self.assert_unchanged()

    def test_replay_is_refused_without_overwrite(self):
        stage(self.vault, self.bundle, self.out)
        with self.assertRaisesRegex(ValueError, "Output exists"):
            stage(self.vault, self.bundle, self.out)
        self.assert_unchanged()

    def test_duplicate_set_in_snapshot_is_refused(self):
        stage(self.vault, self.bundle, self.out)
        # Use a different directory as the proposed staging destination.
        with self.assertRaisesRegex(ValueError, "Existing set"):
            stage(self.out / "vault-candidate.sqlite", self.bundle, self.out.parent / "second")
        self.assertFalse((self.out.parent / "second").exists())

    def test_tampered_original(self):
        self.original.write_bytes(b"tampered")
        with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
            stage(self.vault, self.bundle, self.out)
        self.assertFalse(self.out.exists())
        self.assert_unchanged()

    def test_tampered_derivative(self):
        (self.bundle / "preview-assets" / "thumb.webp").write_bytes(b"xxxxx")
        with self.assertRaises(ValueError):
            stage(self.vault, self.bundle, self.out)
        self.assertFalse(self.out.exists())

    def test_rights_escalation(self):
        self.entry["rightsStatus"] = "approved_for_mirror"
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "Rights escalation"):
            stage(self.vault, self.bundle, self.out)
        self.assertFalse(self.out.exists())

    def test_incomplete_roster(self):
        c = sqlite3.connect(self.delta)
        with c:
            c.execute("UPDATE sets SET source_metadata_json=?",
                      (json.dumps({"numberedTotal": 2, "printedTotal": 1}),))
        c.close()
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            stage(self.vault, self.bundle, self.out)
        self.assertFalse(self.out.exists())
        self.assert_unchanged()

    def test_scope_mismatch(self):
        self.entry["language"] = "en"
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "Language mismatch"):
            stage(self.vault, self.bundle, self.out)
        self.assertFalse(self.out.exists())

    def test_traversal(self):
        self.entry["derivatives"]["thumb"]["path"] = "../artwork-private-review/1.png"
        self.save_manifest()
        with self.assertRaisesRegex(ValueError, "escaped"):
            stage(self.vault, self.bundle, self.out)
        self.assertFalse(self.out.exists())


if __name__ == "__main__":
    unittest.main()
