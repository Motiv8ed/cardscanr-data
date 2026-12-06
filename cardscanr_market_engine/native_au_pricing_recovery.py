"""One owner-reviewed Windows AU probe after incident reconciliation or verified transient expiry."""
from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, urlsplit

from .control_plane_incidents import INCIDENT_TYPE_TRANSIENT_EBAY, get_incident, incidents_path
from .ebay_availability import (
    begin_probe, record_challenge, record_healthy_browser_check, record_sorry,
    release_probe_local_failure, state_path as availability_path,
)
from .ebay_browser_work_gate import (
    evaluate_ebay_browser_work_gate, evaluate_native_browser_work_gate, native_probe_scope,
)
from .live_navigation_attempt import lookup_search_submission_event
from .marketplace_ops_state import maybe_record_failure_cooldown, parse_utc, state_path as ops_path
from .providers.errors import ProviderError

ROOT = Path(__file__).resolve().parents[1]
APPROVAL = "OWNER_REVIEWED_NORMAL_EBAY_PAGE_SINGLE_PROBE"
REVIEW_OUTCOMES = {
    "owner_reviewed_challenge_resolved_probe_required",
    "manual_challenge_cleared_probe_required",
    "probe_finalize_timeout_safe",
    "cooldown_expired_probe_required",
    "local_runtime_recovery_probe_required",
}


def _sha(path: Path) -> str:
    if not path.is_file() or path.is_symlink() or path.stat().st_size > 2_000_000:
        raise RuntimeError("RECOVERY_STATE_FILE_UNAVAILABLE")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _reviewed_state() -> dict[str, str]:
    return {name: _sha(path) for name, path in (
        ("availability", availability_path()), ("operations", ops_path()), ("incidents", incidents_path()),
    )}


def _release() -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, timeout=5).strip()


def _assert_windows_runtime_idle() -> None:
    from .native_windows_pricing_browser import require_active_console_session

    if os.name != "nt":
        raise RuntimeError("WINDOWS_RECOVERY_REQUIRES_WINDOWS")
    require_active_console_session()
    flag = ROOT / "reports/runtime/owned_daily_full_enable.flag"
    if flag.is_symlink() or not flag.is_file() or flag.read_text().strip().lower() not in {"false", "off", "0"}:
        raise RuntimeError("OWNED_DAILY_NOT_EXPLICITLY_DISABLED")
    power = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    script = r"""
$ErrorActionPreference = 'Stop'
$task = Get-ScheduledTask -TaskName 'CardScanR-LiveEbayPricingRuntime'
$running = @(Get-CimInstance Win32_Process -Filter "Name='python.exe' OR Name='pythonw.exe'" |
    Where-Object CommandLine -match 'workers[/\\](market_price_worker|market_price_scheduler|owned_daily_price_scheduler)\.py')
if ($task.State -ne 'Disabled' -or $running.Count) { exit 2 }
"""
    subprocess.run([str(power), "-NoProfile", "-NonInteractive", "-Command", script],
                   check=True, timeout=12, capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)


def reviewed_browser_identity() -> dict:
    """Collect identity only. The owner separately reviews the page and receipt."""
    from .native_windows_pricing_browser import cdp_json, listener_owner, require_active_console_session, valid_socket
    from .providers.desktop_win32_ebay_nav import _page_socket, _window

    owner = listener_owner()
    if owner is None:
        raise RuntimeError("REVIEWED_NATIVE_BROWSER_NOT_RUNNING")
    session = require_active_console_session()
    _window(owner)
    meta = cdp_json("/json/version")
    socket = meta.get("webSocketDebuggerUrl", "") if isinstance(meta, dict) else ""
    if not isinstance(socket, str) or not valid_socket(socket, "/devtools/browser/"):
        raise RuntimeError("REVIEWED_BROWSER_IDENTITY_UNVERIFIED")
    target, _ = _page_socket()
    if listener_owner() != owner or require_active_console_session() != session:
        raise RuntimeError("REVIEWED_BROWSER_IDENTITY_CHANGED")
    return {"pid": owner, "sessionId": session, "targetId": target,
            "browserId": urlsplit(socket).path.rsplit("/", 1)[-1]}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _verify_browser(expected: dict, expires: datetime, target: str | None = None) -> None:
    if _now() >= expires:
        raise RuntimeError("OWNER_REVIEW_EXPIRED")
    if (target is not None and target != expected.get("targetId")) or reviewed_browser_identity() != expected:
        raise RuntimeError("REVIEWED_BROWSER_IDENTITY_CHANGED")
    if _now() >= expires:
        raise RuntimeError("OWNER_REVIEW_EXPIRED")


def _assert_reviewed_browser(expected: dict, expires: datetime) -> None:
    from .providers.desktop_win32_ebay_nav import _check_page, _read

    _verify_browser(expected, expires)
    target, page = _read(expected["targetId"])
    _check_page(page)
    from .providers.desktop_win32_ebay_nav import _require_known_tab_state
    _require_known_tab_state(page)
    url = urlsplit(page["url"])
    # A restarted dedicated browser can begin at the ordinary AU homepage.
    # Require the signed-in CardScanR greeting and verified normal search form;
    # do not spend a separate search merely to establish review readiness.
    if not url.path.startswith(("/sch/", "/itm/")):
        from .providers.desktop_win32_ebay_nav import _search_form
        if not (url.scheme == "https" and url.netloc == "www.ebay.com.au"
                and url.path == "/" and not url.query and not url.fragment
                and "G'day CardScanR!" in page.get("body", "").splitlines()[:60]
                and _search_form(page)):
            raise RuntimeError("REVIEWED_NORMAL_AU_PAGE_REQUIRED")
    from .providers.desktop_win32_ebay_nav import renderer_ready_for_target
    if not renderer_ready_for_target(target):
        raise RuntimeError("NATIVE_PRICING_RENDERER_NOT_READY")
    _verify_browser(expected, expires, target)


