import sqlite3
from cardscanr_search_index.number_lookup_gate import install_number_indexes,number_query,audit_pack
def fixture():
 d=sqlite3.connect(':memory:')
 d.executescript("""CREATE TABLE cards(canonical_base_id TEXT,language TEXT,set_id TEXT,normalized_collector_number TEXT);
 CREATE TABLE sets(set_id TEXT,language TEXT,PRIMARY KEY(set_id,language));
 INSERT INTO sets VALUES ('a','ja'),('a','ko');
 INSERT INTO cards VALUES ('ja1','ja','a','25/165'),('ko1','ko','a','25/165'),('ja2','ja','a','25/80'),('ja3','ja','a','tg1/tg30');""")
 return d
def test_all_languages_and_fraction_identity():
 d=fixture();install_number_indexes(d)
 q,a=number_query('025/165');assert {r[0] for r in d.execute(q,a)}=={'ja1','ko1'}
 q,a=number_query('025/165',language='ko',set_id='a');assert [r[0] for r in d.execute(q,a)]==['ko1']
 q,a=number_query('TG01/TG30');assert [r[0] for r in d.execute(q,a)]==['ja3']
 assert audit_pack(d)['pass']
def test_unindexed_pack_fails():
 assert 'all_languages' in audit_pack(fixture())['failures']
def test_duplicate_and_wrong_language_set():
 d=fixture();install_number_indexes(d)
 d.execute("INSERT INTO cards VALUES ('ja1','fr','a','25/165')")
 result=audit_pack(d);assert result['duplicate_ids']==1;assert result['orphan_set_references']==1
def test_missing_identity():
 d=fixture();install_number_indexes(d)
 d.execute("INSERT INTO cards VALUES ('','ja','a','')")
 assert audit_pack(d)['missing_identity']==1


def test_legacy_padding_repair_preserves_identity():
    from cardscanr_search_index.number_lookup_gate import normalize_stored_numbers
    d=fixture();install_number_indexes(d)
    d.execute("UPDATE cards SET normalized_collector_number='025/0165' WHERE canonical_base_id='ja1'")
    assert normalize_stored_numbers(d)==1
    assert normalize_stored_numbers(d)==0
    q,a=number_query('025/165',language='ja')
    assert [r[0] for r in d.execute(q,a)]==['ja1']
    assert audit_pack(d)['pass']
