import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from tools.build_shared_catalogue_release import write_web_adapter


class SharedSourceAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.src = Path(self.tmp.name) / "source.sqlite"
        self.dest = Path(self.tmp.name) / "website-input.sqlite"
        with closing(sqlite3.connect(self.src)) as db, db:
            db.executescript("""
                create table cards(canonical_base_id,canonical_printing_id,language,set_id,
                    printed_collector_number,collector_number,native_card_name,english_card_name,
                    native_set_name,english_set_name,image_thumbnail_url,image_display_url);
                create table sets(set_id,language,printed_total);
                insert into sets values('me6','en',103),('m7','ja',78);
            """)
            db.executemany("INSERT INTO cards VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", [
                ("pokemon|en|me6|117|kecleon","pokemon|en|me6|117|kecleon","en","me6",
                 "117/103","117","Kecleon","Kecleon","","Delta Reign",None,None),
                ("pokemon|jp|m7|003/078|v","exact-foil-id","ja","m7",
                 "003/078","003","\u30a6\u30c4\u30dc\u30c3\u30c8","Victreebel","\u6ce2\u52d5\u30b7\u30fc\u30ab\u30fc","Aura Seeker",None,None),
            ])

    def test_exact_identity_number_native_name_and_finish_survive_projection(self):
        self.assertEqual(write_web_adapter(self.src,self.dest), {"en": 1, "jp": 1})
        with closing(sqlite3.connect(self.dest)) as db:
            rows = db.execute("SELECT canonical_base_id,language,collector_number,localized_name,physical_printing_id,thumbnail_url FROM cards ORDER BY language").fetchall()
            self.assertEqual(rows, [
                ("pokemon|en|me6|117|kecleon","en","117/103","Kecleon",None,None),
                ("pokemon|jp|m7|003/078|v","jp","003/078","\u30a6\u30c4\u30dc\u30c3\u30c8","exact-foil-id",None),
            ])
            self.assertEqual(db.execute("select printed_total from sets where language='jp'").fetchone(), (78,))

    def test_does_not_guess_native_name_or_erase_declared_printing(self):
        with closing(sqlite3.connect(self.src)) as db, db:
            db.execute("update cards set native_card_name=english_card_name where language='ja'")
        with self.assertRaisesRegex(ValueError,"native or official"):
            write_web_adapter(self.src,self.dest)
        self.assertFalse(self.dest.exists())

    def test_duplicate_base_requires_explicit_printing_model(self):
        with closing(sqlite3.connect(self.src)) as db, db:
            db.execute("INSERT INTO cards SELECT * FROM cards WHERE language='ja'")
        with self.assertRaisesRegex(ValueError,"nonunique canonical base"):
            write_web_adapter(self.src,self.dest)

    def test_does_not_overwrite_existing_output(self):
        self.dest.write_bytes(b"existing")
        with self.assertRaisesRegex(ValueError,"already exists"):
            write_web_adapter(self.src,self.dest)
        self.assertEqual(self.dest.read_bytes(), b"existing")


if __name__ == "__main__":
    unittest.main()