class _NoAdditionalSubmission:
    def budget_exhausted(self):
        return "OWNER_RECOVERY_LIMIT_ONE"


def _recovery_budget(*, expired_transient: bool = False):
    """Use the shared ledger; only a reviewed transient outage gets the native lane."""
    from .continuous_safety import ContinuousSafetyBudget
    from .supabase_env_loader import load_supabase_env

    load_supabase_env()
    budget = ContinuousSafetyBudget.from_env()
    # Keep the conservative limit for challenge, replacement and local fault reviews.
    # Exact expired ordinary eBay incidents can use the existing native AU total;
    # their attempts still count against the same rolling ledger as normal searches.
    ceiling = 100
    if expired_transient:
        policy = json.loads((ROOT / "config/native_au_pricing_budget.json").read_text(encoding="utf8"))
        if policy != {"combinedDailyLimit": 300, "reservedRecoverySlots": 1}:
            raise RuntimeError("INVALID_NATIVE_AU_DAILY_BUDGET_POLICY")
        ceiling = policy["combinedDailyLimit"]
    configured = os.environ.get("MAX_LIVE_SUBMISSIONS_PER_DAY")
    budget.max_submissions_per_day = (
        ceiling if configured is None else min(ceiling, budget.max_submissions_per_day)
    )
    return budget


def _recovery_budget_block(*, expired_transient: bool = False) -> str | None:
    """Inspect the same policy used by locked reservation without using a slot."""
    budget = _recovery_budget(expired_transient=expired_transient)
    return budget.transient_hard_stop() or budget.budget_exhausted()


def _fetch(
    price_key_id: str, attempt_id: str, *, different_from: str | None = None, expired_transient: bool = False,
):
    from .config import MarketEngineConfig, supabase_secret_key_from_env
    from .marketplaces import resolve_marketplace_config
    from .models import ProviderRequest
    from .navigation_runtime_context import NavigationRuntimeContext, apply_context_to_environ
    from .providers.ebay_browser_provider import EbayBrowserSoldCompsProvider
    from .supabase_client import SupabaseMarketEngineClient
    from .supabase_env_loader import load_supabase_env

    os.environ.update(EBAY_BROWSER_NAV_MODE="desktop_win32", EBAY_BROWSER_ENABLED="true",
                      EBAY_BROWSER_MAX_QUERY_ATTEMPTS="1", MARKET_LOOKUP_PROVIDER="ebay_browser")
    if os.getenv("CARDSCANR_PRE_SUBMIT_ONLY") or os.getenv("PRE_SUBMIT_ONLY"):
        raise RuntimeError("RECOVERY_PRE_SUBMIT_ONLY_ARMED")
    load_supabase_env()
    config = MarketEngineConfig.from_env()
    client = SupabaseMarketEngineClient(supabase_url=config.supabase_url,
                                        service_role_key=supabase_secret_key_from_env())
    key = client.get_price_key(price_key_id)
    if key.id != price_key_id or key.market_country.upper() != "AU" or key.currency.upper() != "AUD":
        raise RuntimeError("REVIEWED_AU_PRICE_KEY_REQUIRED")
    if different_from is not None and (
        not isinstance(key.fingerprint, str) or len(key.fingerprint.split("|")) < 5
        or key.fingerprint.casefold().split("|")[4] == different_from.casefold().split("|")[4]
    ):
        raise RuntimeError("RECOVERY_REQUIRES_DIFFERENT_CARD")
    market = resolve_marketplace_config(market_country="AU", currency="AUD", marketplace="ebay")
    request = ProviderRequest(
        price_key=key, market_country="AU", currency="AUD", marketplace=market.marketplace,
        provider_marketplace_id=market.provider_marketplace_id, provider_domain=market.provider_domain,
        search_locale=market.search_locale, display_name=market.display_name, market_config=market,
    )
    apply_context_to_environ(NavigationRuntimeContext(
        current_attempt_id=attempt_id, current_price_key_id=key.id, current_fingerprint=key.fingerprint,
        current_market="AU", current_currency="AUD",
    ))
    budget = _recovery_budget(expired_transient=expired_transient)
    if not evaluate_native_browser_work_gate().allowed:
        raise RuntimeError("RECOVERY_GATE_CHANGED")
    if budget.reserve_live_submission(market="AU"):
        raise RuntimeError("RECOVERY_BUDGET_BLOCKED")
    provider = EbayBrowserSoldCompsProvider()
    provider.bind_live_submission_budget(_NoAdditionalSubmission(), first_slot_pre_reserved=True)
    return provider.fetch_comps(request)


