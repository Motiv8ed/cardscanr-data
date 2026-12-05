import json
import pytest
from cardscanr_market_engine.native_local_fault_hold import local_fault_code, read_hold, persist_hold

@pytest.mark.parametrize("code", ["SOLD_INPUT_MOVE_TIMEOUT", "SOLD_INPUT_PRESS_TIMEOUT", "SOLD_INPUT_RELEASE_DISCONNECTED", "SEARCH_ATTEMPT_MISSING_OR_ALREADY_CONSUMED", "WINDOWS_SEARCH_ATTEMPT_ALREADY_CONSUMED"])
def test_local_fault_hold_survives_restart(tmp_path,code):
    p=tmp_path/"runtime"/"hold.json"
    assert read_hold(p) is None
    row={"status":"failed","providerDiagnostics":{"diagnostics":{"desktopNav":{"search":{"resultCode":code}}}}}
    assert local_fault_code(row)==code
    persist_hold(p,code)
    assert read_hold(p)==code
    assert json.loads(p.read_text())["requiresReviewedRecovery"]
    persist_hold(p,"SOLD_INPUT_MOVE_TIMEOUT")
    assert read_hold(p)==code

@pytest.mark.parametrize("error",["TEMPORARY_EBAY_SERVER_FAILURE", "CHALLENGE_REQUIRED", "EBAY_RATE_LIMITED", "no_reliable_price"])
def test_marketplace_or_sparse_not_local(error):
    assert local_fault_code({"status":"failed","error":error}) is None

def test_corrupt_hold_fails_closed(tmp_path):
    p=tmp_path/"hold.json";p.write_text("{")
    assert read_hold(p)=="LOCAL_HOLD_STATE_UNREADABLE"
    p.write_text("{}")
    assert read_hold(p)=="LOCAL_HOLD_STATE_INVALID"

def test_success_not_held():
    assert local_fault_code({"status":"completed","error":"SOLD_INPUT_MOVE_TIMEOUT"}) is None

def test_exact_log_fallback():
    assert local_fault_code({"status":"failed","error":"Desktop sold navigation failed: SOLD_INPUT_MOVE_TIMEOUT"})=="SOLD_INPUT_MOVE_TIMEOUT"


def test_preclaim_unresponsive_does_not_navigate(monkeypatch):
    from contextlib import nullcontext
    from cardscanr_market_engine import native_windows_pricing_browser as browser
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
    from cardscanr_market_engine.native_local_fault_hold import preclaim_readiness
    monkeypatch.setattr(browser,"browser_lock",nullcontext)
    monkeypatch.setattr(browser,"listener_owner",lambda:123)
    monkeypatch.setattr(browser,"require_active_console_session",lambda:1)
    monkeypatch.setattr(nav,"_window",lambda pid:999)
    def timeout():raise TimeoutError()
    monkeypatch.setattr(nav,"_read",timeout)
    assert preclaim_readiness()=="PRECLAIM_NATIVE_BROWSER_TRANSPORT_WAIT"
    def unknown():raise RuntimeError("unexpected listener owner")
    monkeypatch.setattr(nav,"_read",unknown)
    assert preclaim_readiness()=="PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE"
    monkeypatch.setattr(nav,"_read",lambda:("target",{"visibility":"hidden"}))
    monkeypatch.setattr(nav,"_check_page",lambda page,allow_blank:None)
    monkeypatch.setattr(nav,"renderer_ready_for_target",lambda _:False)
    assert preclaim_readiness()=="NATIVE_PRICING_RENDERER_NOT_READY"
    monkeypatch.setattr(nav,"renderer_ready_for_target",lambda _:True)
    assert preclaim_readiness() is None
    def denied(page,allow_blank):raise RuntimeError("CHALLENGE_REQUIRED")
    monkeypatch.setattr(nav,"_check_page",denied)
    assert preclaim_readiness()=="PRECLAIM_MARKETPLACE_PAGE_UNVERIFIED"


