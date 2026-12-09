from datetime import datetime, timedelta, timezone
from functools import partial

import pytest

from cardscanr_market_engine import ebay_availability
from cardscanr_market_engine.ebay_browser_work_gate import evaluate_ebay_browser_work_gate
from scripts import report_ebay_pricing_health as health


@pytest.mark.parametrize(
    "offset, expected_state, expected_outcome",
    [
        (timedelta(minutes=-1), "COOLDOWN", "TEMPORARY_EBAY_SERVER_FAILURE"),
        (timedelta(), "PROBE_REQUIRED", "cooldown_expired_probe_required"),
        (timedelta(minutes=1), "PROBE_REQUIRED", "cooldown_expired_probe_required"),
    ],
)
def test_reports_authoritative_state_without_persisting_or_claiming(
    tmp_path, monkeypatch, offset, expected_state, expected_outcome,
):
    incident_path = tmp_path / "incidents.json"
    operations_path = tmp_path / "ops.json"
    availability_path = tmp_path / "availability.json"
    started = datetime(2026, 12, 2, 20, 56, tzinfo=timezone.utc)
    record = ebay_availability.record_sorry(
        market="AU", now=started, path=availability_path,
    )
    before = availability_path.read_bytes()

    monkeypatch.setattr(health, "evaluate_ebay_browser_work_gate", partial(
        evaluate_ebay_browser_work_gate, availability_path=availability_path,
        ops_path=operations_path, incidents_path=incident_path,
    ))
    current = record.next_probe_at + offset
    view = health._au_availability_for_report(current=current)
    assert view["state"] == expected_state
    assert view["lastOutcome"] == expected_outcome
    assert view["nextProbeAt"]
    assert not view["liveAllowed"]
    assert not view["probeInFlight"]
    assert view["stateIntegrityOk"]
    assert health._market_health_with_au_availability("HEALTHY", view) == "DEFERRED"
    assert availability_path.read_bytes() == before


@pytest.mark.parametrize(
    "state, allowed, integrity, active, previous, expected",
    [
        ("HEALTHY", True, True, 0, "HEALTHY", "HEALTHY"),
        ("HEALTHY", True, True, 0, "NO_RECENT_SUCCESS", "NO_RECENT_SUCCESS"),
        ("CHALLENGE_REQUIRED", False, True, 0, "HEALTHY", "CHALLENGE_REQUIRED"),
        ("HEALTHY", False, True, 1, "HEALTHY", "CHALLENGE_REQUIRED"),
        ("HEALTHY", False, True, 1, "AUTH_REQUIRED", "AUTH_REQUIRED"),
        ("CHALLENGE_REQUIRED", False, False, 0, "HEALTHY", "ERROR"),
        ("PROBE_REQUIRED", False, True, 0, "ERROR", "ERROR"),
    ],
)
def test_market_summary_preserves_fail_closed_and_historical_errors(
    state, allowed, integrity, active, previous, expected,
):
    availability = {
        "state": state,
        "liveAllowed": allowed,
        "stateIntegrityOk": integrity,
        "activeChallenges": active,
    }
    assert health._market_health_with_au_availability(previous, availability) == expected