def _safe_navigation_failure(exc: ProviderError) -> dict:
    """Keep only known local stage/error codes, never raw page or account data."""
    diagnostics = exc.diagnostics if isinstance(exc.diagnostics, dict) else {}
    nav = diagnostics.get("desktopNav")
    if not isinstance(nav, dict):
        return {}
    search = nav.get("search")
    if not isinstance(search, dict):
        return {}
    stage = search.get("stage")
    code = search.get("resultCode")
    result = {}
    if isinstance(stage, str) and stage in {
        "initial", "search_form", "submit_preflight", "submit", "results_and_sold_control",
        "sold_click", "sold_result_verification", "complete",
    }:
        result["navigationStage"] = stage
    if isinstance(code, str) and code in {
        "WINDOWS_PRICING_PAGE_NOT_CONFIRMED", "SOLD_CONTROL_CHANGED",
        "NATIVE_PRICING_TAB_HIDDEN", "NATIVE_PRICING_TAB_STATE_UNKNOWN",
        "NATIVE_PRICING_RENDERER_NOT_READY",
        "SOLD_CONTROL_OR_BROWSER_OWNER_UNVERIFIED",
        "Rendered pricing control changed or is obscured",
        "SOLD_STATE_NOT_VERIFIED", "MARKETPLACE_WORK_GATE_BLOCKED", "SOLD_TRACE_ARM_FAILED",
        "CHALLENGE_REQUIRED", "EBAY_AUTH_REQUIRED",
        "TEMPORARY_EBAY_SERVER_FAILURE", "UNEXPECTED_PRICING_ORIGIN", "SOLD_POINT_RECHECK_FAILED",
        "NATIVE_PRICING_WINDOW_UNVERIFIED", "REVIEWED_BROWSER_IDENTITY_CHANGED", "OWNER_REVIEW_EXPIRED",
        "Expected one unchanged dedicated Chrome target",
    } | {f"SOLD_INPUT_{stage}_{reason}" for stage in ("MOVE", "PRESS", "RELEASE", "RECHECK")
         for reason in ("TIMEOUT", "DISCONNECTED", "ERROR")}:
        result["navigationCode"] = code
    from .providers.native_sold_trace import safe_trace
    trace = safe_trace(search.get("soldTrace"))
    if trace:
        result["soldTrace"] = trace
        from .providers.native_sold_trace import recovery_diagnosis
        result["recoveryDiagnosis"] = recovery_diagnosis(trace)
    return result


def _matches_expired_transient_incident(
    incident: dict, incident_id: str, availability: dict, *, now: datetime
) -> bool:
    """Bind a single reviewed probe to the exact SORRY outage that just expired.

    A transient incident remains in the ledger as historical evidence. It must
    not be reclassified, cleared, or used to authorize a different hold.
    """
    if (
        incident.get("incidentId") != incident_id
        or incident.get("market") != "AU"
        or incident.get("incidentType") != INCIDENT_TYPE_TRANSIENT_EBAY
        or incident.get("status") != "active"
        or incident.get("classification") != "TRANSIENT_EBAY"
        or availability.get("state") != "PROBE_REQUIRED"
        or availability.get("lastOutcome") != "cooldown_expired_probe_required"
        or availability.get("lastChallengeIncidentId")
    ):
        return False
    derived = incident.get("derived")
    evidence = incident.get("evidence")
    if not isinstance(derived, dict) or not isinstance(evidence, dict):
        return False
    reference = availability.get("lastFailureReference")
    if (
        not isinstance(reference, str)
        or not reference.startswith("TEMPORARY_EBAY_SERVER_FAILURE:")
        or derived.get("availabilityFailureReference") != reference
        or derived.get("marketplaceCooldownIncidentId") != incident_id
        or derived.get("marketplaceCooldownReason") != "TRANSIENT_EBAY"
        or evidence.get("failureCategory") != "TRANSIENT_EBAY"
        or evidence.get("providerReportedChallenge") is not False
        or evidence.get("automaticResumeAllowed") is not False
    ):
        return False
    try:
        recorded = parse_utc(incident.get("recordedAt"))
        derived_recorded = parse_utc(derived.get("marketplaceCooldownRecordedAt"))
        last_sorry = parse_utc(availability.get("lastSorryAt"))
        cooldown_until = parse_utc(derived.get("marketplaceCooldownUntil"))
        probe_at = parse_utc(availability.get("nextProbeAt"))
    except (TypeError, ValueError):
        return False
    return bool(
        recorded and recorded == derived_recorded == last_sorry
        and cooldown_until and probe_at and recorded < cooldown_until <= probe_at <= now
    )


