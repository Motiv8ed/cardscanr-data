"""Offline guard and browser-history tests, no CDP connections or marketplace traffic."""
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace
from contextlib import nullcontext
from unittest.mock import Mock
import pytest
from cardscanr_market_engine import native_transient_homepage_restore as mod

NOW=datetime(2026,12,7,2,tzinfo=timezone.utc)
def fixture(http=503):
    start=NOW-timedelta(hours=2)
    end=NOW-timedelta(hours=1)
    stamp=start.isoformat()
    ref="TEMPORARY_EBAY_SERVER_FAILURE: test"
    availability={"state":"PROBE_REQUIRED","lastOutcome":"cooldown_expired_probe_required",
        "lastFailureReference":ref,"lastSorryAt":stamp,"nextProbeAt":end.isoformat()}
    gate=SimpleNamespace(market="AU",allowed=False,state_integrity_ok=True,active_challenge_count=0,
        probe_in_flight=False,cooldown=None,availability_state="PROBE_REQUIRED",availability=availability)
    probe=SimpleNamespace(allowed=True,state_integrity_ok=True,active_challenge_count=0,probe_in_flight=False)
    item={"incidentId":"test-id","market":"AU","incidentType":"TRANSIENT_EBAY_SORRY","status":"active",
        "classification":"TRANSIENT_EBAY","recordedAt":stamp,
        "evidence":{"documentHttpStatus":http,"failureCategory":"TRANSIENT_EBAY",
                    "providerReportedChallenge":False,"automaticResumeAllowed":False},
        "derived":{"availabilityFailureReference":ref,"marketplaceCooldownIncidentId":"test-id",
                   "marketplaceCooldownReason":"TRANSIENT_EBAY","marketplaceCooldownRecordedAt":stamp,
                   "marketplaceCooldownUntil":end.isoformat()}}
    return gate,probe,item

@pytest.mark.parametrize("http",[500,502,503,599,403,401,429,404,None,"503",True,200])
def test_only_recorded_server_outage_eligible(http):
    g,p,i=fixture(http)
    assert bool(mod.eligible_incident(g,p,[i],now=NOW)) == (type(http) is int and 500<=http<=599)

@pytest.mark.parametrize("field,value",[("allowed",True),("state_integrity_ok",False),
    ("active_challenge_count",1),("probe_in_flight",True),("cooldown",{"reason":"TRANSIENT_EBAY"}),
    ("availability_state","COOLDOWN"),("market","JP")])
def test_blocks_conflicting_gate(field,value):
    g,p,i=fixture()
    setattr(g,field,value)
    assert mod.eligible_incident(g,p,[i],now=NOW) is None

def test_probe_gate_must_allow_and_incident_unique():
    g,p,i=fixture()
    assert mod.eligible_incident(g,p,[i,i],now=NOW) is None
    p.allowed=False
    assert mod.eligible_incident(g,p,[i],now=NOW) is None

def page(status=503):
    return {"url":"https://www.ebay.com.au/sch/i.html","documentHttpStatus":status}

def test_one_back_and_no_search_even_across_restart(monkeypatch,tmp_path):
    g,p,i=fixture()
    monkeypatch.setattr(mod,"_eligible_now",lambda:i)
    monkeypatch.setattr(mod,"read_hold",lambda _:None)
    monkeypatch.setattr(mod,"browser_lock",nullcontext)
    monkeypatch.setattr(mod,"_reviewed_state",lambda:{"same":"hash"})
    monkeypatch.setattr(mod,"reviewed_browser_identity",lambda:{"targetId":"target"})
    monkeypatch.setattr(mod,"_verify_browser",lambda *a:None)
    monkeypatch.setattr(mod,"_reviewed_transient_error_page",lambda *a:True)
    monkeypatch.setattr(mod,"_page_socket",lambda *a:("target","ws"))
    states=iter([("target",page()),("target",{"url":mod._HOME,"documentHttpStatus":200})])
    monkeypatch.setattr(mod,"_read",lambda *a:next(states))
    monkeypatch.setattr(mod,"classify_recovered_interface",lambda x:{
        "normalSearchInterface":x["documentHttpStatus"]==200,
        "backForwardInterfaceRestored":x["documentHttpStatus"]==200,
        "documentHttpStatus":x["documentHttpStatus"]})
    session=Mock()
    history={"currentIndex":1,"entries":[{"id":1,"url":mod._HOME},{"id":2,"url":page()["url"]}]}
    session.call.side_effect=lambda method,*a,**k:history if method=="Page.getNavigationHistory" else {}
    monkeypatch.setattr(mod,"DirectCdpSession",lambda *a,**k:session)
    kwargs={"receipt_dir":tmp_path/"receipts","local_hold_path":tmp_path/"hold"}
    assert mod.restore_expired_transient_homepage(**kwargs)=={"status":"HOMEPAGE_RESTORED","searchSubmitted":False,"gateUnchanged":True}
    assert mod.restore_expired_transient_homepage(**kwargs)=={"status":"ALREADY_ATTEMPTED"}
    actions=[c for c in session.call.call_args_list if c.args[0]!="Page.getNavigationHistory"]
    assert len(actions)==1 and actions[0].args==("Page.navigateToHistoryEntry",{"entryId":1})
    assert "HOMEPAGE_RESTORED" in next((tmp_path/"receipts").glob("*.jsonl")).read_text()

def test_access_denial_never_touches_browser(monkeypatch,tmp_path):
    monkeypatch.setattr(mod,"_eligible_now",lambda:None)
    monkeypatch.setattr(mod,"read_hold",lambda _:None)
    browser=Mock(side_effect=AssertionError("must not touch browser"))
    monkeypatch.setattr(mod,"browser_lock",browser)
    assert mod.restore_expired_transient_homepage(receipt_dir=tmp_path,local_hold_path=tmp_path/"hold")=={"status":"NOT_ELIGIBLE"}
    browser.assert_not_called()
