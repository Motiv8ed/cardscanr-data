"""Offline performance regressions; no browser or marketplace requests."""
import hashlib
import json
from pathlib import Path
from unittest.mock import patch
import pytest
from cardscanr_market_engine.providers import post_sold_capture as capture
from cardscanr_market_engine.providers import post_sold_capture_worker as worker
from cardscanr_market_engine.providers import post_sold_capture_process as process

def test_verified_reuse_preserves_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "_ARTIFACT_ROOT", tmp_path / "artifacts")
    source = tmp_path / "auth" / "capture.html"
    body = source.with_name("capture_body.txt")
    html = "<html>日本語 <a href='https://www.ebay.com.au/itm/123'>card</a></html>"
    text = "Sold 7 Dec 2026"
    a = capture.write_utf8_bytes_atomic(source, html, reject_existing=True)
    b = capture.write_utf8_bytes_atomic(body, text, reject_existing=True)
    result = capture.persist_sold_capture_artifact(html=html, body_text=text,
        authoritative_html_path=source, authoritative_html_sha256=a["sha256"],
        authoritative_body_path=body, authoritative_body_sha256=b["sha256"])
    assert result["ok"] and result["sha256Verified"]
    assert result["linkedVerifiedCapture"]
    assert Path(result["htmlPath"]).samefile(source)
    meta = json.loads(Path(result["metaPath"]).read_text(encoding="utf-8"))
    assert Path(meta["bodyPath"]).samefile(body)
    assert meta["sha256"] == hashlib.sha256(html.encode()).hexdigest()
    assert meta["diagnosticOnly"]
    # Removing a diagnostic alias cannot remove original evidence.
    Path(result["htmlPath"]).unlink()
    assert source.read_text(encoding="utf-8") == html

@pytest.mark.parametrize("reason", ["wrong_digest","wrong_content","unavailable_link"])
def test_fallback_is_durable_independent_copy(tmp_path,reason):
    source=tmp_path/"src.html"; dest=tmp_path/"dest.html"
    text="<html>/itm/123</html>"
    digest=hashlib.sha256(text.encode()).hexdigest()
    source.write_text("different" if reason=="wrong_content" else text, encoding="utf-8")
    if reason=="wrong_digest": digest="0"*64
    with patch.object(capture.os,"link",side_effect=OSError("not supported")) if reason=="unavailable_link" else patch.object(capture.os,"link", wraps=capture.os.link) as link:
        with patch.object(capture.os,"fsync",wraps=capture.os.fsync) as sync:
            result=capture._link_verified_capture_or_write(dest,text,source=source,source_sha256=digest)
            assert sync.call_count==1
        if reason!="unavailable_link": link.assert_not_called()
    assert not result.get("linkedVerifiedCapture")
    assert dest.read_text(encoding="utf-8")==text
    assert not dest.samefile(source)

def test_non_durable_only_for_diagnostic_mirror(tmp_path, monkeypatch):
    monkeypatch.setattr(worker,"_LAST_DIR",tmp_path)
    monkeypatch.delenv("CARDSCANR_DIAGNOSTIC_MIRROR_HTML",raising=False)
    with patch.object(capture.os,"fsync",wraps=capture.os.fsync) as sync:
        ok,_=worker._update_diagnostic_mirror({"html_path":"fixture.html","status":"SUCCESS"})
        assert ok and sync.call_count==0
        capture.write_utf8_bytes_atomic(tmp_path/"authoritative","data",reject_existing=True)
        assert sync.call_count==1
        with pytest.raises(ValueError,match="requires_durable"):
            capture.write_utf8_bytes_atomic(tmp_path/"unsafe","data",reject_existing=True,durable=False)

def test_same_second_capture_paths_are_distinct(tmp_path,monkeypatch):
    monkeypatch.setattr(capture,"_ARTIFACT_ROOT",tmp_path)
    a=capture.persist_sold_capture_artifact(html="<html>/itm/1</html>")
    b=capture.persist_sold_capture_artifact(html="<html>/itm/2</html>")
    assert a["htmlPath"]!=b["htmlPath"]
    assert Path(a["htmlPath"]).read_text()=="<html>/itm/1</html>"
    assert Path(b["htmlPath"]).read_text()=="<html>/itm/2</html>"

@pytest.mark.parametrize("phase",["persist_html","persist_body","persist_candidates","persist_meta","diagnostic_mirror"])
def test_precise_persistence_phase(phase):
    assert process._last_capture_phase(("CARDSCANR_CAPTURE_PHASE=persist_artifacts\\nCARDSCANR_CAPTURE_PHASE="+phase).replace("\\n","\n").encode())==phase

def test_normal_worker_exit_does_not_spawn_extra_pid_query(monkeypatch):
    import subprocess,sys
    original=subprocess.Popen
    def spawn(_,**kwargs):
        return original([sys.executable,"-c","print('{\\\"status\\\":\\\"CDP_ENDPOINT_UNAVAILABLE\\\"}')"],**kwargs)
    with patch.object(process.subprocess,"Popen",side_effect=spawn),patch.object(process,"count_worker_descendants") as count:
        result=process.run_capture_worker_process(cdp_endpoint="http://127.0.0.1:9",expected_url=None,expected_query=None,deadline_seconds=5)
        count.assert_not_called()
    assert result.exit_code==0
    assert result.orphan_count_after==0
    assert result.status=="CDP_ENDPOINT_UNAVAILABLE"