def _matches_unsubmitted_budget_retry(
    prior: object, incident: dict, incident_id: str, price_key: str, availability: dict, *, now: datetime,
) -> bool:
    """A fresh review may retry an expired outage only after a proven local budget stop."""
    from .continuous_safety import ContinuousSafetyBudget
    from .live_navigation_attempt import DEFAULT_EVENTS_DIR, event_path, lookup_search_submission_event
    from .navigation_runtime_context import DEFAULT_CONTEXT_PATH
    from .supabase_env_loader import load_supabase_env

    if (
        not isinstance(prior, str)
        or not re.fullmatch(r"native-recovery-[0-9a-f]{64}", prior)
        or availability.get("lastOutcome") != "probe_finalize_timeout_safe"
        or availability.get("probeInFlight") is not False
        or availability.get("confirmedHealthy") is not False
        or availability.get("recoveryHealthCount") != 0
    ):
        return False
    if not _matches_expired_transient_incident(
        incident, incident_id, {**availability, "lastOutcome": "cooldown_expired_probe_required"}, now=now,
    ):
        return False
    try:
        prior_receipt = availability_path().parent / "native_recovery_receipts" / (
            prior.removeprefix("native-recovery-") + ".jsonl"
        )
        _sha(prior_receipt)
        _sha(DEFAULT_CONTEXT_PATH)
        events = [json.loads(line) for line in prior_receipt.read_text(encoding="utf-8").splitlines()]
        # Exact legacy receipt shape: a retry receipt has its own retryOf and cannot chain.
        if events != [
            {"attemptId": prior, "incidentId": incident_id, "status": status}
            for status in ("CLAIMED", "PROBE_FAILED_SAFE")
        ]:
            return False
        context = json.loads(DEFAULT_CONTEXT_PATH.read_text(encoding="utf-8"))
        if (
            context.get("currentAttemptId") != prior or context.get("currentPriceKeyId") != price_key
            or context.get("currentMarket") != "AU" or context.get("currentCurrency") != "AUD"
            or context.get("currentQuery") is not None or context.get("preSubmitOnly") is not False
        ):
            return False
        saved = parse_utc(context.get("recordedAtUtc"))
        finalized = parse_utc(availability.get("nextProbeAt"))
        if not saved or not finalized or not saved <= finalized <= now:
            return False
        if finalized - saved > timedelta(seconds=30) or now - finalized > timedelta(hours=4):
            return False
        submission_path = event_path(prior)
        if (
            submission_path.parent != DEFAULT_EVENTS_DIR.resolve()
            or submission_path.is_symlink() or submission_path.exists()
            or any(submission_path.parent.glob(submission_path.name + ".tmp.*"))
        ):
            return False
        if lookup_search_submission_event(prior).get("rejectionReasons") != ["event_file_missing"]:
            return False
        load_supabase_env()
        budget = ContinuousSafetyBudget.from_env()
        if not budget.ledger_initialized or budget.fail_closed:
            return False
        # Use retained budget timestamps from the prior failure, not current quota.
        # Reserving a new submission during that run would leave a timestamp here.
        if any(t >= saved for t in budget.submissions):
            return False
        daily = sum(finalized - timedelta(days=1) <= t < saved for t in budget.submissions)
        hourly = sum(finalized - timedelta(hours=1) <= t < saved for t in budget.submissions)
        return daily >= budget.max_submissions_per_day or hourly >= budget.max_submissions_per_hour
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return False


def _verified_local_sold_stop(terminal: dict, *, prior: str, incident_id: str) -> bool:
    """Only complete, recorded no-delivery evidence qualifies as a local UI stop.

    An acknowledgement is not proof of delivery. Reject partial traces, any
    document request, any observed pointer/click, marketplace response errors,
    and every other failure class. This predicate grants no marketplace access.
    """
    from .providers.native_sold_trace import COUNTERS, FLAGS, safe_trace, recovery_diagnosis

    if not isinstance(terminal, dict):
        return False
    trace = terminal.get("soldTrace")
    if terminal != {
        "attemptId": prior, "incidentId": incident_id, "status": "PROBE_FAILED_SAFE",
        "navigationStage": "sold_result_verification",
        "navigationCode": "WINDOWS_PRICING_PAGE_NOT_CONFIRMED",
        "soldTrace": trace, "recoveryDiagnosis": "LOCAL_INPUT_DELIVERY_UNCONFIRMED",
    } or not isinstance(trace, dict):
        return False
    if set(trace) != set(COUNTERS) | set(FLAGS) or safe_trace(trace) != trace:
        return False
    if any(type(trace[k]) is not int for k in COUNTERS) or any(type(trace[k]) is not bool for k in FLAGS):
        return False
    if (trace["traceReady"] is not True or any(trace[k] for k in FLAGS if k != "traceReady")
            or trace["pressAcknowledged"] != 1 or trace["releaseAcknowledged"] != 1
            or trace["polls"] < 3):
        return False
    if any(trace[k] != 0 for k in COUNTERS
           if k not in {"pressAcknowledged", "releaseAcknowledged", "polls"}):
        return False
    return recovery_diagnosis(trace) == "LOCAL_INPUT_DELIVERY_UNCONFIRMED"


