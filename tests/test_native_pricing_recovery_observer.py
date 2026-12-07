"""No browser traffic, no gate mutation."""
import json
from unittest.mock import Mock
import pytest
from cardscanr_market_engine.native_pricing_recovery_observer import observe as observe_native,publish

def observe(**kwargs):
    kwargs.setdefault('incident_reader', Mock(return_value={}))
    return observe_native(**kwargs)

def held():
    return {"workerState":"HARD_STOP","availabilityState":"CHALLENGE_REQUIRED",
            "activeChallenges":1,"stateIntegrityOk":True,
            "gate":{"allowed":False,"activeChallengeIds":["incident"]}}

def view(status=200,healthy=True):
    return {"documentHttpStatus":status,"normalSearchInterface":healthy,
            "documentNavigationType":"back_forward","ordinaryGateAllowedBefore":False,
            "ordinaryGateAllowedAfter":False,"activeChallengeCount":1}

def test_restored_interface_is_detected_but_no_restart():
    inspect=Mock(return_value=view())
    out=observe(gate_reader=Mock(side_effect=[held(),held()]),inspect=inspect)
    assert out["status"]=="INTERFACE_RESTORED_ACCESS_REVIEW_REQUIRED"
    assert out["interfaceRestored"] and out["readOnly"]
    assert not out["restartAuthorized"] and not out["searchSubmitted"]
    inspect.assert_called_once()

@pytest.mark.parametrize("http,healthy,expected",[(403,False,"ACCESS_DENIED_PAGE_PRESENT"),(403,True,"ACCESS_DENIED_PAGE_PRESENT"),(200,False,"INTERFACE_NOT_VERIFIED"),(None,True,"INTERFACE_NOT_VERIFIED")])
def test_no_false_restoration(http,healthy,expected):
    out=observe(gate_reader=Mock(side_effect=[held(),held()]),inspect=Mock(return_value=view(http,healthy)))
    assert out["status"]==expected
    assert not out["interfaceRestored"] and not out["restartAuthorized"]

@pytest.mark.parametrize("state,expected",[({"stateIntegrityOk":False},"GATE_UNVERIFIED"),({"stateIntegrityOk":True,"gate":{"allowed":True}},"NORMAL_GATE_OPEN"),({"stateIntegrityOk":True,"workerState":"PROBE_REQUIRED","activeChallenges":0},"OTHER_HOLD")])
def test_no_browser_inspection_on_other_states(state,expected):
    inspect=Mock()
    assert observe(gate_reader=Mock(return_value=state),inspect=inspect)["status"]==expected
    inspect.assert_not_called()

def test_changed_gate_never_reports_restoration():
    second=held();second["gate"]["activeChallengeIds"]=["new"]
    out=observe(gate_reader=Mock(side_effect=[held(),second]),inspect=Mock(return_value=view()))
    assert out["status"]=="GATE_CHANGED_DURING_OBSERVATION"
    assert not out["interfaceRestored"]

def test_unavailable_browser_does_not_leak_exception():
    out=observe(gate_reader=Mock(return_value=held()),inspect=Mock(side_effect=RuntimeError("secret")))
    assert out["status"]=="OBSERVATION_UNAVAILABLE"
    assert "secret" not in json.dumps(out)

def test_atomic_report_tracks_transition(tmp_path):
    path=tmp_path/"latest.json"
    a=publish(path,observer=lambda:{"checkedAtUtc":"time1","status":"ERROR"})
    b=publish(path,observer=lambda:{"checkedAtUtc":"time2","status":"RESTORED"})
    c=publish(path,observer=lambda:{"checkedAtUtc":"time3","status":"RESTORED"})
    assert a["statusSinceUtc"]=="time1"
    assert b["statusSinceUtc"]==c["statusSinceUtc"]=="time2"
    assert json.loads(path.read_text())==c
    assert not list(tmp_path.glob('.native-observer-*'))


def test_legacy_403_receipt_is_not_a_confirmed_account_restriction():
    read=Mock(return_value={"evidence":{"documentHttpStatus":403,
        "evidenceQuality":"NO_DIRECT_PAGE_EVIDENCE","providerReportedChallenge":False}})
    out=observe(gate_reader=Mock(side_effect=[held(),held()]),inspect=Mock(return_value=view()),incident_reader=read)
    assert out["observedFailureKinds"]==["HTTP_403_CAUSE_UNDETERMINED"]
    assert out["reviewReason"]=="PRIOR_HTTP_403_CAUSE_UNDETERMINED_INTERFACE_NOW_NORMAL"
    assert not out["accountWideRestrictionProven"]
    assert out["interfaceRestored"] and not out["restartAuthorized"]
    read.assert_called_once_with("incident")

def test_direct_gate_page_remains_distinct_from_uncorroborated_403():
    out=observe(gate_reader=Mock(side_effect=[held(),held()]),inspect=Mock(return_value=view()),
        incident_reader=Mock(return_value={"evidence":{"documentHttpStatus":403,"evidenceQuality":"GATE_PAGE_OBSERVED"}}))
    assert out["observedFailureKinds"]==["DIRECT_GATE_PAGE_OBSERVED"]
    assert not out["restartAuthorized"]
    assert "reviewReason" not in out


def test_403_workflow_exposes_review_stage_not_restart():
    out=observe(gate_reader=Mock(side_effect=[held(),held()]),inspect=Mock(return_value=view()),
        incident_reader=Mock(return_value={"recordedAt":"2026-12-07T00:00:00Z",
            "evidence":{"documentHttpStatus":403,"evidenceQuality":"NO_DIRECT_PAGE_EVIDENCE"}}))
    review=out["accessDenialReview"]
    assert review["stage"]=="ACCESS_RESTORATION_VERIFICATION_REQUIRED"
    assert review["browserRestored"] is True
    assert review["accessRestorationVerified"] is False
    assert review["afterVerifiedReconciliation"]=="EXISTING_OWNER_REVIEWED_SINGLE_PROBE"
    assert review["incidents"][0]["recordedAtUtc"]=="2026-12-07T00:00:00Z"
    assert not out["restartAuthorized"] and not out["searchSubmitted"]

def test_403_review_does_not_disclose_arbitrary_incident_data():
    from cardscanr_market_engine.native_pricing_recovery_observer import prepare_403_review
    review=prepare_403_review("private query",{"recordedAt":"secret","message":"private query",
        "evidence":{"documentHttpStatus":403,"raw":"private query"}})
    assert review["incidentId"] is None and review["recordedAtUtc"] is None
    assert "private query" not in json.dumps(review) and "secret" not in json.dumps(review)
    assert prepare_403_review("cpi_0123456789abcdef",{})["incidentId"]=="cpi_0123456789abcdef"

def test_403_review_distinguishes_still_denied_browser():
    out=observe(gate_reader=Mock(side_effect=[held(),held()]),inspect=Mock(return_value=view(403,False)),
        incident_reader=Mock(return_value={"evidence":{"documentHttpStatus":403}}))
    assert out["status"]=="ACCESS_DENIED_PAGE_PRESENT"
    assert not out["accessDenialReview"]["browserRestored"]
    assert not out["accessDenialReview"]["accessRestorationVerified"]

def test_no_403_review_for_other_incidents():
    out=observe(gate_reader=Mock(side_effect=[held(),held()]),inspect=Mock(return_value=view()),
        incident_reader=Mock(return_value={"evidence":{"documentHttpStatus":503}}))
    assert "accessDenialReview" not in out
