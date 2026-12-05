"""Offline response evidence and incident persistence regressions."""
import json
from datetime import datetime, timezone

import pytest

from cardscanr_market_engine.providers.native_response_evidence import (
    CHECKS, observe_response, safe_response_observation,
)
from cardscanr_market_engine.challenge_incident_evidence import build_challenge_incident_evidence
from cardscanr_market_engine.marketplace_ops_state import maybe_record_failure_cooldown
from cardscanr_market_engine.control_plane_incidents import get_incident


def page(status=503, **changes):
    return {"url": "https://www.ebay.com.au/sch/i.html?_nkw=PRIVATE",
            "responseObservation": {"status": status, **dict.fromkeys(CHECKS, True), **changes}}


@pytest.mark.parametrize("status,classification", [
    (500, "SERVER_ERROR_RESPONSE_OBSERVED"), (502, "SERVER_ERROR_RESPONSE_OBSERVED"),
    (503, "SERVER_ERROR_RESPONSE_OBSERVED"), (504, "SERVER_ERROR_RESPONSE_OBSERVED"),
    (401, "ACCESS_OR_RATE_LIMIT_RESPONSE"), (403, "ACCESS_OR_RATE_LIMIT_RESPONSE"),
    (429, "ACCESS_OR_RATE_LIMIT_RESPONSE"), (200, "AMBIGUOUS_ERROR_REVIEW_REQUIRED"),
    (0, "AMBIGUOUS_ERROR_REVIEW_REQUIRED"), (None, "AMBIGUOUS_ERROR_REVIEW_REQUIRED"),
    ("503", "AMBIGUOUS_ERROR_REVIEW_REQUIRED"), (True, "AMBIGUOUS_ERROR_REVIEW_REQUIRED"),
])
def test_status_is_observed_not_authorized(status, classification):
    observation = observe_response(page(status), "TEMPORARY_EBAY_SERVER_FAILURE")
    assert observation["classification"] == classification
    assert observation["automaticResumeAllowed"] is False
    assert safe_response_observation(observation) == observation
    assert "PRIVATE" not in json.dumps(observation)


@pytest.mark.parametrize("check", CHECKS)
def test_ambiguous_document_cannot_qualify(check):
    result = observe_response(page(**{check: False}), "TEMPORARY_EBAY_SERVER_FAILURE")
    assert result["qualifiedObservation"] is False
    assert result["classification"] == "AMBIGUOUS_ERROR_REVIEW_REQUIRED"


@pytest.mark.parametrize("url", ["https://ebay.com.au.evil.invalid/", "http://www.ebay.com.au/", "about:blank", "https://user@www.ebay.com.au/", "https://www.ebay.com.au:444/"])
def test_wrong_origin_is_not_service_evidence(url):
    state = page()
    state["url"] = url
    assert observe_response(state, "TEMPORARY_EBAY_SERVER_FAILURE")["qualifiedObservation"] is False


@pytest.mark.parametrize("code", ["CHALLENGE_REQUIRED", "EBAY_AUTH_REQUIRED"])
def test_access_signal_wins_over_server_status(code):
    result = observe_response(page(), code)
    assert result["classification"] == "ACCESS_REVIEW_REQUIRED"
    assert result["automaticResumeAllowed"] is False


@pytest.mark.parametrize("patch", [{"automaticResumeAllowed": True}, {"qualifiedObservation": False}, {"responseStatus": "503"}, {"rawUrl": "https://private.invalid/"}, {"classification": "HEALTHY"}])
def test_invalid_observation_not_persisted(patch):
    result = observe_response(page(), "TEMPORARY_EBAY_SERVER_FAILURE")
    result.update(patch)
    assert safe_response_observation(result) is None
    evidence = build_challenge_incident_evidence({"desktopNav": {"search": {"responseEvidence": result}}}, category="TRANSIENT_EBAY")
    assert "nativeResponseEvidence" not in evidence
    assert evidence["automaticResumeAllowed"] is False


def test_incident_keeps_response_evidence_without_unlock(tmp_path):
    result = observe_response(page(), "TEMPORARY_EBAY_SERVER_FAILURE")
    diag = {"desktopNav": {"search": {"responseEvidence": result}}}
    state = maybe_record_failure_cooldown(market="AU", message="TEMPORARY_EBAY_SERVER_FAILURE: fixture",
        diagnostics=diag, now=datetime(2026, 12, 6, tzinfo=timezone.utc),
        path=tmp_path/"ops.json", incidents_path=tmp_path/"incidents.json",
        source_attempt_id="fixture")
    incident = get_incident(state.incident_id, path=tmp_path/"incidents.json")
    assert incident["evidence"]["nativeResponseEvidence"] == result
    assert incident["evidence"]["automaticResumeAllowed"] is False
    assert incident["classification"] == "TRANSIENT_EBAY"


def test_exact_failed_document_survives_wait_error(monkeypatch):
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
    state = {**page(), "title": "Error page | eBay", "body": "Something went wrong", "challengeUi": {}}
    monkeypatch.setattr(nav, "_read", lambda target: (target, state))
    with pytest.raises(nav.ObservedMarketplacePageError, match="TEMPORARY_EBAY_SERVER_FAILURE") as error:
        nav._wait("fixture-target", lambda state: False, timeout=1)
    assert error.value.response_evidence["responseStatus"] == 503
    assert error.value.response_evidence["qualifiedObservation"] is True


def test_provider_diagnostics_sanitization_preserves_compact_evidence():
    from cardscanr_market_engine.providers.errors import sanitize_provider_diagnostics
    result = observe_response(page(), "TEMPORARY_EBAY_SERVER_FAILURE")
    sanitized = sanitize_provider_diagnostics({"desktopNav": {"search": {"responseEvidence": result}}})
    evidence = build_challenge_incident_evidence(sanitized, category="TRANSIENT_EBAY")
    assert evidence["nativeResponseEvidence"] == result


def test_real_chrome_local_document_response_observation():
    """Exercise the actual snapshot JS against loopback only, never the pricing profile."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread
    from playwright.sync_api import sync_playwright
    from cardscanr_market_engine.providers.desktop_win32_ebay_nav import _STATE

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            status = {"/service": 503, "/rate": 429}.get(self.path, 200)
            body = b"<html><title>Local fixture</title><body>Fixture response</body></html>"
            self.send_response(status)
            self.send_header("Content-Type", "text/html")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            try:
                tab = browser.new_page()
                for path, expected in (("/service", 503), ("/rate", 429)):
                    response = tab.goto(f"http://127.0.0.1:{server.server_port}{path}", wait_until="load")
                    assert response.status == expected
                    state = tab.evaluate(_STATE)
                    assert state["responseObservation"]["status"] == expected
                    assert all(state["responseObservation"][k] is True for k in CHECKS)
                    # Even a real loopback 503 cannot qualify as an AU observation.
                    assert not observe_response(state, "TEMPORARY_EBAY_SERVER_FAILURE")["qualifiedObservation"]
            finally:
                browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
