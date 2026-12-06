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
