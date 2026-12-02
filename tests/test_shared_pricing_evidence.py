from dataclasses import replace
from datetime import datetime,timedelta,timezone
import sqlite3
import pytest
from cardscanr_market_engine.models import MarketPriceKey,SoldComp
from cardscanr_market_engine.ebay_scale.shared_evidence import EvidenceBatch,SharedEvidenceLedger as _Ledger

def SharedEvidenceLedger(path):
    return _Ledger(path,catalogue_release="synthetic-fixture-v1")

NOW=datetime(2026,12,2,tzinfo=timezone.utc)

def key(n,variant="non_holo",language="en"):
    return MarketPriceKey(str(n)+variant+language,"pokemon","Pikachu","pikachu","Pokemon 151","sv3pt5",f"{n}/165",language,variant,"raw","AU","AUD",f"pokemon|{language}|sv3pt5|{n}/165|{variant}|raw|AU|AUD")

def comp(n,i,**changes):
    ident=str(100000000000+n*100+i)
    c=SoldComp(ident,f"Pokemon 151 Pikachu {n}/165 English raw non-holo",3.0,1.0,4.0,"AUD",NOW-timedelta(days=1),f"https://www.ebay.com.au/itm/{ident}","",{})
    return replace(c,**changes)

def test_fifty_cards_across_batches(tmp_path):
    catalogue=tuple(key(n) for n in range(1,51));path=tmp_path/"shadow.sqlite";ledger=SharedEvidenceLedger(path)
    a=EvidenceBatch("first",tuple(comp(n,i) for n in range(1,51) for i in range(3)),True)
    b=EvidenceBatch("second",tuple(comp(n,i) for n in range(1,51) for i in range(2,5)),True)
    assert ledger.ingest(a,catalogue,now=NOW)["inserted"]==150
    assert ledger.candidates(now=NOW)["shadowReadyCards"]==0
    assert ledger.ingest(a,catalogue,now=NOW)["replayed"]
    r=ledger.ingest(b,catalogue,now=NOW);assert r["inserted"]==100 and r["duplicate"]==50
    report=SharedEvidenceLedger(path).candidates(now=NOW);assert report["shadowReadyCards"]==50 and report["livePricesWritten"]==0
    assert all(x["distinctSales"]==5 for x in report["candidates"].values())
    assert ledger.candidates(now=NOW+timedelta(days=31))["shadowReadyCards"]==0

@pytest.mark.parametrize("change",[{"currency":"USD"},{"sold_date":None},{"sold_date":NOW+timedelta(days=1)},{"sold_date":NOW-timedelta(days=31)},{"raw_metadata":{"diagnosticOnly":True}},{"raw_metadata":{"bestOffer":True}},{"sold_price":float("nan")},{"listing_url":"https://example.com/itm/100000000100"},{"title":"Pokemon 151 Pikachu 1/165 English raw Master Ball holo"},{"title":"Pokemon 151 Pikachu 1/165 raw non-holo"},{"title":"Pokemon 151 Pikachu 1/165 English raw holo"},{"title":"Pokemon 151 Pikachu 1/165 Japanese raw non-holo"},{"title":"Pokemon 151 Pikachu 1/198 English raw non-holo"},{"title":"Pokemon 151 Pikachu 1/165 English raw non-holo lot of 3 cards"}])
def test_bad_rows_never_count(tmp_path,change):
    ledger=SharedEvidenceLedger(tmp_path/"db");r=ledger.ingest(EvidenceBatch("a",(comp(1,0,**change),),True),(key(1),),now=NOW)
    assert r.get("inserted",0)==0 and ledger.candidates(now=NOW)["distinctCardsWithEvidence"]==0

def test_conflicting_sale_quarantined_and_duplicate_identity_rejected(tmp_path):
    ledger=SharedEvidenceLedger(tmp_path/"db");keys=(key(1),key(2));rows=tuple(comp(1,i) for i in range(5))
    ledger.ingest(EvidenceBatch("a",rows,True),keys,now=NOW)
    assert ledger.candidates(now=NOW)["shadowReadyCards"]==1
    r=ledger.ingest(EvidenceBatch("b",(replace(rows[0],title=comp(2,0).title),),True),keys,now=NOW)
    assert r["conflicts"]==1 and ledger.candidates(now=NOW)["shadowReadyCards"]==0
    with pytest.raises(ValueError):ledger.ingest(EvidenceBatch("a",rows[1:],True),keys,now=NOW)
    with pytest.raises(ValueError):ledger.ingest(EvidenceBatch("c",rows,True),keys+keys,now=NOW)

@pytest.mark.parametrize("permitted,diagnostic",[(False,False),(True,True)])
def test_source_gate(tmp_path,permitted,diagnostic):
    ledger=SharedEvidenceLedger(tmp_path/"db")
    with pytest.raises(ValueError):ledger.ingest(EvidenceBatch("a",(comp(1,1),),permitted,diagnostic),(key(1),),now=NOW)