def _obscured_submit_prior_card(
    prior: object, incident: dict, incident_id: str, price_key: str, availability: dict, *, now: datetime,
    historical_only: bool = False,
) -> str | None:
    # A marked attempt is never replayable. Owner review may pick one different
    # card to test a repaired local UI during the same, already-expired outage.
    from .live_navigation_attempt import DEFAULT_EVENTS_DIR, event_path, lookup_search_submission_event
    from .navigation_runtime_context import DEFAULT_CONTEXT_PATH

    if (
        not isinstance(prior, str) or not re.fullmatch(r"native-recovery-[0-9a-f]{64}", prior)
        or availability.get("lastOutcome") != "probe_finalize_timeout_safe"
        or availability.get("probeInFlight") is not False
        or availability.get("confirmedHealthy") is not False
        or availability.get("recoveryHealthCount") != 0
        or not _matches_expired_transient_incident(
            incident, incident_id, {**availability, "lastOutcome": "cooldown_expired_probe_required"}, now=now
        )
    ):
        return None
    try:
        receipt = availability_path().parent / "native_recovery_receipts" / (
            prior.removeprefix("native-recovery-") + ".jsonl"
        )
        _sha(receipt)
        _sha(DEFAULT_CONTEXT_PATH)
        rows = [json.loads(line) for line in receipt.read_text(encoding="utf-8").splitlines()]
        claim = {"attemptId": prior, "incidentId": incident_id, "status": "CLAIMED"}
        if len(rows) != 2 or not isinstance(rows[0], dict):
            return None
        # Permit a historical unsubmitted-budget retry to be the blocked test,
        # but no second replacement, and no unrelated challenge or local error.
        if "retryOf" in rows[0]:
            old = rows[0]["retryOf"]
            if not isinstance(old, str) or old == prior or not re.fullmatch(r"native-recovery-[0-9a-f]{64}", old):
                return None
            claim["retryOf"] = old
        if rows[0] != claim:
            return None
        if rows[1] != {
            "attemptId": prior, "incidentId": incident_id, "status": "PROBE_FAILED_SAFE",
            "navigationStage": "submit", "navigationCode": "Rendered pricing control changed or is obscured",
        } and not _verified_local_sold_stop(rows[1], prior=prior, incident_id=incident_id):
            return None
        context = json.loads(DEFAULT_CONTEXT_PATH.read_text(encoding="utf-8"))
        old_key = context.get("currentPriceKeyId")
        if (
            context.get("currentAttemptId") != prior or context.get("currentMarket") != "AU"
            or context.get("currentCurrency") != "AUD" or context.get("preSubmitOnly") is not False
            or not isinstance(old_key, str) or not old_key or old_key == price_key
        ):
            return None
        marker_path = event_path(prior)
        if marker_path.parent != DEFAULT_EVENTS_DIR.resolve() or marker_path.is_symlink():
            return None
        _sha(marker_path)
        marker = lookup_search_submission_event(prior, expected_price_key_id=old_key)
        event = marker.get("event") or {}
        fingerprint = event.get("fingerprint")
        if (
            not marker.get("valid") or event.get("market") != "AU" or event.get("currency") != "AUD"
            or not isinstance(fingerprint, str) or len(fingerprint.split("|")) < 5
            or fingerprint != context.get("currentFingerprint")
        ):
            return None
        started = parse_utc(context.get("recordedAtUtc"))
        marked = parse_utc(event.get("timestamp"))
        finalized = parse_utc(availability.get("nextProbeAt"))
        if (
            not started or not marked or not finalized or not started <= marked <= finalized <= now
            or finalized - started > timedelta(minutes=3)
        ):
            return None
        age = now - finalized
        if historical_only:
            # This record only prevents replay; it is not proof of present access.
            if not timedelta(hours=4) < age <= timedelta(hours=24):
                return None
        elif age > timedelta(hours=4):
            return None
        return fingerprint
    except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
        return None


def fresh_sold_page_evidence(expected: dict, expires: datetime) -> dict:
    """Read-only evidence for a newly navigated normal AU sold page, not a recovery lookup."""
    from .providers.desktop_win32_ebay_nav import _check_page, _page_socket, _read
    from .providers.ebay_browser_provider import verify_sold_result_state
    from .providers.post_sold_capture_cdp import DirectCdpSession

    _assert_reviewed_browser(expected, expires)
    target, page = _read(expected["targetId"])
    _check_page(page)
    url = urlsplit(page["url"])
    q = parse_qs(url.query)
    if not (url.scheme == "https" and url.netloc == "www.ebay.com.au" and url.path.startswith("/sch/")
            and q.get("LH_Sold") == ["1"] and q.get("LH_Complete") == ["1"]
            and len(q.get("_nkw", [])) == 1):
        raise RuntimeError("FRESH_AU_SOLD_PAGE_REQUIRED")
    sold = verify_sold_result_state(url=page["url"], title=page["title"], body_text=page["body"])
    if not sold.get("SOLD_STATE_VERIFIED") or sold.get("soldDateLines", 0) < 2:
        raise RuntimeError("FRESH_AU_SOLD_EVIDENCE_REQUIRED")
    _, socket = _page_socket(target)
    session = DirectCdpSession(socket, timeout=4, suppress_origin=True)
    try:
        doc = session.evaluate("({url:location.href, origin:performance.timeOrigin})", timeout=4)
    finally:
        session.close()
    origin = doc.get("origin") if isinstance(doc, dict) else None
    if (not isinstance(origin, (int, float)) or isinstance(origin, bool)
            or doc.get("url") != page["url"] or not 0 <= _now().timestamp()*1000-origin <= 600_000):
        raise RuntimeError("FRESH_AU_SOLD_PAGE_EXPIRED_OR_CHANGED")
    _verify_browser(expected, expires, target)
    return {"urlSha256": hashlib.sha256(page["url"].encode()).hexdigest(), "documentTimeOrigin": origin}


