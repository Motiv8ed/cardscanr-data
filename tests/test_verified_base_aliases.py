import json, sqlite3, tempfile, unittest
from pathlib import Path
from cardscanr_search_index.verified_base_aliases import load_verified_base_aliases, install_verified_base_aliases, resolve_verified_base_id

class VerifiedBaseAliasesTest(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root=Path(self.tmp.name)
        self.path=self.root/"catalog/pokemon/en/verified_base_aliases.json"
        self.path.parent.mkdir(parents=True)
        self.edge={"legacyBaseId":"pokemon|en|23237|001/165|bulbasaur","canonicalBaseId":"pokemon|en|sv3pt5|1|bulbasaur","language":"en","legacySetId":"23237","canonicalSetId":"sv3pt5","canonicalNumber":"1","canonicalName":"Bulbasaur","canonicalRarity":"Common","physicalPrintingEquivalence":False,"decision":"preferred_base_record"}
        self.doc={"schemaVersion":"verified-base-alias-v1","scope":"base_card_only","physicalPrintingEquivalence":False,"aliases":[self.edge],"exceptions":[]}
        self.conn=sqlite3.connect(":memory:")
        self.addCleanup(self.conn.close)
        self.conn.executescript("CREATE TABLE cards(canonical_base_id TEXT PRIMARY KEY,language TEXT,set_id TEXT,collector_number TEXT,canonical_english_name TEXT,rarity TEXT);CREATE TABLE card_aliases(canonical_base_id TEXT,alias TEXT,normalized_alias TEXT,alias_kind TEXT,PRIMARY KEY(canonical_base_id,normalized_alias,alias_kind));")
        self.conn.execute("INSERT INTO cards VALUES(?,?,?,?,?,?)",(self.edge["canonicalBaseId"],"en","sv3pt5","1","Bulbasaur","Common"))
    def write(self): self.path.write_text(json.dumps(self.doc),encoding="utf-8")
    def test_additive_legacy_lookup_preserves_cards(self):
        self.write()
        self.assertEqual(install_verified_base_aliases(self.conn,self.root),1)
        self.assertEqual(resolve_verified_base_id(self.conn,self.edge["legacyBaseId"]),self.edge["canonicalBaseId"])
        self.assertEqual(self.conn.execute("SELECT count(*) FROM cards").fetchone()[0],1)
    def test_changed_target_rejected(self):
        self.write()
        self.conn.execute("UPDATE cards SET rarity='Rare'")
        with self.assertRaises(ValueError): install_verified_base_aliases(self.conn,self.root)
    def test_no_physical_equivalence_or_excluded_alias(self):
        self.edge["physicalPrintingEquivalence"]=True
        self.write()
        with self.assertRaises(ValueError): load_verified_base_aliases(self.root)
        self.edge["physicalPrintingEquivalence"]=False
        self.doc["exceptions"]=[self.edge]
        self.write()
        with self.assertRaises(ValueError): load_verified_base_aliases(self.root)
    def test_committed_registry(self):
        root=Path(__file__).resolve().parents[1]/"public/v1"
        registry=load_verified_base_aliases(root)
        self.assertEqual(len(registry),458)
        self.assertEqual(sum(v["canonicalRarity"]!=v["providerRarity"] for v in registry.values()),11)
        self.assertFalse(any("metal_card" in k for k in registry))
