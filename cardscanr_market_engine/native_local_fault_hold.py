"""Persistent native Windows local-fault circuit; never grants marketplace access.

A timed-out input has uncertain delivery. Never replay it or let the queue
consume more cards. This hold has no automatic expiry or restart reset.
"""
from __future__ import annotations
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path

LOCAL_CODES = frozenset({"SEARCH_ATTEMPT_MISSING_OR_ALREADY_CONSUMED", "WINDOWS_SEARCH_ATTEMPT_ALREADY_CONSUMED",
    "SOLD_POINT_RECHECK_FAILED", "SOLD_CONTROL_CHANGED", "SOLD_CONTROL_OR_BROWSER_OWNER_UNVERIFIED",
    "NATIVE_PRICING_WINDOW_UNVERIFIED", "NATIVE_PRICING_TAB_STATE_UNKNOWN", "NATIVE_PRICING_BROWSER_NOT_READY",
    "NATIVE_PRICING_BROWSER_OWNER_CHANGED", "WINDOWS_PRICING_PAGE_NOT_CONFIRMED",
    "NATIVE_PRICING_RENDERER_NOT_READY",
    "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE", "PRECLAIM_MARKETPLACE_PAGE_UNVERIFIED"} |
    {f"SOLD_INPUT_{stage}_{kind}" for stage in ("MOVE", "PRESS", "RELEASE", "RECHECK") for kind in ("TIMEOUT", "DISCONNECTED", "ERROR")})



# These are observed before claiming a job or sending browser input. A bounded
# read-only readiness recheck is safe; uncertain delivery and marketplace page
# failures are deliberately excluded.
PRECLAIM_READ_ONLY_RETRY_CODES = frozenset({
    "NATIVE_PRICING_BROWSER_NOT_READY",
    "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE",
})

class PreclaimReadinessRetry:
    """Two bounded read-only rechecks; no navigation or hold removal."""
    def __init__(self) -> None:
        self._rechecks = 0

    def next_delay(self, reason: str | None) -> int | None:
        if reason is None:
            self._rechecks = 0
            return None
        if reason not in PRECLAIM_READ_ONLY_RETRY_CODES or self._rechecks >= 2:
            return None
        self._rechecks += 1
        return 15 * self._rechecks


def local_fault_code(row: dict) -> str | None:
    if row.get("status") != "failed":
        return None
    provider=row.get("providerDiagnostics") or {}
    nested=provider.get("diagnostics") or {} if isinstance(provider,dict) else {}
    if not isinstance(nested,dict):nested={}
    nav=row.get("desktopNav") or nested.get("desktopNav") or {}
    if not isinstance(nav,dict):nav={}
    search=nav.get("search") or {}
    if not isinstance(search,dict):search={}
    code=search.get("resultCode") or nav.get("error")
    if isinstance(code,str) and code in LOCAL_CODES:return code
    error=str(row.get("error") or "")
    for code in sorted(LOCAL_CODES):
        if error==code or error=="Desktop sold navigation failed: "+code:return code
    return None


def read_hold(path: Path) -> str | None:
    try:
        with path.open(encoding="utf-8") as stream: record=json.load(stream)
    except FileNotFoundError:return None
    except (OSError,ValueError):return "LOCAL_HOLD_STATE_UNREADABLE"
    code=record.get("reason") if isinstance(record,dict) else None
    return code if isinstance(code,str) and code in LOCAL_CODES else "LOCAL_HOLD_STATE_INVALID"


def persist_hold(path: Path, code: str) -> None:
    if code not in LOCAL_CODES:raise ValueError("INVALID_LOCAL_FAULT_CODE")
    path.parent.mkdir(parents=True,exist_ok=True)
    # Exclusive creation: do not replace or silently clear a prior hold.
    try:
        with path.open("x",encoding="utf-8") as stream:
            json.dump({"reason":code,"createdAtUtc":datetime.now(timezone.utc).isoformat(),"requiresReviewedRecovery":True},stream)
            stream.flush();os.fsync(stream.fileno())
    except FileExistsError:pass


def preclaim_readiness() -> str | None:
    """Read existing dedicated browser only. No launch, input, focus or navigation."""
    from .native_windows_pricing_browser import listener_owner, require_active_console_session, browser_lock
    from .providers.desktop_win32_ebay_nav import _window, _read, _check_page, _require_known_tab_state, renderer_ready_for_target
    try:
        with browser_lock():
            require_active_console_session()
            pid=listener_owner()
            if pid is None:return "NATIVE_PRICING_BROWSER_NOT_READY"
            _window(pid)
            target,page=_read()
            _require_known_tab_state(page)
            if listener_owner()!=pid:return "NATIVE_PRICING_BROWSER_OWNER_CHANGED"
            try:
                _check_page(page,allow_blank=True)
            except Exception:
                # Do not reload, navigate away from or reinterpret an access restriction.
                return "PRECLAIM_MARKETPLACE_PAGE_UNVERIFIED"
            if not renderer_ready_for_target(target):
                return "NATIVE_PRICING_RENDERER_NOT_READY"
            if listener_owner()!=pid:return "NATIVE_PRICING_BROWSER_OWNER_CHANGED"
    except Exception:
        return "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE"
    return None


def hold_digest(path: Path) -> str | None:
    """Bind recovery to the exact persistent hold, never an unreadable record."""
    code = read_hold(path)
    if code is None:
        return None
    if code not in LOCAL_CODES:
        raise RuntimeError("LOCAL_HOLD_REVIEW_REQUIRED")
    return hashlib.sha256(path.read_bytes()).hexdigest()


def archive_verified_hold(path: Path, *, expected_digest: str, attempt_id: str) -> None:
    """Called only by the successful owner-reviewed recovery transaction.

    The worker must be quiescent. Archive (do not discard) the original hold.
    An unexpected replacement or existing archive must leave pricing held.
    """
    if not attempt_id or not attempt_id.startswith("native-recovery-"):
        raise RuntimeError("LOCAL_HOLD_RECOVERY_ATTEMPT_INVALID")
    if hold_digest(path) != expected_digest:
        raise RuntimeError("LOCAL_HOLD_CHANGED_DURING_RECOVERY")
    archive = path.with_name(path.stem + ".recovered-" + attempt_id + ".json")
    if archive.exists():
        raise RuntimeError("LOCAL_HOLD_RECOVERY_ARCHIVE_EXISTS")
    # Windows rename refuses an existing destination. No replacement of history.
    path.rename(archive)