def test_index_zero_padding_and_wrong_number(tmp_path):
    ledger=SharedEvidenceLedger(tmp_path/"db")
    rows=(comp(1,0,title="Pokemon 151 Pikachu 001/165 English raw non-holo"),comp(2,0,title="Pokemon 151 Pikachu 2/165 3/165 English raw non-holo"))
    r=ledger.ingest(EvidenceBatch("a",rows,True),(key(1),key(2),key(3)),now=NOW)
    assert r["inserted"]==1 and r["unmatched"]==1


def test_index_does_not_drop_ambiguous_catalogue_identity(tmp_path):
    ledger=SharedEvidenceLedger(tmp_path/"db");k=key(1);other=replace(k,id="duplicate",fingerprint="duplicate")
    r=ledger.ingest(EvidenceBatch("a",(comp(1,0),),True),(k,other),now=NOW)
    assert r["ambiguous"]==1 and r.get("inserted",0)==0

@pytest.mark.parametrize("finish",["Pokeball holo","Pok\u00e9ball holo","Master Ball holo"])
def test_special_foil_never_becomes_ordinary_holo(tmp_path,finish):
    ledger=SharedEvidenceLedger(tmp_path/"db")
    r=ledger.ingest(EvidenceBatch("a",(comp(1,0,title=f"Pokemon 151 Pikachu 1/165 English raw {finish}"),),True),(key(1,"holo"),),now=NOW)
    assert r.get("inserted",0)==0


def test_large_catalogue_index_limits_exact_filter_calls(monkeypatch,tmp_path):
    from cardscanr_market_engine.ebay_scale import shared_evidence as m
    original=m._collector_number_match_info;calls=[]
    def counted(*args):calls.append(1);return original(*args)
    monkeypatch.setattr(m,"_collector_number_match_info",counted)
    catalogue=tuple(key(n) for n in range(1,5001))
    rows=tuple(comp(n,i) for n in range(1,101) for i in range(5))
    ledger=SharedEvidenceLedger(tmp_path/"db")
    r=ledger.ingest(EvidenceBatch("scale",rows,True),catalogue,now=NOW)
    assert r["inserted"]==500 and len(calls)==500
    assert ledger.candidates(now=NOW)["shadowReadyCards"]==100


def test_release_and_catalogue_content_are_immutable(tmp_path):
    path=tmp_path/"db"; ledger=SharedEvidenceLedger(path)
    ledger.ingest(EvidenceBatch("a",(comp(1,0),),True),(key(1),),now=NOW)
    with pytest.raises(ValueError,match="RELEASE_MISMATCH"):_Ledger(path,catalogue_release="v2")
    with pytest.raises(ValueError,match="CONTENT_CHANGED"):ledger.ingest(EvidenceBatch("b",(comp(1,1),),True),(replace(key(1),card_name="Other"),),now=NOW)
    assert ledger.candidates(now=NOW)["catalogueRelease"]=="synthetic-fixture-v1"


def test_replay_includes_rejected_rows_and_is_independent_of_time(tmp_path):
    ledger=SharedEvidenceLedger(tmp_path/"db");rows=(comp(1,0),comp(1,1,currency="USD"));catalogue=(key(1),)
    ledger.ingest(EvidenceBatch("a",rows,True),catalogue,now=NOW)
    assert ledger.ingest(EvidenceBatch("a",rows[::-1],True),catalogue,now=NOW+timedelta(days=31))["replayed"]
    with pytest.raises(ValueError,match="BATCH_CONTENT_CHANGED"):ledger.ingest(EvidenceBatch("a",(rows[0],replace(rows[1],currency="EUR")),True),catalogue,now=NOW)


def test_metadata_cannot_supply_missing_title_identity(tmp_path):
    ledger=SharedEvidenceLedger(tmp_path/"db");c=comp(1,0,title="Pokemon English raw non-holo",raw_metadata={"identityTitle":"Pokemon 151 Pikachu 1/165 English raw non-holo"})
    assert ledger.ingest(EvidenceBatch("a",(c,),True),(key(1),),now=NOW).get("inserted",0)==0


def test_subcent_and_absurd_prices_rejected(tmp_path):
    ledger=SharedEvidenceLedger(tmp_path/"db");rows=tuple(comp(1,i,sold_price=v,total_price=v+1) for i,v in enumerate([.001,1e50]))
    assert ledger.ingest(EvidenceBatch("a",rows,True),(key(1),),now=NOW).get("inserted",0)==0


def test_unversioned_existing_evidence_refused(tmp_path):
    path=tmp_path/"legacy.db"
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE batches(id TEXT PRIMARY KEY,digest TEXT NOT NULL)");db.execute("INSERT INTO batches VALUES ('old','old')")
    with pytest.raises(ValueError,match="UNVERSIONED_LEDGER"):SharedEvidenceLedger(path)
