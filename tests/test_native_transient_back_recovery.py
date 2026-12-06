"""No network or real browser: the reviewed Back path must fail closed."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

from cardscanr_market_engine import native_au_pricing_recovery as recovery
from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
from cardscanr_market_engine.providers import post_sold_capture_cdp as cdp

IDENTITY = {"pid": 1, "sessionId": 1, "targetId": "one", "browserId": "browser"}
EXPIRES = datetime.now(timezone.utc) + timedelta(minutes=10)

@pytest.fixture
def back_fixture(monkeypatch):
    prior = {"id": 11, "url": "https://www.ebay.com.au/sch/i.html?_nkw=card", "title": "Results"}
    current = {"id": 12, "url": "https://www.ebay.com.au/error", "title": "Error Page"}
    history = {"currentIndex": 1, "entries": [prior, current]}
    error = Mock(side_effect=[True, True, False])
    gate = Mock(return_value=SimpleNamespace(allowed=True))
    verify = Mock()
    healthy = Mock()
    session = Mock()
    session.call.side_effect = lambda method, *_args, **_kw: history if method == "Page.getNavigationHistory" else {}
    monkeypatch.setattr(recovery, "_reviewed_transient_error_page", error)
    monkeypatch.setattr(recovery, "evaluate_native_browser_work_gate", gate)
    monkeypatch.setattr(recovery, "_verify_browser", verify)
    monkeypatch.setattr(recovery, "_assert_reviewed_browser", healthy)
    monkeypatch.setattr(nav, "_page_socket", lambda target: (target, "fixture"))
    monkeypatch.setattr(cdp, "DirectCdpSession", lambda *_a, **_k: session)
    return SimpleNamespace(history=history, error=error, gate=gate, healthy=healthy, session=session)

def navigation_calls(f):
    return [c for c in f.session.call.call_args_list if c.args[0] == "Page.navigateToHistoryEntry"]

def test_exactly_one_back_then_verify(back_fixture):
    f = back_fixture
    recovery._back_once_from_reviewed_transient_error(IDENTITY, EXPIRES)
    assert len(navigation_calls(f)) == 1
    assert navigation_calls(f)[0].args[1] == {"entryId": 11}
    f.healthy.assert_called_once_with(IDENTITY, EXPIRES)

def test_already_normal_never_goes_back(back_fixture):
    f = back_fixture
    f.error.side_effect = None
    f.error.return_value = False
    recovery._back_once_from_reviewed_transient_error(IDENTITY, EXPIRES)
    assert not navigation_calls(f)
    f.healthy.assert_called_once()

@pytest.mark.parametrize("url", [
    "https://www.ebay.com.au/signin/",
    "https://www.ebay.com.au/splashui/challenge",
    "https://example.org/sch/i.html",
    "https://www.ebay.com.au/error",
])
def test_unsafe_history_refused(back_fixture, url):
    f = back_fixture
    f.history["entries"][0]["url"] = url
    with pytest.raises(RuntimeError, match="TRANSIENT_BACK_PRIOR_PAGE_UNSAFE"):
        recovery._back_once_from_reviewed_transient_error(IDENTITY, EXPIRES)
    assert not navigation_calls(f)

def test_no_history_refused(back_fixture):
    f = back_fixture
    f.history["currentIndex"] = 0
    with pytest.raises(RuntimeError, match="TRANSIENT_BACK_NO_PRIOR_PAGE"):
        recovery._back_once_from_reviewed_transient_error(IDENTITY, EXPIRES)
    assert not navigation_calls(f)

def test_closed_gate_never_navigates(back_fixture):
    f = back_fixture
    f.gate.return_value = SimpleNamespace(allowed=False)
    with pytest.raises(RuntimeError, match="RECOVERY_GATE_CHANGED"):
        recovery._back_once_from_reviewed_transient_error(IDENTITY, EXPIRES)
    assert not navigation_calls(f)

def test_challenge_after_back_does_not_retry(back_fixture):
    f = back_fixture
    f.error.side_effect = [True, True, RuntimeError("TRANSIENT_BACK_UNSAFE_PAGE")]
    with pytest.raises(RuntimeError, match="TRANSIENT_BACK_UNSAFE_PAGE"):
        recovery._back_once_from_reviewed_transient_error(IDENTITY, EXPIRES)
    assert len(navigation_calls(f)) == 1
    f.healthy.assert_not_called()

def test_page_changed_before_back(back_fixture):
    f = back_fixture
    f.error.side_effect = [True, False]
    with pytest.raises(RuntimeError, match="TRANSIENT_BACK_PAGE_CHANGED"):
        recovery._back_once_from_reviewed_transient_error(IDENTITY, EXPIRES)
    assert not navigation_calls(f)

@pytest.mark.parametrize("outcome,reason,evidence,expected", [
    ("provider_unavailable", "ebay_sorry_error_page", [], True),
    ("provider_unavailable", "ebay_sorry_error_page", ["challenge_ui:captcha"], "TRANSIENT_BACK_UNSAFE_PAGE"),
    ("provider_unavailable", "maintenance", [], "TRANSIENT_BACK_NOT_SORRY_PAGE"),
    ("access_blocked", "access denied", [], "TRANSIENT_BACK_UNSAFE_PAGE"),
    ("authentication_required", "signin.ebay", [], "TRANSIENT_BACK_UNSAFE_PAGE"),
    ("challenge_detected", "captcha", [], "TRANSIENT_BACK_UNSAFE_PAGE"),
    ("success", "results_page", [], False),
])
def test_error_classification(monkeypatch, outcome, reason, evidence, expected):
    from cardscanr_market_engine.providers import ebay_browser_provider as provider
    monkeypatch.setattr(recovery, "_verify_browser", lambda *_a: None)
    monkeypatch.setattr(nav, "_read", lambda *_a: ("one", {
        "url":"https://www.ebay.com.au/sch/i.html", "title":"fixture", "body":"fixture",
        "visibility":"visible", "challengeUi":{}, "documentHttpStatus":503,
    }))
    monkeypatch.setattr(provider, "classify_browser_page_state", lambda **_kw: {
        "outcome":outcome, "reason":reason, "activeChallengeEvidence":evidence})
    if isinstance(expected, str):
        with pytest.raises(RuntimeError, match=expected):
            recovery._reviewed_transient_error_page(IDENTITY, EXPIRES)
    else:
        assert recovery._reviewed_transient_error_page(IDENTITY, EXPIRES) is expected
