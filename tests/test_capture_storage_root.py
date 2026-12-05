from pathlib import Path
import pytest
from cardscanr_market_engine.providers import post_sold_capture as capture
from cardscanr_market_engine.providers import post_sold_capture_worker as worker


def test_configured_local_root_preserves_job_attempt_identity(monkeypatch, tmp_path):
    monkeypatch.setenv("CARDSCANR_CAPTURE_STORAGE_ROOT", str(tmp_path))
    p = capture.resolve_authoritative_capture_html_path(job_id="job", attempt_id="attempt")
    assert p.parent == tmp_path / "post_sold_captures" / "job" / "attempt"
    assert worker._diagnostic_mirror_dir() == tmp_path / "post_sold_capture_last"
    assert capture.write_utf8_bytes_atomic(p, "Pokémon", reject_existing=True)["byteLength"] == 8
    assert p.read_text(encoding="utf-8") == "Pokémon"


def test_no_override_uses_existing_paths(monkeypatch):
    monkeypatch.delenv("CARDSCANR_CAPTURE_STORAGE_ROOT", raising=False)
    assert capture.authoritative_capture_root() == capture._AUTHORITATIVE_CAPTURE_ROOT
    assert worker._diagnostic_mirror_dir() == worker._LAST_DIR


@pytest.mark.parametrize("invalid", ["relative", "//server/share", chr(92)*2+"server"+chr(92)+"share"])
def test_invalid_storage_root_is_rejected(monkeypatch, invalid):
    monkeypatch.setenv("CARDSCANR_CAPTURE_STORAGE_ROOT", invalid)
    with pytest.raises(ValueError):
        capture.resolve_authoritative_capture_html_path()


def test_explicit_paths_override_configured_root(monkeypatch, tmp_path):
    monkeypatch.setenv("CARDSCANR_CAPTURE_STORAGE_ROOT", str(tmp_path / "configured"))
    explicit = tmp_path / "explicit" / "capture.html"
    assert capture.resolve_authoritative_capture_html_path(explicit_path=explicit) == explicit
    assert capture.resolve_authoritative_capture_html_path(artifact_root=tmp_path / "other").is_relative_to(tmp_path / "other")