def _reviewed_transient_error_page(expected: dict, expires: datetime) -> bool:
    """Read only: distinguish a specific SORRY error from access restrictions."""
    from .providers.desktop_win32_ebay_nav import _read, _require_known_tab_state, _origin, document_http_status
    from .providers.ebay_browser_provider import classify_browser_page_state
    from .marketplace_gate_url import is_marketplace_gate_page

    _verify_browser(expected, expires)
    target, page = _read(expected["targetId"])
    _verify_browser(expected, expires, target)
    _require_known_tab_state(page)
    classification = classify_browser_page_state(
        url=page["url"], title=page["title"], body_text=page["body"],
        challenge_ui=page["challengeUi"],
    )
    if (not _origin(page["url"])
            or is_marketplace_gate_page(page["url"], title=page["title"], body=page["body"])
            or classification.get("activeChallengeEvidence")
            or classification["outcome"] in {"authentication_required", "challenge_detected",
                                              "access_blocked", "ambiguous_security_state"}):
        raise RuntimeError("TRANSIENT_BACK_UNSAFE_PAGE")
    http = document_http_status(page)
    if http in {401, 403, 429} or (http is not None and 400 <= http < 500):
        raise RuntimeError("TRANSIENT_BACK_UNSAFE_HTTP_STATUS")
    if classification["outcome"] == "provider_unavailable":
        if http is None or not 500 <= http <= 599:
            raise RuntimeError("TRANSIENT_BACK_SERVER_STATUS_UNVERIFIED")
        if classification.get("reason") != "ebay_sorry_error_page":
            raise RuntimeError("TRANSIENT_BACK_NOT_SORRY_PAGE")
        return True
    return False


def _back_once_from_reviewed_transient_error(expected: dict, expires: datetime) -> None:
    """One browser history step, only inside the already claimed recovery probe.

    Never refresh, retry a search, dismiss a restriction or change browser identity.
    """
    from .providers.desktop_win32_ebay_nav import _page_socket, _origin
    from .providers.post_sold_capture_cdp import DirectCdpSession
    from .marketplace_gate_url import is_marketplace_gate_page

    if not evaluate_native_browser_work_gate().allowed:
        raise RuntimeError("RECOVERY_GATE_CHANGED")
    if not _reviewed_transient_error_page(expected, expires):
        # The owner may already have gone Back. No redundant navigation.
        _assert_reviewed_browser(expected, expires)
        return
    target, socket = _page_socket(expected["targetId"])
    session = DirectCdpSession(socket, timeout=6, suppress_origin=True)
    try:
        history = session.call("Page.getNavigationHistory", {}, timeout=6)
        index = history.get("currentIndex")
        entries = history.get("entries")
        if type(index) is not int or not isinstance(entries, list) or not 0 < index < len(entries):
            raise RuntimeError("TRANSIENT_BACK_NO_PRIOR_PAGE")
        prior = entries[index - 1]
        current = entries[index]
        if not isinstance(prior, dict) or not isinstance(current, dict):
            raise RuntimeError("TRANSIENT_BACK_HISTORY_INVALID")
        url = prior.get("url")
        if (not isinstance(url, str) or not _origin(url)
                or is_marketplace_gate_page(url, title=str(prior.get("title") or ""))
                or urlsplit(url).path not in {"/", "/sch/i.html"}
                or type(prior.get("id")) is not int):
            raise RuntimeError("TRANSIENT_BACK_PRIOR_PAGE_UNSAFE")
        # Read again immediately before the sole navigation. A normal page,
        # changed target, challenge or gate change must not receive a Back.
        if not _reviewed_transient_error_page(expected, expires):
            raise RuntimeError("TRANSIENT_BACK_PAGE_CHANGED")
        again = session.call("Page.getNavigationHistory", {}, timeout=6)
        if again != history or not evaluate_native_browser_work_gate().allowed:
            raise RuntimeError("TRANSIENT_BACK_HISTORY_OR_GATE_CHANGED")
        _verify_browser(expected, expires, target)
        session.call("Page.navigateToHistoryEntry", {"entryId": prior["id"]}, timeout=6)
    finally:
        session.close()

    # Poll the same target for a bounded period. Any access/security condition
    # is terminal; never navigate a second time.
    import time
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if not evaluate_native_browser_work_gate().allowed:
            raise RuntimeError("RECOVERY_GATE_CHANGED")
        if not _reviewed_transient_error_page(expected, expires):
            _assert_reviewed_browser(expected, expires)
            return
        time.sleep(0.5)
    raise RuntimeError("TRANSIENT_BACK_PAGE_NOT_RECOVERED")


