"""Read-only native browser recovery status, independent of marketplace permission."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from .ebay_browser_work_gate import evaluate_ebay_browser_work_gate
from .native_au_pricing_recovery import reviewed_browser_identity, _verify_browser
from .providers.desktop_win32_ebay_nav import (
    _read, _check_page, _require_known_tab_state, _search_form, _origin,
    document_http_status, NativePageResponseError,
)
from urllib.parse import urlsplit


def classify_recovered_interface(page: dict) -> dict:
    """A successful document or Back action does not establish permission to search."""
    status = document_http_status(page)
    navigation = page.get("documentNavigationType")
    navigation = navigation if navigation in {"navigate", "reload", "back_forward", "prerender"} else None
    healthy = False
    reason = "DOCUMENT_UNVERIFIED"
    try:
        _require_known_tab_state(page)
        _check_page(page)
        path = urlsplit(page["url"]).path
        if status == 200 and _origin(page["url"]) and path in {"/", "/sch/i.html"} and _search_form(page):
            healthy = True
            reason = "NORMAL_SEARCH_INTERFACE"
    except NativePageResponseError as exc:
        reason = str(exc)
    except (RuntimeError, ValueError, KeyError, TypeError):
        reason = "DOCUMENT_UNVERIFIED"
    return {
        "documentHttpStatus": status,
        "documentNavigationType": navigation,
        "normalSearchInterface": healthy,
        "backForwardInterfaceRestored": healthy and navigation == "back_forward",
        "interfaceReason": reason,
    }


def inspect_native_browser_recovery() -> dict:
    """Inspect one current dedicated tab. Never navigate, reserve, clear or resume."""
    before = evaluate_ebay_browser_work_gate(market="AU")
    identity = reviewed_browser_identity()
    expires = datetime.now(timezone.utc) + timedelta(minutes=1)
    _verify_browser(identity, expires)
    target, page = _read(identity["targetId"])
    _verify_browser(identity, expires, target)
    interface = classify_recovered_interface(page)
    after = evaluate_ebay_browser_work_gate(market="AU")
    return {
        **interface,
        "market": "AU",
        "ordinaryGateAllowedBefore": bool(before.allowed and before.state_integrity_ok),
        "ordinaryGateAllowedAfter": bool(after.allowed and after.state_integrity_ok),
        "availabilityState": after.availability_state,
        "activeChallengeCount": after.active_challenge_count,
        "readOnly": True,
        "recoveryAuthorized": False,
        "searchSubmitted": False,
        "gateChangedByInspection": False,
        "interpretation": "Interface restoration alone does not prove marketplace permission.",
    }
