"""Opt-in Windows owner-recovery tests. The only browser origin is loopback."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sys
import threading
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest

from cardscanr_market_engine import native_au_pricing_recovery as recovery
from cardscanr_market_engine.ebay_availability import EbayAvailabilitySnapshot, load_availability, save_availability
from cardscanr_market_engine.ebay_browser_work_gate import evaluate_ebay_browser_work_gate


@pytest.fixture
def reviewed_state(tmp_path, monkeypatch):
    for key, name in (
        ("EBAY_AVAILABILITY_STATE_PATH", "availability.json"),
        ("CONTROL_PLANE_INCIDENTS_PATH", "incidents.json"),
        ("MARKET_OPS_STATE_PATH", "ops.json"),
        ("CARDSCANR_LIVE_NAV_ATTEMPTS_DIR", "attempts"),
    ):
        monkeypatch.setenv(key, str(tmp_path / name))
    save_availability(EbayAvailabilitySnapshot(
        state="PROBE_REQUIRED", market="AU", last_outcome="owner_reviewed_challenge_resolved_probe_required",
    ), force=True)
    (tmp_path / "incidents.json").write_text(json.dumps({"version": 1, "incidents": {
        "fixture-review": {"incidentId": "fixture-review", "market": "AU", "incidentType": "CHALLENGE",
                           "status": "resolved", "classification": "CHALLENGE_REQUIRED"},
    }}), encoding="utf-8")
    (tmp_path / "ops.json").write_text('{"version":1,"markets":{}}', encoding="utf-8")
    monkeypatch.setattr(recovery, "_assert_windows_runtime_idle", lambda: None)
    monkeypatch.setattr(recovery, "_release", lambda: "fixture-release")
    monkeypatch.setattr(recovery, "_recovery_budget_block", lambda **_scope: None)
    path = tmp_path / "review.json"
    document = {
        "schema": "cardscanr-owner-native-au-probe-v1", "release": "fixture-release",
        "incidentId": "fixture-review", "priceKeyId": "fixture-key",
        "expiresAtUtc": (datetime.now(timezone.utc) + timedelta(minutes=10)).isoformat(),
        "stateSha256": recovery._reviewed_state(),
    }
    path.write_text(json.dumps(document), encoding="utf-8")
    return path, document


@pytest.mark.parametrize("reason", ["DAILY_SUBMISSION_CEILING", "HOURLY_SUBMISSION_CEILING", "SAFETY_LEDGER_FAIL_CLOSED"])
def test_budget_wait_does_not_consume_review_or_start_attempt(reviewed_state, monkeypatch, reason):
    path, review = reviewed_state
    review["browserIdentity"] = {"pid": 1, "sessionId": 1, "targetId": "page", "browserId": "browser"}
    path.write_text(json.dumps(review), encoding="utf-8")
    monkeypatch.setattr(recovery, "_assert_reviewed_browser", lambda *_: None)
    monkeypatch.setattr(recovery, "_recovery_budget_block", lambda **_scope: reason)

    def unexpected(*_args, **_kwargs):
        pytest.fail("A budget wait cannot claim the probe or submit a search")

    monkeypatch.setattr(recovery, "begin_probe", unexpected)
    monkeypatch.setattr(recovery, "_fetch", unexpected)
    before = recovery._reviewed_state()
    assert recovery.run_native_recovery(path, recovery.APPROVAL) == {
        "status": "PROBE_DEFERRED_BUDGET", "reason": reason,
    }
    assert recovery._reviewed_state() == before
    assert not (path.parent / "native_recovery_receipts").exists()


def test_recovery_refuses_missing_or_stale_owner_approval(reviewed_state, monkeypatch):
    path, review = reviewed_state

    def unexpected(*_args):
        pytest.fail("A refused probe must stop before the browser check")

    monkeypatch.setattr(recovery, "_assert_reviewed_browser", unexpected)
    with pytest.raises(RuntimeError, match="OWNER_APPROVAL_REQUIRED"):
        recovery.run_native_recovery(path, "")
    review["stateSha256"] = {}
    path.write_text(json.dumps(review), encoding="utf-8")
    with pytest.raises(RuntimeError, match="OWNER_REVIEW_STATE_CHANGED"):
        recovery.run_native_recovery(path, recovery.APPROVAL)
    assert not load_availability(market="AU").probe_in_flight


def test_recovery_accepts_review_without_marketplace_authorization_reference(reviewed_state, monkeypatch):
    path, review = reviewed_state
    review["browserIdentity"] = {"pid": 1, "sessionId": 1, "targetId": "page", "browserId": "browser"}
    review["stateSha256"] = recovery._reviewed_state()
    path.write_text(json.dumps(review), encoding="utf-8")
    assert "marketplaceAuthorizationReference" not in review

    reached = []

    def reached_browser_check(*_args, **_kwargs):
        reached.append(True)
        raise RuntimeError("REACHED_BROWSER_CHECK")

    monkeypatch.setattr(recovery, "_assert_reviewed_browser", reached_browser_check)
    with pytest.raises(RuntimeError, match="REACHED_BROWSER_CHECK"):
        recovery.run_native_recovery(path, recovery.APPROVAL)
    assert reached


@pytest.mark.parametrize(
    ("diagnostics", "expected_status", "expected_availability"),
    (
        ({"providerOutcome": "challenge_required"}, "PROBE_CHALLENGE", "CHALLENGE_REQUIRED"),
        ({"ownedDailyOutcome": "EBAY_ACCESS_DENIED_403"}, "PROBE_CHALLENGE", "CHALLENGE_REQUIRED"),
        ({"failureClass": "EBAY_RATE_LIMITED"}, "PROBE_COOLDOWN", "COOLDOWN"),
    ),
)
def test_recovery_probe_stops_on_challenge_access_denied_and_rate_limit(
    reviewed_state, monkeypatch, diagnostics, expected_status, expected_availability,
):
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
    from cardscanr_market_engine.providers.errors import ProviderError

    path, review = reviewed_state
    review["browserIdentity"] = {"pid": 1, "sessionId": 1, "targetId": "page", "browserId": "browser"}
    review["stateSha256"] = recovery._reviewed_state()
    path.write_text(json.dumps(review), encoding="utf-8")

    def raise_provider_error(*_args, **_kwargs):
        raise ProviderError("fixture", diagnostics=diagnostics)

    monkeypatch.setattr(recovery, "_assert_reviewed_browser", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(recovery, "_fetch", raise_provider_error)
    monkeypatch.setattr(nav, "recovery_browser_scope", lambda *_args, **_kwargs: nullcontext())

    outcome = recovery.run_native_recovery(path, recovery.APPROVAL)
    assert outcome["status"] == expected_status
    assert load_availability(market="AU").state == expected_availability
    assert not load_availability(market="AU").probe_in_flight


def test_recovery_refuses_new_incident_even_with_reviewed_hashes(reviewed_state, monkeypatch):
    from cardscanr_market_engine.control_plane_incidents import register_incident

    path, review = reviewed_state
    register_incident(market="AU", incident_type="CHALLENGE", classification="CHALLENGE_REQUIRED")
    review["stateSha256"] = recovery._reviewed_state()
    path.write_text(json.dumps(review), encoding="utf-8")
    with pytest.raises(RuntimeError, match="RECOVERY_GATE_NOT_OPEN"):
        recovery.run_native_recovery(path, recovery.APPROVAL)
    assert not load_availability(market="AU").probe_in_flight


@pytest.mark.parametrize(
    "mismatch, expected",
    [
        (None, "REACHED_REVIEWED_BROWSER_CHECK"),
        ("still_waiting", "REVIEWED_INCIDENT_NOT_RECONCILED"),
        ("wrong_reference", "REVIEWED_INCIDENT_NOT_RECONCILED"),
        ("wrong_incident", "REVIEWED_INCIDENT_NOT_RECONCILED"),
        ("wrong_time", "REVIEWED_INCIDENT_NOT_RECONCILED"),
        ("wrong_market", "REVIEWED_INCIDENT_NOT_RECONCILED"),
        ("rate_limit", "REVIEWED_INCIDENT_NOT_RECONCILED"),
        ("provider_challenge", "REVIEWED_INCIDENT_NOT_RECONCILED"),
        ("independent_challenge", "RECOVERY_GATE_NOT_OPEN"),
        ("independent_auth", "RECOVERY_GATE_NOT_OPEN"),
        ("independent_cooldown", "RECOVERY_GATE_NOT_OPEN"),
        ("local_runtime_hold", "REVIEWED_INCIDENT_NOT_RECONCILED"),
    ],
)
def test_reviewed_expired_transient_requires_exact_nonchallenge_incident(
    reviewed_state, monkeypatch, mismatch, expected,
):
    from cardscanr_market_engine import native_local_fault_hold

    path, review = reviewed_state
    now = datetime.now(timezone.utc)
    recorded = now - timedelta(hours=2)
    cooldown_until = recorded + timedelta(minutes=15)
    next_probe_at = now + timedelta(minutes=1) if mismatch == "still_waiting" else now - timedelta(minutes=1)
    ref = "TEMPORARY_EBAY_SERVER_FAILURE: fixture ordinary server failure"
    if mismatch == "rate_limit":
        ref = "EBAY_RATE_LIMITED: fixture"
    save_availability(EbayAvailabilitySnapshot(
        state="COOLDOWN", market="AU", last_outcome="TEMPORARY_EBAY_SERVER_FAILURE",
        last_sorry_at=recorded, next_probe_at=next_probe_at,
        last_failure_reference=ref,
    ), force=True)
    fixture = {
        "incidentId": "reviewed-sorry", "market": "GB" if mismatch == "wrong_market" else "AU",
        "incidentType": "TRANSIENT_EBAY_SORRY", "status": "active", "classification": "TRANSIENT_EBAY",
        "recordedAt": (recorded - timedelta(seconds=1) if mismatch == "wrong_time" else recorded).isoformat(),
        "derived": {
            "availabilityFailureReference": "other outage" if mismatch == "wrong_reference" else ref,
            "marketplaceCooldownIncidentId": "other-incident" if mismatch == "wrong_incident" else "reviewed-sorry",
            "marketplaceCooldownReason": "TRANSIENT_EBAY",
            "marketplaceCooldownRecordedAt": recorded.isoformat(),
            "marketplaceCooldownUntil": cooldown_until.isoformat(),
        },
        "evidence": {
            "failureCategory": "TRANSIENT_EBAY", "automaticResumeAllowed": False,
            "providerReportedChallenge": mismatch == "provider_challenge",
        },
    }
    incidents = {"reviewed-sorry": fixture}
    if mismatch in {"independent_challenge", "independent_auth"}:
        kind = "CHALLENGE" if mismatch == "independent_challenge" else "AUTH"
        incidents["separate-incident"] = {
            "incidentId": "separate-incident", "market": "AU", "incidentType": kind,
            "status": "active", "classification": kind + "_REQUIRED",
        }
    if mismatch == "independent_cooldown":
        from cardscanr_market_engine.marketplace_ops_state import record_marketplace_cooldown

        record_marketplace_cooldown("AU", reason="TRANSIENT_EBAY", now=now, minutes=15)
    (path.parent / "incidents.json").write_text(json.dumps({"version": 1, "incidents": incidents}), encoding="utf-8")
    if mismatch == "local_runtime_hold":
        monkeypatch.setattr(native_local_fault_hold, "hold_digest", lambda _path: "fixture-hold")
        review["localHoldSha256"] = "fixture-hold"
    review["incidentId"] = "reviewed-sorry"
    review["browserIdentity"] = {"pid": 1, "sessionId": 1, "targetId": "page", "browserId": "browser"}
    review["stateSha256"] = recovery._reviewed_state()
    path.write_text(json.dumps(review), encoding="utf-8")
    before = recovery._reviewed_state()

    def stop_at_browser(*_args):
        raise RuntimeError("REACHED_REVIEWED_BROWSER_CHECK")

    monkeypatch.setattr(recovery, "_assert_reviewed_browser", stop_at_browser)
    with pytest.raises(RuntimeError, match=expected):
        recovery.run_native_recovery(path, recovery.APPROVAL)
    assert recovery._reviewed_state() == before
    assert not load_availability(market="AU").probe_in_flight
    assert not (path.parent / "native_recovery_receipts").exists()


@pytest.mark.parametrize("operation", ["navigate", "submit"])
@pytest.mark.parametrize("change", ["expiry", "pid", "sessionId", "targetId", "browserId"])
def test_recovery_revalidates_at_browser_action(monkeypatch, operation, change):
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav

    original = {"pid": 123, "sessionId": 1, "targetId": "page", "browserId": "browser"}
    current = original.copy()
    now = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    expiry = now[0] + timedelta(seconds=10)
    monkeypatch.setattr(recovery, "_now", lambda: now[0])
    monkeypatch.setattr(recovery, "reviewed_browser_identity", lambda: current)
    monkeypatch.setattr(nav, "_page_socket", lambda target: (target, "fixture-socket"))
    state = {"url": "about:blank", "title": "", "body": "", "challengeUi": {}}
    actions = []

    class FakeSession:
        def __init__(self, *_args, **_kwargs):
            # Simulate a change after preliminary verification and socket selection.
            if change == "expiry":
                now[0] = expiry
            else:
                replacement = {"pid": 456, "sessionId": 2, "targetId": "replacement", "browserId": "new-browser"}
                current[change] = replacement[change]

        def evaluate(self, *_args, **_kwargs):
            return state

        def call(self, *_args, **_kwargs):
            actions.append("navigation")

        def evaluate_function(self, *_args, **_kwargs):
            actions.append("submission")

        def close(self):
            pass

    monkeypatch.setattr(nav, "DirectCdpSession", FakeSession)
    guard = lambda target: recovery._verify_browser(original, expiry, target)
    guard("page")
    expected = "OWNER_REVIEW_EXPIRED" if change == "expiry" else "REVIEWED_BROWSER_IDENTITY_CHANGED"
    with nav.recovery_browser_scope(guard), pytest.raises(RuntimeError, match=expected):
        if operation == "navigate":
            nav._open_home("page")
        else:
            nav._activate_control("page", state, "submit")
    assert not actions
    assert nav.verify_recovery_browser() is False


@pytest.mark.skipif(sys.platform != "win32" or os.getenv("CARDSCANR_RUN_WINDOWS_FIXTURE") != "1",
                    reason="requires an active Windows console and Chrome")
@pytest.mark.parametrize("case", ["success", "cooldown", "embedded"])
def test_reviewed_native_recovery_uses_real_browser_and_capture(reviewed_state, tmp_path, monkeypatch, case):
    from cardscanr_market_engine import continuous_safety, native_windows_pricing_browser as chrome, supabase_client
    from cardscanr_market_engine.live_navigation_attempt import lookup_search_submission_event
    from cardscanr_market_engine.models import MarketPriceKey
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
    from cardscanr_market_engine.providers import ebay_browser_provider as browser
    from cardscanr_market_engine.providers import post_sold_capture as capture, post_sold_capture_process as process

    path, review = reviewed_state
    events = []
    date = datetime.now(timezone.utc).strftime("%d %b %Y")
    sold = (f'<h1>Sold listings</h1><ul class="srp-results"><li class="s-item">'
            '<a class="s-item__link" href="https://www.ebay.com.au/itm/123456789012">'
            '<h3 class="s-item__title">Charizard ex 199/197 Obsidian Flames Pokemon</h3></a>'
            f'<span class="s-item__price">AU $85.00</span><p class="s-item__caption">Sold {date}</p>'
            '<span class="s-item__shipping">Free postage</span></li></ul>')

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parts = urlsplit(self.path)
            params = parse_qs(parts.query)
            title = "Local AU fixture"
            if parts.path == "/sch/" and not params:
                body = "Owner-reviewed local page"
                if case == "embedded":
                    body += '<iframe title="Verification" srcdoc="<p>Verify you are human</p>"></iframe>'
                elif case == "success":
                    body += '<iframe id="recaptcha-bootstrap" hidden srcdoc="<p>Passive resource</p>"></iframe>'
            elif parts.path == "/":
                body = '<form action="/sch/"><input name="_nkw"><button>Search</button></form>'
            elif parts.path == "/sch/" and "LH_Sold" not in params and "_nkw" in params:
                event_path, = (tmp_path / "attempts").glob("*.json")
                events.append(lookup_search_submission_event(event_path.name.split(".")[0]))
                if case == "cooldown":
                    title = "Error Page"
                    body = "Sorry, there was a temporary error."
                else:
                    query = urlencode({"_nkw": params["_nkw"][0], "LH_Sold": 1, "LH_Complete": 1})
                    body = f'<a href="/sch/?{query}">Sold items</a>'
            elif parts.path == "/sch/" and "LH_Sold" in params:
                body = sold
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Security-Policy", "default-src 'none'; form-action 'self'")
            self.end_headers()
            self.wfile.write(f"<!doctype html><title>{title}</title>{body}".encode())

        def log_message(self, *_args):
            pass

    class FakeClient:
        def __init__(self, **kwargs):
            assert kwargs["supabase_url"] == "http://127.0.0.1:1"

        def get_price_key(self, key):
            return MarketPriceKey(
                id=key, game="pokemon", card_name="Charizard ex", normalized_card_name="charizard ex",
                set_name="Obsidian Flames", set_code="sv3", collector_number="199/197", language="en",
                variant="raw", condition="raw", market_country="AU", currency="AUD", fingerprint="fixture-au",
            )

    monkeypatch.setattr(supabase_client, "SupabaseMarketEngineClient", FakeClient)
    monkeypatch.setattr(continuous_safety, "BUDGET_LEDGER_PATH", tmp_path / "budget.json")
    monkeypatch.setattr(chrome, "profile_dir", lambda: tmp_path / "chrome")
    monkeypatch.setattr(capture, "_ARTIFACT_ROOT", tmp_path / "artifacts")
    monkeypatch.setattr(capture, "_AUTHORITATIVE_CAPTURE_ROOT", tmp_path / "captures")
    monkeypatch.setenv("SUPABASE_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("SUPABASE_SECRET_KEY", "offline-fixture")
    monkeypatch.delenv("CARDSCANR_PRE_SUBMIT_ONLY", raising=False)
    monkeypatch.delenv("PRE_SUBMIT_ONLY", raising=False)
    # Snapshot environment mutations during the test of the production one-shot CLI.
    for key in ("EBAY_BROWSER_NAV_MODE", "EBAY_BROWSER_ENABLED", "EBAY_BROWSER_MAX_QUERY_ATTEMPTS",
                "MARKET_LOOKUP_PROVIDER", "CARDSCANR_LIVE_ATTEMPT_ID", "CARDSCANR_PRICE_KEY_ID",
                "CARDSCANR_FINGERPRINT", "CARDSCANR_MARKET", "CARDSCANR_CURRENCY",
                "CARDSCANR_RUNTIME_MODE", "CARDSCANR_NAV_RUNTIME_MODE", "CARDSCANR_NAV_CONTEXT_JSON"):
        monkeypatch.setenv(key, os.environ.get(key, ""))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        origin = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(nav, "_ORIGIN", origin)
        monkeypatch.setattr(nav, "_HOME", origin + "/sch/")
        real_capture = process.run_capture_worker_process
        real_market_check = browser.assert_final_url_matches_requested_marketplace

        def local_capture(**kwargs):
            assert kwargs["expected_url"].startswith(origin + "/sch/")
            kwargs["expected_origin"] = "127.0.0.1"
            return real_capture(**kwargs)

        def local_market_check(**kwargs):
            assert kwargs["final_url"].startswith(origin + "/sch/")
            kwargs["final_url"] = kwargs["final_url"].replace(origin, "https://www.ebay.com.au", 1)
            return real_market_check(**kwargs)

        monkeypatch.setattr(process, "run_capture_worker_process", local_capture)
        monkeypatch.setattr(browser, "assert_final_url_matches_requested_marketplace", local_market_check)
        try:
            chrome.ensure_browser()
            nav._open_home(nav._page_socket()[0])
            if case == "embedded":
                from time import monotonic, sleep

                deadline = monotonic() + 8
                while monotonic() < deadline:
                    _, state = nav._read()
                    if state["challengeUi"]["visibleCaptchaFrameCount"]:
                        break
                    sleep(0.15)
                assert state["url"] == origin + "/sch/" and state["title"] == "Local AU fixture"
                assert state["challengeUi"]["visibleCaptchaFrameCount"] == 1
            else:
                nav._wait(nav._page_socket()[0], lambda value: value["url"] == origin + "/sch/")
            review["browserIdentity"] = recovery.reviewed_browser_identity()
            path.write_text(json.dumps(review), encoding="utf-8")
            monkeypatch.setattr(nav, "_HOME", origin + "/")
            if case == "embedded":
                with pytest.raises(RuntimeError, match="CHALLENGE_REQUIRED"):
                    recovery.run_native_recovery(path, recovery.APPROVAL)
                assert not events and not (tmp_path / "attempts").exists()
                assert not load_availability(market="AU").probe_in_flight
                save_availability(EbayAvailabilitySnapshot(state="HEALTHY", market="AU"), force=True)
                monkeypatch.setenv("CARDSCANR_MARKET", "AU")
                navigation = nav.navigate_query_to_sold("Local fixture", attempt_id="embedded-refusal")
                assert navigation.error == "CHALLENGE_REQUIRED"
                assert not events and not list((tmp_path / "attempts").glob("*.json"))
                return
            result = recovery.run_native_recovery(path, recovery.APPROVAL)
            assert len(events) == 1 and events[0]["valid"]
            assert events[0]["attemptId"] == result["attemptId"]
            assert events[0]["event"]["priceKeyId"] == "fixture-key"
            snap = load_availability(market="AU")
            assert not snap.probe_in_flight and not snap.confirmed_healthy
            assert result["status"] == ("PROBE_COOLDOWN" if case == "cooldown" else "PROBE_HEALTHY_STREAK_PENDING")
            assert snap.state == ("COOLDOWN" if case == "cooldown" else "HEALTHY")
            with pytest.raises(RuntimeError, match="OWNER_REVIEW_STATE_CHANGED"):
                recovery.run_native_recovery(path, recovery.APPROVAL)
            assert len(events) == 1
        finally:
            chrome.close_browser()
            server.shutdown()


def test_recovery_failure_receipt_contains_only_known_navigation_codes():
    from cardscanr_market_engine.providers.errors import ProviderError
    exc = ProviderError("not logged", diagnostics={"desktopNav": {
        "search": {"stage": "sold_click", "resultCode": "WINDOWS_PRICING_PAGE_NOT_CONFIRMED",
                   "private": "do not retain"},
        "body": "private page",
    }})
    assert recovery._safe_navigation_failure(exc) == {
        "navigationStage": "sold_click",
        "navigationCode": "WINDOWS_PRICING_PAGE_NOT_CONFIRMED",
    }
    exc = ProviderError("not logged", diagnostics={"desktopNav": {
        "search": {"stage": ["invalid"], "resultCode": "unknown private string"},
    }})
    assert recovery._safe_navigation_failure(exc) == {}


@pytest.mark.parametrize("case", ["normal", "signed_out", "wrong_origin", "query", "missing_form", "challenge"])
def test_fresh_homepage_requires_normal_signed_in_search_form(monkeypatch, case):
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
    browser = {"targetId": "fixture"}
    page = {"url": "https://www.ebay.com.au/", "title": "eBay", "body": "G'day CardScanR!", "visibility": "hidden", "challengeUi": {}, "field": True, "submit": True, "method": "get", "form": "https://www.ebay.com.au/sch/i.html"}
    if case == "signed_out": page["body"] = "Sign in"
    if case == "wrong_origin": page["url"] = "https://example.invalid/"
    if case == "query": page["url"] += "?other=1"
    if case == "missing_form": page["submit"] = False
    monkeypatch.setattr(recovery, "_verify_browser", lambda *_: None)
    monkeypatch.setattr(nav, "_read", lambda *_: ("fixture", page))
    monkeypatch.setattr(nav, "renderer_ready_for_target", lambda _: True)
    if case == "challenge":
        def blocked(*_): raise RuntimeError("CHALLENGE_REQUIRED")
        monkeypatch.setattr(nav, "_check_page", blocked)
    if case == "normal": recovery._assert_reviewed_browser(browser, None)
    else:
        with pytest.raises(RuntimeError): recovery._assert_reviewed_browser(browser, None)


@pytest.mark.parametrize("success", [True, False])
def test_reviewed_local_hold_only_archived_after_verified_probe(reviewed_state,tmp_path,monkeypatch,success):
    from types import SimpleNamespace
    from cardscanr_market_engine.native_local_fault_hold import persist_hold, hold_digest
    from cardscanr_market_engine.ebay_availability import request_native_local_recovery_probe
    from cardscanr_market_engine.live_navigation_attempt import emit_search_submission_started
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
    from cardscanr_market_engine.providers.errors import ProviderError
    path, review = reviewed_state
    monkeypatch.setattr(recovery,"ROOT",tmp_path)
    hold=tmp_path/"reports/runtime/native_pricing_local_fault_hold.json"
    persist_hold(hold,"SOLD_INPUT_MOVE_TIMEOUT")
    save_availability(EbayAvailabilitySnapshot(state="HEALTHY",market="AU"),force=True)
    request_native_local_recovery_probe()
    review.update(incidentId="local-runtime-hold",localHoldSha256=hold_digest(hold),
        browserIdentity={"pid":1,"sessionId":1,"targetId":"page","browserId":"browser"},stateSha256=recovery._reviewed_state())
    path.write_text(json.dumps(review),encoding="utf-8")
    monkeypatch.setattr(recovery,"_assert_reviewed_browser",lambda *_:None)
    monkeypatch.setattr(recovery,"_verify_browser",lambda *_:None)
    monkeypatch.setattr(nav,"recovery_browser_scope",lambda *_:nullcontext())
    def fetch(key,aid):
        if not success:
            raise ProviderError("fixture timeout",diagnostics={"desktopNav":{"search":{"stage":"sold_click","resultCode":"SOLD_INPUT_MOVE_TIMEOUT"}}})
        emit_search_submission_started(attempt_id=aid,price_key_id=key,query="fixture",market="AU")
        return SimpleNamespace(raw_metadata={"postSoldCapturePhase":"POST_SOLD_CAPTURE_READY","currentJobCapture":{"attemptId":aid,"priceKeyId":key}})
    monkeypatch.setattr(recovery,"_fetch",fetch)
    result=recovery.run_native_recovery(path,recovery.APPROVAL)
    assert bool(result.get("localHoldArchived"))==success
    assert hold.exists()!=success
    assert load_availability(market="AU").state==("HEALTHY" if success else "PROBE_REQUIRED")
    if success:
        assert len(list(hold.parent.glob("*.recovered-*.json")))==1


@pytest.mark.parametrize("case", ("valid", "submission", "partial_submission", "corrupt_receipt", "retry_chain",
                                  "wrong_key", "later_budget_event", "no_prior_cap", "later_challenge", "too_old"))
def test_reviewed_retry_proves_budget_and_no_submission(tmp_path, monkeypatch, case):
    from types import SimpleNamespace
    from cardscanr_market_engine import continuous_safety, live_navigation_attempt, navigation_runtime_context
    from cardscanr_market_engine import supabase_env_loader

    monkeypatch.setattr(supabase_env_loader, "load_supabase_env", lambda: None)

    now = datetime.now(timezone.utc)
    failed = now - timedelta(hours=5 if case == "too_old" else 1)
    recorded = failed - timedelta(hours=2)
    ref = "TEMPORARY_EBAY_SERVER_FAILURE: test"
    prior = "native-recovery-" + "a" * 64
    incident = {
        "incidentId": "original", "market": "AU", "incidentType": "TRANSIENT_EBAY_SORRY",
        "status": "active", "classification": "TRANSIENT_EBAY", "recordedAt": recorded.isoformat(),
        "derived": {"availabilityFailureReference": ref, "marketplaceCooldownIncidentId": "original",
                    "marketplaceCooldownReason": "TRANSIENT_EBAY", "marketplaceCooldownRecordedAt": recorded.isoformat(),
                    "marketplaceCooldownUntil": (recorded + timedelta(minutes=15)).isoformat()},
        "evidence": {"failureCategory": "TRANSIENT_EBAY", "providerReportedChallenge": False,
                     "automaticResumeAllowed": False},
    }
    availability = {
        "state": "PROBE_REQUIRED", "lastOutcome": "probe_finalize_timeout_safe",
        "confirmedHealthy": False, "probeInFlight": False, "recoveryHealthCount": 0,
        "nextProbeAt": failed.isoformat(), "lastSorryAt": recorded.isoformat(), "lastFailureReference": ref,
    }
    if case == "later_challenge":
        availability["lastChallengeIncidentId"] = "other"
    monkeypatch.setattr(recovery, "availability_path", lambda: tmp_path / "availability.json")
    nav = tmp_path / "nav_context.json"
    monkeypatch.setattr(navigation_runtime_context, "DEFAULT_CONTEXT_PATH", nav)
    nav.write_text(json.dumps({
        "currentAttemptId": prior, "currentPriceKeyId": "wrong" if case == "wrong_key" else "golduck",
        "currentMarket": "AU", "currentCurrency": "AUD", "currentQuery": None, "preSubmitOnly": False,
        "recordedAtUtc": (failed - timedelta(seconds=1)).isoformat(),
    }), encoding="utf-8")
    receipts = tmp_path / "native_recovery_receipts"
    receipts.mkdir()
    path = receipts / ("a" * 64 + ".jsonl")
    rows = [{"attemptId": prior, "incidentId": "original", "status": status}
            for status in ("CLAIMED", "PROBE_FAILED_SAFE")]
    if case == "retry_chain":
        rows[0]["retryOf"] = "some-other-attempt"
    path.write_text("X" if case == "corrupt_receipt" else "\n".join(map(json.dumps, rows)), encoding="utf-8")
    event_dir = tmp_path / "live_nav_attempts"
    event_dir.mkdir()
    e = event_dir / (prior + ".SEARCH_SUBMISSION_STARTED.json")
    monkeypatch.delenv("CARDSCANR_LIVE_NAV_ATTEMPTS_DIR", raising=False)
    monkeypatch.setattr(live_navigation_attempt, "DEFAULT_EVENTS_DIR", event_dir)
    monkeypatch.setattr(live_navigation_attempt, "attempts_dir_wsl", lambda: "/fixture")
    if case == "submission":
        e.write_text("corrupt still blocks", encoding="utf-8")
    if case == "partial_submission":
        e.with_suffix(e.suffix + ".tmp.1").touch()
    stamps = [failed - timedelta(hours=2)] * (59 if case == "no_prior_cap" else 60)
    if case == "later_budget_event":
        stamps.append(failed)
    budget = SimpleNamespace(submissions=stamps, max_submissions_per_day=60,
                             max_submissions_per_hour=20, ledger_initialized=True, fail_closed=False)
    monkeypatch.setattr(continuous_safety.ContinuousSafetyBudget, "from_env", lambda: budget)
    assert recovery._matches_unsubmitted_budget_retry(
        prior, incident, "original", "golduck", availability, now=now,
    ) is (case == "valid")

def test_retry_still_requires_fresh_owner_review_and_respects_budget(reviewed_state, monkeypatch):
    path, review = reviewed_state
    review["retryOf"] = "native-recovery-" + "a" * 64
    review["browserIdentity"] = {"pid": 1, "sessionId": 1, "targetId": "page", "browserId": "browser"}
    path.write_text(json.dumps(review), encoding="utf-8")
    verified = []
    monkeypatch.setattr(recovery, "_matches_unsubmitted_budget_retry", lambda *_a, **_kw: True)
    monkeypatch.setattr(recovery, "_assert_reviewed_browser", lambda *args: verified.append(args))
    monkeypatch.setattr(recovery, "_recovery_budget_block", lambda **_scope: "DAILY_SUBMISSION_CEILING")
    with pytest.raises(RuntimeError, match="OWNER_APPROVAL_REQUIRED"):
        recovery.run_native_recovery(path, "")
    assert recovery.run_native_recovery(path, recovery.APPROVAL) == {
        "status": "PROBE_DEFERRED_BUDGET", "reason": "DAILY_SUBMISSION_CEILING",
    }
    assert len(verified) == 1
    assert not (path.parent / "native_recovery_receipts").exists()


@pytest.mark.parametrize("case", ["valid", "prior_budget_retry", "no_marker", "not_canonical", "same_key",
                                  "wrong_fingerprint", "new_challenge", "changed_context", "expired",
                                  "wrong_stage", "replacement_chain", "sold_valid", "sold_expired",
                                  "sold_pointer", "sold_http", "sold_incomplete", "sold_missing",
                                  "sold_request", "sold_wrong_diagnosis", "sold_duplicate", "sold_wrong_type",
                                  "sold_replacement_chain", "sold_same_key", "sold_new_challenge", "sold_no_marker"])
def test_reviewed_replacement_proves_prior_marker_without_replaying_it(tmp_path, monkeypatch, case):
    from cardscanr_market_engine import live_navigation_attempt as events, navigation_runtime_context

    now = datetime.now(timezone.utc)
    final = now - timedelta(hours=5 if case in {"expired", "sold_expired"} else 1)
    old = "native-recovery-" + "a" * 64
    cid = "ordinary-expired-au-outage"
    ref = "TEMPORARY_EBAY_SERVER_FAILURE: fixture"
    sorry = final - timedelta(hours=2)
    incident = {
        "incidentId": cid, "market": "AU", "incidentType": "TRANSIENT_EBAY_SORRY",
        "status": "active", "classification": "TRANSIENT_EBAY", "recordedAt": sorry.isoformat(),
        "derived": {"availabilityFailureReference": ref, "marketplaceCooldownIncidentId": cid,
                    "marketplaceCooldownReason": "TRANSIENT_EBAY", "marketplaceCooldownRecordedAt": sorry.isoformat(),
                    "marketplaceCooldownUntil": (sorry + timedelta(hours=1)).isoformat()},
        "evidence": {"failureCategory": "TRANSIENT_EBAY", "providerReportedChallenge": False,
                     "automaticResumeAllowed": False},
    }
    availability = {
        "state": "PROBE_REQUIRED", "lastOutcome": "probe_finalize_timeout_safe",
        "confirmedHealthy": False, "probeInFlight": False, "recoveryHealthCount": 0,
        "nextProbeAt": final.isoformat(), "lastSorryAt": sorry.isoformat(), "lastFailureReference": ref,
    }
    if case in {"new_challenge", "sold_new_challenge"}:
        availability["lastChallengeIncidentId"] = "live-challenge"
    monkeypatch.setattr(recovery, "availability_path", lambda: tmp_path / "availability.json")
    ctx = tmp_path / "context.json"
    monkeypatch.setattr(navigation_runtime_context, "DEFAULT_CONTEXT_PATH", ctx)
    fp = "pokemon|en|sv3pt5|55|golduck|raw|raw|au|aud"
    ctx.write_text(json.dumps({
        "currentAttemptId": "other" if case == "changed_context" else old, "currentPriceKeyId": "golduck",
        "currentMarket": "AU", "currentCurrency": "AUD", "preSubmitOnly": False,
        "recordedAtUtc": (final - timedelta(minutes=1)).isoformat(), "currentFingerprint": fp,
    }), encoding="utf-8")
    receipts = tmp_path / "native_recovery_receipts"
    receipts.mkdir()
    receipt = receipts / ("a" * 64 + ".jsonl")
    claim = {"attemptId": old, "incidentId": cid, "status": "CLAIMED"}
    if case in {"replacement_chain", "sold_replacement_chain"}:
        claim["replacementFor"] = "native-recovery-" + "b" * 64
    if case == "prior_budget_retry":
        claim["retryOf"] = "native-recovery-" + "b" * 64
    finish = {"attemptId": old, "incidentId": cid, "status": "PROBE_FAILED_SAFE",
              "navigationStage": "sold_click" if case == "wrong_stage" else "submit",
              "navigationCode": "Rendered pricing control changed or is obscured"}
    if case.startswith("sold_"):
        from cardscanr_market_engine.providers.native_sold_trace import COUNTERS, FLAGS
        trace = {**dict.fromkeys(COUNTERS, 0), **dict.fromkeys(FLAGS, False),
                 "pressAcknowledged": 1, "releaseAcknowledged": 1, "polls": 73, "traceReady": True}
        finish.update(navigationStage="sold_result_verification",
                      navigationCode="WINDOWS_PRICING_PAGE_NOT_CONFIRMED",
                      soldTrace=trace, recoveryDiagnosis="LOCAL_INPUT_DELIVERY_UNCONFIRMED")
        if case == "sold_pointer": trace["anyPointerDown"] = 1
        if case == "sold_http": trace["http429"] = True
        if case == "sold_incomplete": trace["traceIncomplete"] = True
        if case == "sold_missing": del trace["http403"]
        if case == "sold_request": trace["documentRequests"] = 1
        if case == "sold_wrong_diagnosis": finish["recoveryDiagnosis"] = "TRACE_INCOMPLETE"
        if case == "sold_duplicate": trace["pressAcknowledged"] = 2
        if case == "sold_wrong_type": trace["pressAcknowledged"] = True
    receipt.write_text("\n".join(map(json.dumps, [claim, finish])), encoding="utf-8")
    canonical = tmp_path / "events"
    canonical.mkdir()
    monkeypatch.setattr(events, "DEFAULT_EVENTS_DIR", canonical)
    monkeypatch.delenv("CARDSCANR_LIVE_NAV_ATTEMPTS_DIR", raising=False)
    if case == "not_canonical":
        other = tmp_path / "other"
        other.mkdir()
        monkeypatch.setenv("CARDSCANR_LIVE_NAV_ATTEMPTS_DIR", str(other))
    path = events.event_path(old)
    event = {"market": "AU", "currency": "AUD", "fingerprint": "other" if case == "wrong_fingerprint" else fp,
             "timestamp": (final - timedelta(seconds=5)).isoformat()}
    monkeypatch.setattr(events, "lookup_search_submission_event",
                        lambda aid, expected_price_key_id: {"valid": aid == old and expected_price_key_id == "golduck",
                                                           "event": event})
    if case not in {"no_marker", "sold_no_marker"}:
        path.write_text(json.dumps(event), encoding="utf-8")
    actual = recovery._obscured_submit_prior_card(
        old, incident, cid, "golduck" if case in {"same_key", "sold_same_key"} else "another-card", availability, now=now,
    )
    assert actual == (fp if case in {"valid", "prior_budget_retry", "sold_valid"} else None)
    historical = recovery._obscured_submit_prior_card(
        old, incident, cid, "another-card", availability, now=now, historical_only=True,
    )
    assert historical == (fp if case in {"expired", "sold_expired"} else None)
    if case not in {"no_marker", "sold_no_marker"}:
        assert path.exists()


def test_replacement_still_requires_owner_and_open_budget(reviewed_state, monkeypatch):
    path, review = reviewed_state
    review["replacementFor"] = "native-recovery-" + "a" * 64
    review["browserIdentity"] = {"pid": 1, "sessionId": 1, "targetId": "page", "browserId": "browser"}
    path.write_text(json.dumps(review), encoding="utf-8")
    monkeypatch.setattr(recovery, "_obscured_submit_prior_card", lambda *_a, **_kw: "fixture|en|set|55|golduck")
    monkeypatch.setattr(recovery, "_assert_reviewed_browser", lambda *_: None)
    monkeypatch.setattr(recovery, "_recovery_budget_block", lambda **_scope: "HOURLY_SUBMISSION_CEILING")
    with pytest.raises(RuntimeError, match="OWNER_APPROVAL_REQUIRED"):
        recovery.run_native_recovery(path, "")
    assert recovery.run_native_recovery(path, recovery.APPROVAL)["status"] == "PROBE_DEFERRED_BUDGET"
    assert not (path.parent / "native_recovery_receipts").exists()


def test_replacement_dispatches_once_with_distinct_card_and_retains_provenance(reviewed_state, monkeypatch):
    from cardscanr_market_engine.providers.errors import ProviderError

    path, review = reviewed_state
    old = "native-recovery-" + "f" * 64
    fp = "pokemon|en|sv3pt5|55|golduck|raw|raw|au|aud"
    review["replacementFor"] = old
    review["browserIdentity"] = {"pid": 1, "sessionId": 1, "targetId": "page", "browserId": "browser"}
    path.write_text(json.dumps(review), encoding="utf-8")
    monkeypatch.setattr(recovery, "_obscured_submit_prior_card", lambda *_a, **_kw: fp)
    monkeypatch.setattr(recovery, "_assert_reviewed_browser", lambda *_: None)
    calls = []

    def fake_fetch(key, attempt, **kwargs):
        calls.append((key, attempt, kwargs))
        raise ProviderError("simulated local nonsecurity failure")

    monkeypatch.setattr(recovery, "_fetch", fake_fetch)
    result = recovery.run_native_recovery(path, recovery.APPROVAL)
    assert result["status"] == "PROBE_FAILED_SAFE"
    assert result["attemptId"] != old
    assert calls == [("fixture-key", result["attemptId"], {"different_from": fp})]
    receipts = list((path.parent / "native_recovery_receipts").glob("*.jsonl"))
    assert len(receipts) == 1
    claim, terminal = [json.loads(line) for line in receipts[0].read_text(encoding="utf-8").splitlines()]
    assert claim["replacementFor"] == old and terminal["status"] == "PROBE_FAILED_SAFE"
    with pytest.raises(RuntimeError, match="OWNER_REVIEW_STATE_CHANGED"):
        recovery.run_native_recovery(path, recovery.APPROVAL)
    assert len(calls) == 1


@pytest.mark.parametrize("case", ["normal", "old", "wrong_page", "body_without_sales", "changed", "challenge"])
def test_fresh_recovery_reads_current_sold_document_only(monkeypatch, case):
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav, post_sold_capture_cdp as cdp
    now = datetime.now(timezone.utc)
    page = {"url": "https://www.ebay.com.au/sch/i.html?_nkw=Charmander&LH_Sold=1&LH_Complete=1",
            "title": "Normal auction search", "body": "Sold 10 Nov 2026\nSold 11 Nov 2026", "challengeUi": {}}
    if case == "wrong_page":
        page["url"] = page["url"].replace("LH_Sold=1", "LH_Sold=0")
    if case == "body_without_sales":
        page["body"] = "Sold items\nEnabled"
    if case == "challenge":
        page["title"] = "Security Measure"
        page["challengeUi"] = {"visibleChallengeWidget": True}
    class Socket:
        def __init__(self, *a, **k): pass
        def evaluate(self, expression, **kwargs):
            assert "performance.timeOrigin" in expression
            return {"url": page["url"] if case != "changed" else "changed",
                    "origin": (now-timedelta(minutes=11 if case == "old" else 1)).timestamp()*1000}
        def close(self): pass
    monkeypatch.setattr(nav,"_read",lambda target:(target,page))
    monkeypatch.setattr(nav,"_page_socket",lambda target:(target,"fixture"))
    monkeypatch.setattr(cdp,"DirectCdpSession",Socket)
    monkeypatch.setattr(recovery,"_assert_reviewed_browser",lambda *_:None)
    monkeypatch.setattr(recovery,"_verify_browser",lambda *_:None)
    monkeypatch.setattr(recovery,"_now",lambda:now)
    if case=="normal":
        assert len(recovery.fresh_sold_page_evidence({"targetId":"fixture"},now)["urlSha256"])==64
    else:
        with pytest.raises(RuntimeError):
            recovery.fresh_sold_page_evidence({"targetId":"fixture"},now)


def test_recovery_default_daily_budget_keeps_stricter_operator_limit(monkeypatch, tmp_path):
    from cardscanr_market_engine import continuous_safety
    from cardscanr_market_engine import supabase_env_loader

    monkeypatch.setattr(supabase_env_loader, "load_supabase_env", lambda: None)
    monkeypatch.setattr(continuous_safety, "BUDGET_LEDGER_PATH", tmp_path / "ledger.json")
    monkeypatch.setenv("MAX_LIVE_SUBMISSIONS_PER_HOUR", "20")
    monkeypatch.delenv("MAX_LIVE_SUBMISSIONS_PER_DAY", raising=False)
    budget = recovery._recovery_budget()
    assert budget.max_submissions_per_day == 100
    assert budget.max_submissions_per_hour == 20
    assert continuous_safety.ContinuousSafetyBudget.from_env().max_submissions_per_day == 60
    for configured, expected in [("60", 60), ("300", 100)]:
        monkeypatch.setenv("MAX_LIVE_SUBMISSIONS_PER_DAY", configured)
        assert recovery._recovery_budget().max_submissions_per_day == expected
    monkeypatch.setenv("MAX_LIVE_SUBMISSIONS_PER_DAY", "invalid")
    with pytest.raises(ValueError):
        recovery._recovery_budget()


@pytest.mark.parametrize(("prior", "old_reason", "native_reason"), [
    (99, None, None),
    (105, "DAILY_SUBMISSION_CEILING", None),
    (299, "DAILY_SUBMISSION_CEILING", None),
    (300, "DAILY_SUBMISSION_CEILING", "DAILY_SUBMISSION_CEILING"),
])
def test_expired_au_outage_reserves_within_shared_limit(
    monkeypatch, tmp_path, prior, old_reason, native_reason,
):
    from cardscanr_market_engine import continuous_safety, supabase_env_loader

    monkeypatch.setattr(supabase_env_loader, "load_supabase_env", lambda: None)
    path = tmp_path / "ledger.json"
    monkeypatch.setattr(continuous_safety, "BUDGET_LEDGER_PATH", path)
    monkeypatch.delenv("MAX_LIVE_SUBMISSIONS_PER_DAY", raising=False)
    monkeypatch.setenv("MAX_LIVE_SUBMISSIONS_PER_HOUR", "20")
    now = datetime.now(timezone.utc)
    seed = continuous_safety.ContinuousSafetyBudget()
    for _ in range(prior):
        seed.record_submission(now=now - timedelta(hours=2), market="AU")
    path.write_text(json.dumps(seed.to_payload()), encoding="utf8")

    assert recovery._recovery_budget_block() == old_reason
    assert recovery._recovery_budget_block(expired_transient=True) == native_reason
    # Simulate scheduled worker with one slot reserved inside the native total.
    assert continuous_safety.ContinuousSafetyBudget.from_env().submissions_24h() == prior
    monkeypatch.setenv("MAX_LIVE_SUBMISSIONS_PER_DAY", "299")
    normal = continuous_safety.ContinuousSafetyBudget.from_env()
    assert normal.budget_exhausted() == ("DAILY_SUBMISSION_CEILING" if prior >= 299 else None)
    monkeypatch.delenv("MAX_LIVE_SUBMISSIONS_PER_DAY")
    probe = recovery._recovery_budget(expired_transient=True)
    assert probe.reserve_live_submission(market="AU") == native_reason
    assert probe.submissions_24h() == prior + (native_reason is None)
    if prior == 299:
        assert probe.reserve_live_submission(market="AU") == "DAILY_SUBMISSION_CEILING"


def test_expired_outage_retains_hourly_and_operator_limits(monkeypatch, tmp_path):
    from cardscanr_market_engine import continuous_safety, supabase_env_loader

    monkeypatch.setattr(supabase_env_loader, "load_supabase_env", lambda: None)
    path = tmp_path / "ledger.json"
    monkeypatch.setattr(continuous_safety, "BUDGET_LEDGER_PATH", path)
    monkeypatch.setenv("MAX_LIVE_SUBMISSIONS_PER_DAY", "110")
    monkeypatch.setenv("MAX_LIVE_SUBMISSIONS_PER_HOUR", "1")
    seed = continuous_safety.ContinuousSafetyBudget()
    seed.record_submission(market="AU")
    path.write_text(json.dumps(seed.to_payload()), encoding="utf8")
    probe = recovery._recovery_budget(expired_transient=True)
    assert probe.max_submissions_per_day == 110
    assert probe.reserve_live_submission(market="AU") == "HOURLY_SUBMISSION_CEILING"
