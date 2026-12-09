import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from cardscanr_search_index.identity_sidecar import number, registry_map, resolve, compile_index

class IdentitySidecarTests(unittest.TestCase):
    def test_formats(self):
        self.assertEqual(number("TG001/030"),("TG1",30))
        self.assertEqual(number("095/132"),("95",132))
        self.assertIsNone(number("095/0"))
        self.assertIsNone(number("???"))
    def test_registry_language_and_conflict(self):
        reg=registry_map({"sets":[{"setId":"SV10","language":"ja","printedCode":"SV10","printedTotals":[98]}]})
        base={"canonical_base_id":"x","language":"jp","set_id":"SV10","set_code":"24310","collector_number":"067"}
        self.assertEqual(resolve(base,reg)[3:8],("67",98,"registry_single_total","SV10","24310"))
        self.assertIsNone(resolve({**base,"printed_collector_number":"067/132"},reg)[4])
        self.assertIsNone(resolve({**base,"language":"en"},reg)[6])
        self.assertIsNone(resolve({**base,"collector_number":"068","printed_collector_number":"067/098"},reg)[3])
    def test_all_candidates_and_source_unchanged(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);src=root/"source.sqlite";reg=root/"registry.json";out=root/"index.sqlite"
            with closing(sqlite3.connect(src)) as db:
                db.execute("CREATE TABLE cards(canonical_base_id TEXT,language TEXT,set_id TEXT,collector_number TEXT,printed_collector_number TEXT)")
                db.executemany("INSERT INTO cards VALUES(?,?,?,?,?)",[(str(i),"ja","S"+str(i),"067","067/098") for i in range(200)])
                db.commit()
            reg.write_text(json.dumps({"sets":[]}))
            before=src.read_bytes()
            report=compile_index(src,reg,out)
            self.assertEqual(report["retrieval_checked"],200)
            self.assertEqual(report["retrieval_failures"],0)
            self.assertEqual(src.read_bytes(),before)
            with closing(sqlite3.connect(out)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM identity WHERE language='ja' AND local_number='67' AND printed_total=98").fetchone()[0],200)
            with self.assertRaises(ValueError):
                compile_index(src,reg,out)
