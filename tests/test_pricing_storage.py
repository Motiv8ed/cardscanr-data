import json
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from cardscanr_market_engine import pricing_storage as s


@pytest.fixture
def roots(tmp_path, monkeypatch):
    staging = tmp_path / "staging"
    archive = tmp_path / "archive"
    attempt = staging / "post_sold_captures" / "job" / "attempt"
    attempt.mkdir(parents=True)
    archive.mkdir()
    (attempt / "capture.html").write_text("test evidence", encoding="utf-8")
    (attempt / "capture_body.txt").write_text("test body", encoding="utf-8")
    monkeypatch.setattr(s.shutil, "disk_usage", lambda p: SimpleNamespace(free=100*s.GB))
    return staging, archive, attempt


def finalize(staging, attempt):
    s.record_terminal_handoff(staging, "job", "attempt", outcome="updated",
                              durable_result_reference="fixture-result")
    return time.time() + s.ARCHIVE_INTERVAL + 1


def test_active_capture_never_removed(roots):
    staging, archive, attempt = roots
    with pytest.raises(s.StorageHold, match="terminal_handoff_missing"):
        s.archive_finalized_attempt(staging, archive, "job", "attempt")
    assert (attempt / "capture.html").exists()
    assert not list(archive.iterdir())


def test_archive_verify_then_cleanup(roots):
    staging, archive, attempt = roots
    now = finalize(staging, attempt)
    result = s.archive_finalized_attempt(staging, archive, "job", "attempt", now=now)
    assert not attempt.exists()
    with zipfile.ZipFile(result) as z:
        assert z.read("capture.html") == b"test evidence"
        assert z.read("capture_body.txt") == b"test body"
    assert s.expired_archive_candidates(archive, now=now) == []
    assert s.expired_archive_candidates(archive, now=now+s.RETENTION_SECONDS) == [result]


def test_archive_disk_floor_preserves_source(roots, monkeypatch):
    staging, archive, attempt = roots
    now = finalize(staging, attempt)
    monkeypatch.setattr(s.shutil, "disk_usage", lambda p: SimpleNamespace(free=49*s.GB))
    with pytest.raises(s.StorageHold, match="archive_free_floor"):
        s.archive_finalized_attempt(staging, archive, "job", "attempt", now=now)
    assert (attempt / "capture.html").exists()
    assert not list(archive.iterdir())


def test_conflicting_archive_preserves_source(roots):
    staging, archive, attempt = roots
    now = finalize(staging, attempt)
    dest = archive / "job--attempt.zip"
    with zipfile.ZipFile(dest, "w") as z:
        z.writestr("bad", "invalid")
    with pytest.raises(s.StorageHold, match="archive_members_mismatch"):
        s.archive_finalized_attempt(staging, archive, "job", "attempt", now=now)
    assert (attempt / "capture.html").exists()


def test_resume_after_interrupted_source_cleanup(roots, monkeypatch):
    staging, archive, attempt = roots
    now = finalize(staging, attempt)
    original = Path.unlink
    def interrupted(self, *args, **kwargs):
        if self == attempt / "capture_body.txt":
            raise OSError("simulated power loss")
        return original(self, *args, **kwargs)
    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", interrupted)
        with pytest.raises(OSError):
            s.archive_finalized_attempt(staging, archive, "job", "attempt", now=now)
    assert (archive / "job--attempt.zip").exists()
    assert (attempt / s.RECEIPT).exists()
    s.archive_finalized_attempt(staging, archive, "job", "attempt", now=now)
    assert not attempt.exists()


def test_changed_source_never_removed(roots):
    staging, archive, attempt = roots
    now = finalize(staging, attempt)
    (attempt / "capture.html").write_text("changed")
    with pytest.raises(s.StorageHold, match="source_changed"):
        s.archive_finalized_attempt(staging, archive, "job", "attempt", now=now)
    assert (attempt / "capture.html").exists()


def test_incomplete_capture_has_no_handoff(roots):
    staging, archive, attempt = roots
    (attempt / "capture.html.tmp.1").write_text("partial")
    with pytest.raises(s.StorageHold, match="incomplete_attempt"):
        finalize(staging, attempt)
    assert not (attempt / s.RECEIPT).exists()


def test_capacity_limits(roots, monkeypatch):
    staging, archive, attempt = roots
    s.require_capture_capacity(staging)
    monkeypatch.setattr(s, "STAGING_LIMIT", s.CAPTURE_RESERVE + 1)
    with pytest.raises(s.StorageHold, match="staging_limit"):
        s.require_capture_capacity(staging)
    monkeypatch.setattr(s, "STAGING_LIMIT", 2*s.GB)
    monkeypatch.setattr(s.shutil, "disk_usage", lambda p: SimpleNamespace(free=25*s.GB))
    with pytest.raises(s.StorageHold, match="staging_free_floor"):
        s.require_capture_capacity(staging)


def test_grace_period(roots):
    staging, archive, attempt = roots
    finalize(staging, attempt)
    with pytest.raises(s.StorageHold, match="handoff_grace_period"):
        s.archive_finalized_attempt(staging, archive, "job", "attempt")
    assert (attempt / "capture.html").exists()


def test_path_traversal_denied(roots):
    staging, archive, attempt = roots
    with pytest.raises(s.StorageHold, match="invalid_job_attempt"):
        s.archive_finalized_attempt(staging, archive, "..", "attempt")
