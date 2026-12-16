"""Candidate artifact checksum and path integrity; no live browser access."""
import hashlib,json
from pathlib import Path
from unittest.mock import patch
import pytest
from cardscanr_market_engine.providers import post_sold_capture_worker as worker
from cardscanr_market_engine.providers.post_sold_capture_process import _hydrate_capture_payload, CaptureProcessResult, capture_process_result_to_sold_page
from cardscanr_market_engine.providers.post_sold_capture import CAPTURE_INTEGRITY_FAILURE

@pytest.fixture
def payload(tmp_path):
    dest=tmp_path/"capture.html"
    output=[]
    with patch.object(worker,"_write_protocol_line",side_effect=output.append),patch.object(worker,"_update_diagnostic_mirror",return_value=(True,None)):
        assert worker._emit({"status":"SUCCESS","html":"<html>Sold</html>","body_text":"Sold",
            "candidates":[{"title":"ピカチュウ","price":"AU $12.00"}],"canonical_itm_href_count":1},
            artifact_path=str(dest))==0
    return output[0]

def test_emitter_and_reader(payload):
    path=Path(payload["candidates_path"])
    data=path.read_bytes()
    assert payload["candidates_sha256"]==hashlib.sha256(data).hexdigest()
    assert payload["candidates_length_bytes"]==len(data)
    meta=json.loads(Path(payload["meta_path"]).read_text(encoding="utf-8"))
    assert meta["candidates_sha256"]==payload["candidates_sha256"]
    out=_hydrate_capture_payload(payload)
    assert out["status"]=="SUCCESS"
    assert out["candidates"]==[{"title":"ピカチュウ","price":"AU $12.00"}]
    assert capture_process_result_to_sold_page(CaptureProcessResult(status="SUCCESS",payload=out),x11_sold_state_verified=True).success

@pytest.mark.parametrize("change",["digest","size","count","path","missing","inline","tampered","invalid_shape","malformed","no_html_path"])
def test_invalid_candidate_artifact(payload,change):
    p=dict(payload)
    path=Path(p["candidates_path"])
    if change=="digest":p["candidates_sha256"]="0"*64
    elif change=="size":p["candidates_length_bytes"]+=1
    elif change=="count":p["candidate_count"]+=1
    elif change=="path":
        other=path.with_name("other_candidates.json");other.write_bytes(path.read_bytes());p["candidates_path"]=str(other)
    elif change=="missing":p.pop("candidates_sha256")
    elif change=="inline":p["candidates"]=[{"price":"AU $1.00"}]
    elif change=="tampered":path.write_bytes(path.read_bytes().replace(b"12.00",b"99.00"))
    elif change in ("invalid_shape","malformed"):
        data=b'[3]' if change=="invalid_shape" else b'not json'
        path.write_bytes(data);p["candidates_sha256"]=hashlib.sha256(data).hexdigest();p["candidates_length_bytes"]=len(data)
    elif change=="no_html_path":p.pop("html_path")
    out=_hydrate_capture_payload(p)
    assert out["status"]==CAPTURE_INTEGRITY_FAILURE
    assert not any(k in out for k in ("candidates","html","body_text"))
    assert not capture_process_result_to_sold_page(CaptureProcessResult(status="SUCCESS",payload=out),x11_sold_state_verified=True).success
