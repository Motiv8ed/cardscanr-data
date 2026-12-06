"""Read-only retries never override persistent local or marketplace holds."""
import pytest
from cardscanr_market_engine.native_local_fault_hold import PreclaimReadinessRetry

@pytest.mark.parametrize("reason", [
    "NATIVE_PRICING_BROWSER_NOT_READY", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE",
])
def test_preclaim_readiness_retries_are_bounded(reason):
    budget = PreclaimReadinessRetry()
    assert budget.next_delay(reason) == 15
    assert budget.next_delay(reason) == 30
    assert budget.next_delay(reason) is None
    assert budget.next_delay(reason) is None

def test_success_resets_readiness_retries():
    budget = PreclaimReadinessRetry()
    assert budget.next_delay("PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE") == 15
    assert budget.next_delay(None) is None
    assert budget.next_delay("PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE") == 15

@pytest.mark.parametrize("reason", [
    "PRECLAIM_MARKETPLACE_PAGE_UNVERIFIED",
    "CHALLENGE_REQUIRED", "EBAY_AUTH_REQUIRED", "EBAY_RATE_LIMITED",
    "TEMPORARY_EBAY_SERVER_FAILURE", "LOCAL_HOLD_STATE_UNREADABLE",
    "LOCAL_HOLD_STATE_INVALID", "NATIVE_PRICING_BROWSER_OWNER_CHANGED",
    "SOLD_INPUT_PRESS_TIMEOUT", "SOLD_CONTROL_CHANGED",
    "SEARCH_ATTEMPT_MISSING_OR_ALREADY_CONSUMED",
    "unknown",
])
def test_restrictions_and_uncertain_input_never_get_readiness_retries(reason):
    budget = PreclaimReadinessRetry()
    assert budget.next_delay(reason) is None
    assert budget.next_delay(reason) is None

def test_mixed_local_failures_share_retry_budget():
    budget = PreclaimReadinessRetry()
    assert budget.next_delay("NATIVE_PRICING_BROWSER_NOT_READY") == 15
    assert budget.next_delay("PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE") == 30
    assert budget.next_delay("NATIVE_PRICING_BROWSER_NOT_READY") is None


@pytest.mark.parametrize("mode", ["recovers", "exhausted", "gate_changes", "unsafe_page"])
def test_worker_rechecks_before_claiming_or_holding(tmp_path, monkeypatch, mode):
    from types import SimpleNamespace
    from unittest.mock import Mock
    import workers.market_price_worker as w
    import cardscanr_market_engine.native_local_fault_hold as hold
    import cardscanr_market_engine.gaming_resource_pause as gaming
    budget = Mock()
    budget.budget_exhausted.return_value = None
    budget.transient_hard_stop.return_value = None
    budget.last_hard_stop = None
    budget.submissions_1h.return_value = 0
    budget.submissions_24h.return_value = 0
    monkeypatch.setattr(w.ContinuousSafetyBudget, "from_env", lambda: budget)
    monkeypatch.setattr(w, "owned_daily_full_enable", lambda: False)
    monkeypatch.setattr(w, "native_windows_pricing_selected", lambda: True)
    monkeypatch.setattr(w, "ensure_continuous_au_safety_env", lambda: None)
    monkeypatch.setattr(w, "parse_operation_mode", lambda: "")
    healthy = {"workerState": "SELECTING", "availabilityState": "HEALTHY", "gate": {"allowed": True}}
    blocked = {"workerState": "PROBE_REQUIRED", "availabilityState": "PROBE_REQUIRED", "gate": {"allowed": False}}
    gate = Mock(side_effect=[healthy, blocked, blocked] if mode == "gate_changes" else [healthy] * 3)
    monkeypatch.setattr(w, "classify_continuous_gate", gate)
    for name in ("append_daily_metrics", "_record_supplementary_submission",
                 "_emit_gated_heartbeat", "maybe_resume_transient_halt"):
        monkeypatch.setattr(w, name, lambda *a, **kw: None)
    tighten = Mock()
    monkeypatch.setattr("cardscanr_market_engine.ebay_availability.request_native_local_recovery_probe", tighten)
    code = "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE"
    observations = {
        "recovers": [code, code, None],
        "exhausted": [code, code, code],
        "gate_changes": [code],
        "unsafe_page": ["PRECLAIM_MARKETPLACE_PAGE_UNVERIFIED"],
    }[mode]
    readiness = Mock(side_effect=observations)
    monkeypatch.setattr(hold, "preclaim_readiness", readiness)
    monkeypatch.setattr(gaming, "GamingResourcePauseController",
                        lambda: SimpleNamespace(should_block_new_jobs=lambda: False))
    cfg = SimpleNamespace(provider_name="ebay_browser", worker_id="test",
                          latest_report_path=tmp_path/"latest.json", runs_report_path=tmp_path/"runs.jsonl")
    runner = Mock()
    runner.run_once.return_value = []
    sleeps, logs = [], []
    path = tmp_path/"runtime"/"native_pricing_local_fault_hold.json"
    assert w.run_worker_loop(args=SimpleNamespace(once=False, max_cycles=3), config=cfg,
        runner=runner, poll_seconds=1, max_jobs=3, sleep_func=sleeps.append, logger=logs.append) == 0
    if mode == "recovers":
        runner.run_once.assert_called_once_with(max_jobs=1)
        assert sleeps[:2] == [15, 30]
        assert hold.read_hold(path) is None
        tighten.assert_not_called()
    else:
        runner.run_once.assert_not_called()
        if mode == "gate_changes":
            assert readiness.call_count == 1
            assert hold.read_hold(path) is None
            tighten.assert_not_called()
        else:
            assert hold.read_hold(path) == observations[-1]
            assert tighten.called
