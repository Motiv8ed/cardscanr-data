"""No marketplace requests: response status wins over generic SORRY markup."""
from datetime import datetime, timedelta, timezone
import pytest
from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
from cardscanr_market_engine import native_au_pricing_recovery as recovery
from cardscanr_market_engine.owned_daily_outcomes import classify_exception_outcome
from cardscanr_market_engine.marketplace_ops_state import classify_provider_failure
from cardscanr_market_engine.challenge_incident_evidence import build_challenge_incident_evidence

def error_page(status):
    return {"url":"https://www.ebay.com.au/sch/i.html",
            "title":"Error Page | eBay",
            "body":"SORRY\nSomething went wrong on our end\nPlease go back and try again.",
            "visibility":"visible","challengeUi":{},"documentHttpStatus":status}

@pytest.mark.parametrize("status,code", [
    (401,"EBAY_AUTH_REQUIRED"), (403,"EBAY_ACCESS_DENIED_403"),
    (429,"EBAY_RATE_LIMITED"), (500,"TEMPORARY_EBAY_SERVER_FAILURE"),
    (503,"TEMPORARY_EBAY_SERVER_FAILURE"), (404,"EBAY_DOCUMENT_HTTP_ERROR"),
    (None,"TEMPORARY_EBAY_SERVER_FAILURE"),
])
def test_browser_response_classification(status,code):
    with pytest.raises(nav.NativePageResponseError,match=code) as err:
        nav._check_page(error_page(status))
    assert err.value.status == status

@pytest.mark.parametrize("status,expected",[
    (403,"TRANSIENT_BACK_UNSAFE_HTTP_STATUS"),(429,"TRANSIENT_BACK_UNSAFE_HTTP_STATUS"),
    (401,"TRANSIENT_BACK_UNSAFE_HTTP_STATUS"),(404,"TRANSIENT_BACK_UNSAFE_HTTP_STATUS"),
    (None,"TRANSIENT_BACK_SERVER_STATUS_UNVERIFIED"),(200,"TRANSIENT_BACK_SERVER_STATUS_UNVERIFIED"),
    (503,True),
])
def test_back_classification_requires_actual_server_status(monkeypatch,status,expected):
    monkeypatch.setattr(recovery,"_verify_browser",lambda *_a:None)
    monkeypatch.setattr(nav,"_read",lambda *_a:("target",error_page(status)))
    args=({"targetId":"target"},datetime.now(timezone.utc)+timedelta(minutes=2))
    if expected is True:
        assert recovery._reviewed_transient_error_page(*args)
    else:
        with pytest.raises(RuntimeError,match=expected):
            recovery._reviewed_transient_error_page(*args)

@pytest.mark.parametrize("status,outcome,category",[
    (403,"EBAY_ACCESS_DENIED_403","CHALLENGE_REQUIRED"),
    (429,"EBAY_RATE_LIMITED","TRANSIENT_EBAY"),
    (503,"TEMPORARY_EBAY_SERVER_FAILURE","TRANSIENT_EBAY"),
])
def test_policy_and_evidence_keep_http_status(status,outcome,category):
    message="TEMPORARY_EBAY_SERVER_FAILURE: eBay SORRY/error page during desktop navigation"
    diag={"documentHttpStatus":status,"reason":"ebay_sorry_error_page"}
    assert classify_provider_failure(message,diagnostics=diag)==category
    assert classify_exception_outcome(message,diagnostics=diag)==outcome
    evidence=build_challenge_incident_evidence(diag,category=category)
    assert evidence["documentHttpStatus"]==status
    assert evidence["automaticResumeAllowed"] is False

@pytest.mark.parametrize("value",[True,"403",0,600,{},None])
def test_invalid_status_is_unknown(value):
    assert nav.document_http_status(error_page(value)) is None