def run_native_recovery(review_file: Path | None, approval: str) -> dict:
    if approval != APPROVAL or review_file is None:
        raise RuntimeError("OWNER_APPROVAL_REQUIRED")
    _assert_windows_runtime_idle()
    _sha(review_file)
    review = json.loads(review_file.read_text(encoding="utf-8"))
    if not isinstance(review, dict):
        raise RuntimeError("OWNER_REVIEW_INVALID_OR_EXPIRED")
    expires = parse_utc(review.get("expiresAtUtc"))
    now = _now()
    price_key = review.get("priceKeyId")
    incident_id = review.get("incidentId")
    retry_of = review.get("retryOf")
    replacement_for = review.get("replacementFor")
    fresh_sold = review.get("freshSoldPage")
    if fresh_sold is not None and replacement_for is None:
        raise RuntimeError("FRESH_SOLD_WITHOUT_HISTORICAL_ATTEMPT")
    if (review.get("schema") != "cardscanr-owner-native-au-probe-v1"
            or review.get("release") != _release()
            or not expires or not now < expires <= now + timedelta(minutes=30)
            or not isinstance(incident_id, str) or not incident_id
            or not isinstance(price_key, str) or not price_key):
        raise RuntimeError("OWNER_REVIEW_INVALID_OR_EXPIRED")
    reviewed = _reviewed_state()
    if review.get("stateSha256") != reviewed:
        raise RuntimeError("OWNER_REVIEW_STATE_CHANGED")
    from .native_local_fault_hold import hold_digest, archive_verified_hold
    local_hold_path = ROOT / "reports/runtime/native_pricing_local_fault_hold.json"
    local_digest = hold_digest(local_hold_path)
    if review.get("localHoldSha256") != local_digest:
        raise RuntimeError("OWNER_REVIEW_LOCAL_HOLD_CHANGED")
    gate = evaluate_ebay_browser_work_gate(market="AU", for_probe=True)
    availability = gate.availability or {}
    # Local-only faults are not challenge incidents. The explicit receipt binds
    # the existing hold; it cannot authorize a challenge/cooldown bypass.
    local_only = (availability.get("lastOutcome") == "local_runtime_recovery_probe_required"
                  and local_digest is not None and incident_id == "local-runtime-hold")
    incident = get_incident(incident_id) or {}
    different_from = None
    if replacement_for is not None:
        if retry_of is not None or local_digest is not None:
            raise RuntimeError("REVIEWED_REPLACEMENT_CONFLICT")
        different_from = _obscured_submit_prior_card(
            replacement_for, incident, incident_id, price_key, availability, now=now,
            historical_only=fresh_sold is not None,
        )
        if different_from is None:
            raise RuntimeError("REVIEWED_REPLACEMENT_NOT_PROVEN")
    if retry_of is not None and not (
        local_digest is None
        and _matches_unsubmitted_budget_retry(retry_of, incident, incident_id, price_key, availability, now=now)
    ):
        raise RuntimeError("REVIEWED_RETRY_NOT_PROVEN_UNSUBMITTED")
    expired_transient = False
    if not local_only:
        reconciled_challenge = (
            incident.get("market") == "AU" and incident.get("incidentType") == "CHALLENGE"
            and incident.get("status") in {"resolved", "invalidated"}
        )
        expired_transient = (
            local_digest is None
            and _matches_expired_transient_incident(incident, incident_id, availability, now=now)
        )
        if not reconciled_challenge and not expired_transient and retry_of is None and different_from is None:
            raise RuntimeError("REVIEWED_INCIDENT_NOT_RECONCILED")
    if (not gate.allowed or gate.availability_state != "PROBE_REQUIRED" or gate.probe_in_flight
            or availability.get("lastOutcome") not in REVIEW_OUTCOMES):
        raise RuntimeError("RECOVERY_GATE_NOT_OPEN")
    browser = review.get("browserIdentity")
    if not isinstance(browser, dict) or set(browser) != {"pid", "sessionId", "targetId", "browserId"}:
        raise RuntimeError("OWNER_REVIEW_BROWSER_IDENTITY_REQUIRED")
    back_requested = review.get("backOnTransientError", False)
    if type(back_requested) is not bool:
        raise RuntimeError("TRANSIENT_BACK_REVIEW_INVALID")
    if back_requested and (not expired_transient or retry_of is not None
                           or replacement_for is not None or fresh_sold is not None):
        raise RuntimeError("TRANSIENT_BACK_REQUIRES_EXACT_EXPIRED_OUTAGE")
    if back_requested:
        recorded_http = (incident.get("evidence") or {}).get("documentHttpStatus")
        if type(recorded_http) is not int or not 500 <= recorded_http <= 599:
            raise RuntimeError("TRANSIENT_BACK_INCIDENT_HTTP_STATUS_UNVERIFIED")
    needs_back = back_requested and _reviewed_transient_error_page(browser, expires)
    if not needs_back:
        _assert_reviewed_browser(browser, expires)
    if fresh_sold is not None and fresh_sold_page_evidence(browser, expires) != fresh_sold:
        raise RuntimeError("FRESH_AU_SOLD_PAGE_EXPIRED_OR_CHANGED")
    if _reviewed_state() != reviewed or hold_digest(local_hold_path) != local_digest:
        raise RuntimeError("OWNER_REVIEW_STATE_CHANGED")

    # An expected budget wait must not consume review evidence or change the gate.
    # The existing atomic reservation still controls concurrent admission in _fetch.
    # Historical replacements are not fresh reviews of this expired outage.
    use_native_recovery_lane = expired_transient and replacement_for is None
    budget_block = _recovery_budget_block(expired_transient=use_native_recovery_lane)
    if budget_block:
        return {"status": "PROBE_DEFERRED_BUDGET", "reason": budget_block}
    if _reviewed_state() != reviewed or hold_digest(local_hold_path) != local_digest:
        raise RuntimeError("OWNER_REVIEW_STATE_CHANGED")

    if retry_of is not None and not _matches_unsubmitted_budget_retry(
        retry_of, incident, incident_id, price_key, availability, now=_now(),
    ):
        raise RuntimeError("REVIEWED_RETRY_NOT_PROVEN_UNSUBMITTED")

    if replacement_for is not None and _obscured_submit_prior_card(
        replacement_for, incident, incident_id, price_key, availability, now=_now(),
        historical_only=fresh_sold is not None,
    ) != different_from:
        raise RuntimeError("REVIEWED_REPLACEMENT_NOT_PROVEN")

    # Claim one immutable receipt for this reviewed state before changing the gate.
    identity = hashlib.sha256(json.dumps(reviewed, sort_keys=True).encode()).hexdigest()
    receipt_dir = availability_path().parent / "native_recovery_receipts"
    receipt_dir.mkdir(exist_ok=True)
    receipt = receipt_dir / (identity + ".jsonl")
    attempt_id = "native-recovery-" + identity
    try:
        stream = receipt.open("x", encoding="utf-8")
    except FileExistsError:
        raise RuntimeError("OWNER_REVIEW_ALREADY_CONSUMED") from None
    with stream:
        def write(status, details=None):
            stream.write(json.dumps({"status": status, "attemptId": attempt_id, "incidentId": incident_id, **(details or {})}) + "\n")
            stream.flush()
            os.fsync(stream.fileno())

        provenance = {"retryOf": retry_of} if retry_of is not None else None
        if replacement_for is not None:
            provenance = {"replacementFor": replacement_for}
            if fresh_sold is not None:
                provenance["freshSoldPageVerified"] = True
        write("CLAIMED", provenance)
        started = begin_probe(market="AU", expected_updated_at=availability["updatedAtUtc"]).to_dict()["updatedAtUtc"]
        from .providers.desktop_win32_ebay_nav import recovery_browser_scope

        failure_details = {}
        with native_probe_scope(started), recovery_browser_scope(
            lambda target: _verify_browser(browser, expires, target),
        ):
            try:
                if not evaluate_native_browser_work_gate().allowed:
                    raise RuntimeError("RECOVERY_GATE_CHANGED")
                if needs_back:
                    write("TRANSIENT_BACK_STARTED")
                    _back_once_from_reviewed_transient_error(browser, expires)
                    write("TRANSIENT_BACK_VERIFIED")
                if different_from is None:
                    result = (_fetch(price_key, attempt_id, expired_transient=True)
                              if use_native_recovery_lane else _fetch(price_key, attempt_id))
                else:
                    result = _fetch(price_key, attempt_id, different_from=different_from)
                meta = result.raw_metadata
                capture = meta.get("currentJobCapture") or {}
                valid = lookup_search_submission_event(attempt_id, expected_price_key_id=price_key)
                if (not valid["valid"] or valid["event"].get("priceKeyId") != price_key
                        or meta.get("postSoldCapturePhase") != "POST_SOLD_CAPTURE_READY"
                        or capture.get("attemptId") != attempt_id or capture.get("priceKeyId") != price_key
                        or not evaluate_native_browser_work_gate().allowed):
                    raise RuntimeError("RECOVERY_EVIDENCE_UNVERIFIED")
                _verify_browser(browser, expires)
                record_healthy_browser_check(market="AU", from_probe=True, probe_started_at=started)
                status = "PROBE_HEALTHY_STREAK_PENDING"
            except ProviderError as exc:
                failure_details = _safe_navigation_failure(exc)
                from .owned_daily_outcomes import classify_exception_outcome

                if not evaluate_native_browser_work_gate().allowed:
                    write("PROBE_GATE_CHANGED")
                    raise RuntimeError("RECOVERY_GATE_CHANGED") from None
                outcome = classify_exception_outcome(exc, diagnostics=exc.diagnostics)
                if outcome in {"CHALLENGE_REQUIRED", "EBAY_CHALLENGE_REQUIRED", "EBAY_AUTH_REQUIRED", "EBAY_ACCESS_DENIED_403"}:
                    hold = maybe_record_failure_cooldown(market="AU", message=str(exc), diagnostics=exc.diagnostics,
                                                         source_attempt_id=attempt_id)
                    record_challenge(market="AU", probe_started_at=started,
                                     incident_id=hold.incident_id if hold is not None else None)
                    status = "PROBE_CHALLENGE"
                elif outcome in {"TEMPORARY_EBAY_SERVER_FAILURE", "EBAY_RATE_LIMITED"}:
                    maybe_record_failure_cooldown(market="AU", message=str(exc), diagnostics=exc.diagnostics,
                                                         source_attempt_id=attempt_id)
                    record_sorry(market="AU", from_probe=True, probe_started_at=started)
                    status = "PROBE_COOLDOWN"
                else:
                    release_probe_local_failure(market="AU", probe_started_at=started)
                    status = "PROBE_FAILED_SAFE"
            except Exception:
                try:
                    release_probe_local_failure(market="AU", probe_started_at=started)
                    status = "PROBE_FAILED_SAFE"
                except RuntimeError:
                    status = "PROBE_OWNERSHIP_LOST"
        write(status, failure_details)
    if status == "PROBE_HEALTHY_STREAK_PENDING" and local_digest is not None:
        # No worker or task may race the hold release. Keep the hold if any
        # marketplace restriction appeared after the successful capture.
        _assert_windows_runtime_idle()
        if not evaluate_ebay_browser_work_gate(market="AU").allowed:
            raise RuntimeError("LOCAL_HOLD_RECOVERY_GATE_CHANGED")
        _verify_browser(browser, expires)
        archive_verified_hold(local_hold_path, expected_digest=local_digest, attempt_id=attempt_id)
        failure_details["localHoldArchived"] = True
    return {"status": status, "attemptId": attempt_id, **failure_details}