def test_worker_does_not_claim_again_after_input_timeout(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import workers.market_price_worker as w
    import cardscanr_market_engine.native_local_fault_hold as hold
    import cardscanr_market_engine.gaming_resource_pause as gaming
    budget=Mock();budget.budget_exhausted.return_value=None;budget.transient_hard_stop.return_value=None;budget.last_hard_stop=None;budget.submissions_1h.return_value=0;budget.submissions_24h.return_value=0
    monkeypatch.setattr(w.ContinuousSafetyBudget,"from_env",lambda:budget)
    monkeypatch.setattr(w,"owned_daily_full_enable",lambda:False)
    monkeypatch.setattr(w,"native_windows_pricing_selected",lambda:True)
    monkeypatch.setattr(w,"ensure_continuous_au_safety_env",lambda:None)
    monkeypatch.setattr(w,"parse_operation_mode",lambda:"")
    monkeypatch.setattr(w,"classify_continuous_gate",lambda **kw:{"workerState":"SELECTING","availabilityState":"HEALTHY","gate":{"allowed":True}})
    monkeypatch.setattr(w,"append_daily_metrics",lambda *a,**kw:None)
    monkeypatch.setattr(w,"_record_supplementary_submission",lambda *a,**kw:None)
    monkeypatch.setattr(w,"_emit_gated_heartbeat",lambda *a,**kw:None)
    monkeypatch.setattr(w,"maybe_resume_transient_halt",lambda *a,**kw:None)
    monkeypatch.setattr("cardscanr_market_engine.ebay_availability.request_native_local_recovery_probe",lambda:None)
    monkeypatch.setattr(hold,"preclaim_readiness",lambda:None)
    monkeypatch.setattr(gaming,"GamingResourcePauseController",lambda:SimpleNamespace(should_block_new_jobs=lambda:False))
    cfg=SimpleNamespace(provider_name="ebay_browser",worker_id="test",latest_report_path=tmp_path/"latest.json",runs_report_path=tmp_path/"runs.jsonl")
    runner=Mock();runner.run_once.return_value=[{"status":"failed","error":"Desktop sold navigation failed: SOLD_INPUT_MOVE_TIMEOUT","outcomeClass":"TEMPORARY_BROWSER_FAILURE"}]
    args=SimpleNamespace(once=False,max_cycles=4)
    for _ in range(2):
        assert w.run_worker_loop(args=args,config=cfg,runner=runner,poll_seconds=1,max_jobs=3,sleep_func=lambda _:None,logger=lambda *_:None)==0
    assert runner.run_once.call_count==1
    runner.run_once.assert_called_once_with(max_jobs=1)
    assert read_hold(tmp_path/"runtime"/"native_pricing_local_fault_hold.json")=="SOLD_INPUT_MOVE_TIMEOUT"


def test_hold_archive_requires_exact_digest(tmp_path):
    from cardscanr_market_engine.native_local_fault_hold import hold_digest, archive_verified_hold
    p=tmp_path/"hold.json";persist_hold(p,"SOLD_INPUT_MOVE_TIMEOUT");digest=hold_digest(p)
    with pytest.raises(RuntimeError,match="CHANGED"):archive_verified_hold(p,expected_digest="wrong",attempt_id="native-recovery-fixture")
    assert read_hold(p)=="SOLD_INPUT_MOVE_TIMEOUT"
    archive_verified_hold(p,expected_digest=digest,attempt_id="native-recovery-fixture")
    assert not p.exists()
    assert read_hold(tmp_path/"hold.recovered-native-recovery-fixture.json")=="SOLD_INPUT_MOVE_TIMEOUT"

@pytest.mark.parametrize("state",["COOLDOWN","CHALLENGE_REQUIRED","PROBE_REQUIRED"])
def test_local_probe_never_clears_existing_gate(tmp_path,state):
    from datetime import datetime,timedelta,timezone
    from cardscanr_market_engine.ebay_availability import EbayAvailabilitySnapshot, save_availability, request_native_local_recovery_probe, load_availability
    p=tmp_path/"availability.json";now=datetime.now(timezone.utc)
    save_availability(EbayAvailabilitySnapshot(state=state,market="AU",next_probe_at=now+timedelta(hours=1)),path=p,force=True)
    with pytest.raises(RuntimeError,match="CANNOT_CHANGE"):request_native_local_recovery_probe(path=p,now=now)
    assert load_availability(path=p,market="AU").state==state


def test_local_probe_only_tightens_healthy_gate(tmp_path):
    from cardscanr_market_engine.ebay_availability import EbayAvailabilitySnapshot, save_availability, request_native_local_recovery_probe
    p=tmp_path/"availability.json";save_availability(EbayAvailabilitySnapshot(state="HEALTHY",market="AU",confirmed_healthy=True,recovery_health_count=3),path=p,force=True)
    snap=request_native_local_recovery_probe(path=p)
    assert snap.state=="PROBE_REQUIRED" and not snap.confirmed_healthy and snap.recovery_health_count==0 and not snap.probe_in_flight


def test_worker_waits_for_renderer_without_persistent_hold(tmp_path,monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import workers.market_price_worker as w
    import cardscanr_market_engine.native_local_fault_hold as hold
    import cardscanr_market_engine.gaming_resource_pause as gaming
    budget=Mock();budget.budget_exhausted.return_value=None;budget.transient_hard_stop.return_value=None;budget.last_hard_stop=None;budget.submissions_1h.return_value=0;budget.submissions_24h.return_value=0
    monkeypatch.setattr(w.ContinuousSafetyBudget,"from_env",lambda:budget)
    monkeypatch.setattr(w,"owned_daily_full_enable",lambda:False)
    monkeypatch.setattr(w,"native_windows_pricing_selected",lambda:True)
    monkeypatch.setattr(w,"ensure_continuous_au_safety_env",lambda:None)
    monkeypatch.setattr(w,"parse_operation_mode",lambda:"")
    monkeypatch.setattr(w,"classify_continuous_gate",lambda **kw:{"workerState":"SELECTING","availabilityState":"HEALTHY","gate":{"allowed":True}})
    monkeypatch.setattr(w,"append_daily_metrics",lambda *a,**kw:None)
    monkeypatch.setattr(w,"_record_supplementary_submission",lambda *a,**kw:None)
    monkeypatch.setattr(w,"_emit_gated_heartbeat",lambda *a,**kw:None)
    monkeypatch.setattr(w,"maybe_resume_transient_halt",lambda *a,**kw:None)
    monkeypatch.setattr("cardscanr_market_engine.ebay_availability.request_native_local_recovery_probe",lambda:None)
    readiness=iter(["NATIVE_PRICING_RENDERER_NOT_READY","NATIVE_PRICING_RENDERER_NOT_READY"])
    monkeypatch.setattr(hold,"preclaim_readiness",lambda:next(readiness))
    monkeypatch.setattr(gaming,"GamingResourcePauseController",lambda:SimpleNamespace(should_block_new_jobs=lambda:False))
    cfg=SimpleNamespace(provider_name="ebay_browser",worker_id="test",latest_report_path=tmp_path/"latest.json",runs_report_path=tmp_path/"runs.jsonl")
    runner=Mock()
    args=SimpleNamespace(once=False,max_cycles=2)
    assert w.run_worker_loop(args=args,config=cfg,runner=runner,poll_seconds=1,max_jobs=3,sleep_func=lambda _:None,logger=lambda *_:None)==0
    runner.run_once.assert_not_called()
    assert read_hold(tmp_path/"runtime"/"native_pricing_local_fault_hold.json") is None

