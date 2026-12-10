import pytest
from tools.artwork_job_ledger import ArtworkLedger, STAGES


def test_persistent_progress_and_separate_rendering(tmp_path):
    p = tmp_path / "jobs.sqlite"
    ledger = ArtworkLedger(p)
    for stage in STAGES[:-1]:
        assert ledger.record("ja:set:123", "rev1", stage, "receipt-" + stage)
    resumed = ArtworkLedger(p)
    assert not resumed.status("ja:set:123", "rev1")["complete"]
    assert resumed.record("ja:set:123", "rev1", "android_rendered", "device-receipt")
    assert resumed.status("ja:set:123", "rev1")["complete"]


def test_rejects_missing_prerequisite(tmp_path):
    ledger = ArtworkLedger(tmp_path / "jobs.sqlite")
    with pytest.raises(ValueError, match="missing_prerequisite"):
        ledger.record("en:set:1", "rev", "hosted", "url")
    assert not ledger.status("en:set:1", "rev")["stages"]["hosted"]


def test_idempotency_conflict_and_revision_isolation(tmp_path):
    ledger = ArtworkLedger(tmp_path / "jobs.sqlite")
    assert ledger.record("en:set:1", "rev1", "verified", "source1")
    assert not ledger.record("en:set:1", "rev1", "verified", "source1")
    with pytest.raises(ValueError, match="conflicting_evidence"):
        ledger.record("en:set:1", "rev1", "verified", "source2")
    assert not ledger.status("en:set:1", "rev2")["stages"]["verified"]


@pytest.mark.parametrize("stage,evidence", [("unknown", "receipt"), ("verified", "")])
def test_invalid_evidence(tmp_path, stage, evidence):
    ledger = ArtworkLedger(tmp_path / "jobs.sqlite")
    with pytest.raises(ValueError):
        ledger.record("en:set:1", "rev", stage, evidence)


def test_independent_android_and_web(tmp_path):
    ledger = ArtworkLedger(tmp_path / "jobs.sqlite")
    for stage in ("verified", "downloaded", "hosted", "bound", "android_rendered"):
        ledger.record("en:set:1", "rev", stage, stage)
    assert not ledger.status("en:set:1", "rev")["complete"]
    assert not ledger.status("en:set:1", "rev")["stages"]["web_rendered"]
