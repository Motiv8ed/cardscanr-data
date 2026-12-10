import hashlib
import json
import pytest
from tools.artwork_job_ledger import ArtworkLedger
from tools.artwork_local_evidence import ingest, run

def fixture(tmp_path):
    card = {"canonicalBaseId":"pokemon|en|s|1", "masterLang":"en",
            "setId":"s","collectorNumber":"1"}
    blob = b"RIFF0000WEBPexample"
    revision = hashlib.sha256(blob).hexdigest()
    meta = {"canonicalBaseId":card["canonicalBaseId"],"language":"en","setId":"s",
            "collectorNumber":"1","sha256":revision,"sourceProvider":"fixture",
            "originalSourceUrl":"https://example.com/card","matchBasis":"exact",
            "rightsBasis":"fixture","provenanceConfidence":"CONFIRMED",
            "publicUrl":"https://example.com/hosted"}
    (tmp_path / "display.webp").write_bytes(blob)
    p = tmp_path / "asset.json"
    p.write_text(json.dumps(meta))
    return card, meta, p, revision

def test_local_only(tmp_path):
    card, meta, p, revision = fixture(tmp_path)
    ledger = ArtworkLedger(tmp_path / "jobs.sqlite")
    ingest(ledger, card, p)
    stages = ledger.status(card["canonicalBaseId"], revision)["stages"]
    assert stages["downloaded"] and stages["verified"]
    assert not stages["hosted"] and not stages["web_rendered"]
    ingest(ledger, card, p)

@pytest.mark.parametrize("field,value",[("language","ja"),("collectorNumber","2"),
    ("rightsBasis",""),("sha256","0"*64)])
def test_reject_invalid(tmp_path, field, value):
    card, meta, p, revision = fixture(tmp_path)
    meta[field] = value
    p.write_text(json.dumps(meta))
    ledger = ArtworkLedger(tmp_path / "jobs.sqlite")
    with pytest.raises(ValueError):
        ingest(ledger, card, p)
    assert not ledger.status(card["canonicalBaseId"], revision)["stages"]["verified"]

def test_duplicate_catalogue_identity(tmp_path):
    card, meta, p, revision = fixture(tmp_path)
    report = run(tmp_path, tmp_path / "jobs.sqlite", [card, card], 1)
    assert report["unmatched"] == 1 and report["verified_local"] == 0
