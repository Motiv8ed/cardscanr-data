"""Offline local retry contracts; no marketplace/browser action is executed."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from cardscanr_market_engine import native_pricing_startup_retry as retry


@pytest.fixture
def setup(monkeypatch, tmp_path):
    gate = Mock(return_value=SimpleNamespace(allowed=True, availability_state="HEALTHY", probe_in_flight=False))
    paused = Mock(return_value=False)
    hold = Mock(return_value=None)
    read = Mock(return_value=retry.MISSING)
    launch = Mock()
    sleep = Mock()
    monkeypatch.setattr(retry, "evaluate_ebay_browser_work_gate", gate)
    monkeypatch.setattr(retry, "GamingResourcePauseController", lambda: SimpleNamespace(should_block_new_jobs=paused))
    monkeypatch.setattr(retry, "read_hold", hold)
    monkeypatch.setattr(retry, "preclaim_readiness", read)
    monkeypatch.setattr(retry, "ensure_browser", launch)
    return SimpleNamespace(gate=gate, paused=paused, hold=hold, read=read, launch=launch,
                           sleep=sleep, path=tmp_path/"hold.json",
                           run=lambda: retry.restore_missing_browser(tmp_path/"hold.json", sleep=sleep))


def test_missing_browser_recovers_once(setup):
    setup.read.side_effect = [retry.MISSING, None]
    assert setup.run() == retry.StartupRetryResult("ready", None, 1)
    assert setup.launch.call_count == 1
    assert callable(setup.launch.call_args.kwargs['before_launch'])
    setup.sleep.assert_not_called()


def test_timeout_then_success(setup):
    setup.launch.side_effect = [TimeoutError(), None]
    setup.read.side_effect = [retry.MISSING, retry.MISSING, None]
    assert setup.run() == retry.StartupRetryResult("ready", None, 2)
    setup.sleep.assert_called_once_with(2)


def test_three_startups_max(setup):
    setup.launch.side_effect = RuntimeError(retry.STARTUP_TIMEOUT)
    assert setup.run() == retry.StartupRetryResult("held", retry.MISSING, 3)
    assert setup.launch.call_count == 3
    assert [c.args for c in setup.sleep.call_args_list] == [(2,), (5,)]


def test_transport_retry_is_read_only(setup):
    setup.read.side_effect = [retry.TRANSPORT_WAIT, retry.TRANSPORT_WAIT, None]
    assert setup.run() == retry.StartupRetryResult("ready", None, 0)
    setup.launch.assert_not_called()


def test_persistent_transport_wait_latches_existing_fault(setup):
    setup.read.return_value = retry.TRANSPORT_WAIT
    assert setup.run() == retry.StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE", 0)
    setup.launch.assert_not_called()


@pytest.mark.parametrize("state", ["COOLDOWN", "PROBE_REQUIRED", "CHALLENGE_REQUIRED"])
def test_marketplace_hold_blocks_even_local_launch(setup, state):
    setup.gate.return_value = SimpleNamespace(allowed=False, availability_state=state, probe_in_flight=False)
    assert setup.run().status == "deferred"
    setup.read.assert_not_called()
    setup.launch.assert_not_called()


def test_probe_inflight_blocks(setup):
    setup.gate.return_value.probe_in_flight = True
    assert setup.run().status == "deferred"
    setup.launch.assert_not_called()


def test_gaming_blocks(setup):
    setup.paused.return_value = True
    assert setup.run().reason == "GAMING_RESOURCE_PAUSE"
    setup.launch.assert_not_called()


def test_persistent_hold_blocks(setup):
    setup.hold.return_value = "SOLD_INPUT_PRESS_TIMEOUT"
    assert setup.run().reason == "PERSISTENT_LOCAL_HOLD"
    setup.launch.assert_not_called()


@pytest.mark.parametrize("reason", ["PRECLAIM_MARKETPLACE_PAGE_UNVERIFIED", "NATIVE_PRICING_BROWSER_OWNER_CHANGED", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE"])
def test_unknown_or_restricted_page_never_restarted(setup, reason):
    setup.read.return_value = reason
    assert setup.run() == retry.StartupRetryResult("held", reason, 0)
    setup.launch.assert_not_called()


def test_wrong_listener_no_second_launch(setup):
    setup.launch.side_effect = RuntimeError("Port 9232 has an unexpected or unverifiable owner")
    assert setup.run() == retry.StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE", 1)
    assert setup.launch.call_count == 1
    assert callable(setup.launch.call_args.kwargs['before_launch'])


def test_gate_changes_during_local_retry(setup):
    setup.launch.side_effect = TimeoutError()
    setup.gate.side_effect = [setup.gate.return_value, SimpleNamespace(allowed=False, availability_state="COOLDOWN", probe_in_flight=False)]
    assert setup.run().status == "deferred"
    assert setup.launch.call_count == 1
    assert callable(setup.launch.call_args.kwargs['before_launch'])


def test_gate_changes_after_start(setup):
    setup.read.side_effect = [retry.MISSING, None]
    setup.gate.side_effect = [setup.gate.return_value, SimpleNamespace(allowed=False, availability_state="CHALLENGE_REQUIRED", probe_in_flight=False)]
    assert setup.run().status == "deferred"
    assert setup.launch.call_count == 1
    assert callable(setup.launch.call_args.kwargs['before_launch'])


@pytest.mark.parametrize("block", ["GAMING_RESOURCE_PAUSE", "MARKETPLACE_GATE_CLOSED", "PERSISTENT_LOCAL_HOLD"])
def test_launch_guard_refuses_changed_permission(setup, block):
    def guarded_launch(*, before_launch):
        if block == "GAMING_RESOURCE_PAUSE":
            setup.paused.return_value = True
        elif block == "MARKETPLACE_GATE_CLOSED":
            setup.gate.return_value.allowed = False
        else:
            setup.hold.return_value = "SOLD_INPUT_PRESS_TIMEOUT"
        before_launch()
        pytest.fail("launch after permission changed")
    setup.launch.side_effect = guarded_launch
    result = setup.run()
    assert result.reason == block
    assert result.status == ("held" if block == "PERSISTENT_LOCAL_HOLD" else "deferred")


def test_browser_launch_callback_runs_after_inventory(monkeypatch):
    from contextlib import nullcontext
    from cardscanr_market_engine import native_windows_pricing_browser as browser
    order = []
    monkeypatch.setattr(browser, "browser_lock", nullcontext)
    monkeypatch.setattr(browser, "listener_owner", lambda: order.append("inventory"))
    monkeypatch.setattr(browser, "_launch_args", lambda: ["fixture-chrome"])
    monkeypatch.setattr(browser.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected process creation"))
    def refuse():
        order.append("guard")
        raise retry.StartupDeferred("GAMING_RESOURCE_PAUSE")
    with pytest.raises(retry.StartupDeferred):
        browser.ensure_browser(before_launch=refuse)
    assert order == ["inventory", "guard"]
