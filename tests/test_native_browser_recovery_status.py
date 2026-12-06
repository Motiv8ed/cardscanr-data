"""Offline tests for the observed 403 -> Back -> 200 interface transition."""
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from cardscanr_market_engine import native_browser_recovery_status as status

def page(http, navigation="navigate", **extra):
    error = http is not None and http >= 400
    return {
        "url":"https://www.ebay.com.au/sch/i.html" if error else "https://www.ebay.com.au/",
        "title":"Error Page | eBay" if error else "eBay Australia",
        "body":"SORRY\nSomething went wrong on our end\nPlease go back and try again." if error else "Shop by category",
        "visibility":"visible", "challengeUi":{}, "documentHttpStatus":http,
        "documentNavigationType":navigation, "field":not error, "submit":not error,
        "form":"https://www.ebay.com.au/sch/i.html", "method":"get", **extra,
    }

@pytest.mark.parametrize("http", [401,403,429,500,503,None])
def test_error_or_unknown_status_is_not_healthy(http):
    assert not status.classify_recovered_interface(page(http))["normalSearchInterface"]

def test_exact_owner_observed_back_recovery():
    denied = status.classify_recovered_interface(page(403))
    restored = status.classify_recovered_interface(page(200,"back_forward"))
    assert denied["interfaceReason"] == "EBAY_ACCESS_DENIED_403"
    assert not denied["normalSearchInterface"]
    assert restored["normalSearchInterface"]
    assert restored["backForwardInterfaceRestored"]

def test_normal_navigation_not_back():
    assert not status.classify_recovered_interface(page(200))["backForwardInterfaceRestored"]

@pytest.mark.parametrize("overrides",[
    {"url":"https://other.example/"}, {"submit":False}, {"visibility":"prerender"},
    {"title":"Security Measure","body":"Please verify yourself"},
])
def test_rejects_unverified_200(overrides):
    assert not status.classify_recovered_interface(page(200,"back_forward",**overrides))["normalSearchInterface"]

def test_read_only_inspection_never_authorizes_blocked_gate(monkeypatch):
    gate = SimpleNamespace(allowed=False,state_integrity_ok=True,availability_state="PROBE_REQUIRED",active_challenge_count=0)
    check=Mock(return_value=gate)
    monkeypatch.setattr(status,"evaluate_ebay_browser_work_gate",check)
    monkeypatch.setattr(status,"reviewed_browser_identity",lambda:{"targetId":"one"})
    monkeypatch.setattr(status,"_verify_browser",lambda *_:None)
    monkeypatch.setattr(status,"_read",lambda *_:("one",page(200,"back_forward")))
    result=status.inspect_native_browser_recovery()
    assert result["backForwardInterfaceRestored"]
    assert not result["ordinaryGateAllowedBefore"]
    assert not result["ordinaryGateAllowedAfter"]
    assert not result["recoveryAuthorized"]
    assert not result["searchSubmitted"]
    assert not result["gateChangedByInspection"]
    assert check.call_count==2
