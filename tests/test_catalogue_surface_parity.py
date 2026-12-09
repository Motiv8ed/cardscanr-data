import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from tools import check_catalogue_surface_parity as parity


class SurfaceParityTests(unittest.TestCase):
    def test_missing_art_does_not_mean_missing_card(self):
        web = {"en": {"x": {"artPlaceholder": True}}, "jp": {}}
        result = parity.audit(web, {"en": {"x": {"x"}}, "jp": {}}, {}, "release")
        self.assertTrue(result["websiteIdentityParity"])
        self.assertEqual(result["languages"]["en"]["websiteArtworkPlaceholders"], 1)

    def test_same_base_does_not_prove_the_foil_exists(self):
        web = {"en": {}, "jp": {"regular": {"ppid": "foil"}}}
        result = parity.audit(web, {"en": {}, "jp": {"regular": {"regular"}}}, {}, "release")
        self.assertFalse(result["websiteIdentityParity"])
        self.assertEqual(result["languages"]["jp"]["unmatchedWebsiteBaseIds"], [])
        self.assertEqual(parity.selected_missing(result, ["regular"]), ["regular"])
        result = parity.audit(web, {"en": {}, "jp": {"regular": {"regular", "foil"}}}, {}, "release")
        self.assertTrue(result["websiteIdentityParity"])

    def test_same_name_and_number_never_invent_an_alias(self):
        web = {"en": {"web": {"name": "Card", "num": "010/100"}}, "jp": {}}
        app = {"en": {"app": {"app"}}, "jp": {}}
        result = parity.audit(web, app, {}, "release")
        self.assertEqual(result["languages"]["en"]["unmatchedWebsiteBaseIds"], ["web"])
        self.assertEqual(result["languages"]["en"]["appOnlyBaseIds"], ["app"])
        aliases = parity.parse_crosswalk([{"websiteId": "web", "appCanonicalBaseId": "app", "evidence": "Reviewed card-face IDs"}])
        result = parity.audit(web, app, aliases, "release")
        self.assertTrue(result["websiteIdentityParity"])
        self.assertEqual(result["languages"]["en"]["reviewedAliasMatches"], 1)
        with self.assertRaisesRegex(ValueError, "one-to-one"):
            parity.parse_crosswalk([
                {"websiteId": "web", "appCanonicalBaseId": "app", "evidence": "Proof A"},
                {"websiteId": "other", "appCanonicalBaseId": "app", "evidence": "Proof B"},
            ])

    def test_crosswalk_cannot_target_another_visible_print_or_wrong_language(self):
        web = {"en": {"web": {}, "also-in-web": {}}, "jp": {}}
        app = {"en": {"also-in-web": {"same"}}, "jp": {"jp-id": {"same"}}}
        for invalid in ["also-in-web", "jp-id"]:
            with self.assertRaisesRegex(ValueError, "crosswalk target"):
                parity.audit(web, app, {"web": invalid}, "release")

    def test_pack_identity_counts_and_bytes_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "pack.sqlite"
            with closing(sqlite3.connect(path)) as c, c:
                c.executescript("""
                    create table cards(canonical_base_id text, canonical_printing_id text, language text);
                    create virtual table cards_fts using fts5(name);
                    insert into cards values('pokemon|jp|m7|1|a', 'printing', 'ja');
                    insert into cards_fts values('native');
                """)
            bin = path.read_bytes()
            d = {"packId": "ja", "rawSqliteBytes": len(bin), "sha256": hashlib.sha256(bin).hexdigest(), "recordCount": 1}
            self.assertEqual(parity.pack_records(path, d, "ja"), {"pokemon|jp|m7|1|a": {"printing"}})
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                parity.pack_records(path, {**d, "sha256": "0" * 64}, "ja")
            with self.assertRaisesRegex(ValueError, "pack record count"):
                parity.pack_records(path, {**d, "recordCount": 2}, "ja")

    def test_website_duplicate_shards_are_not_extra_cards(self):
        with tempfile.TemporaryDirectory() as td:
            dist = Path(td)
            root = dist / "assets/catalogue/en"
            (root / "name").mkdir(parents=True)
            (root / "manifest.json").write_text(json.dumps({"language": "en", "cardCount": 1}))
            for label in ("ab", "cd"):
                (root / "name" / (label + ".json")).write_text(json.dumps([{"id": "card", "lang": "en"}]))
            self.assertEqual(len(parity.website_records(dist, "en")), 1)
            (root / "name/cd.json").write_text(json.dumps([{"id": "card", "lang": "en", "num": "2"}]))
            with self.assertRaisesRegex(ValueError, "conflicting"):
                parity.website_records(dist, "en")


if __name__ == "__main__":
    unittest.main()
