"""Bounded local-only retries before a pricing job can be claimed.

Never recover an active marketplace hold, replay a submitted search, clear a
persistent local fault, close an existing browser or navigate to eBay.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
from urllib.error import URLError

from filelock import FileLock, Timeout

from .ebay_browser_work_gate import evaluate_ebay_browser_work_gate
from .gaming_resource_pause import GamingResourcePauseController
from .native_local_fault_hold import preclaim_readiness, read_hold
from .native_windows_pricing_browser import ensure_browser
from .native_local_retry_ledger import LocalRetryLedger, ledger_path, utc_now, RETRY_DELAYS

MISSING = "NATIVE_PRICING_BROWSER_NOT_READY"
TRANSPORT_WAIT = "PRECLAIM_NATIVE_BROWSER_TRANSPORT_WAIT"
STARTUP_TIMEOUT = "Native Chrome listener did not start"


class StartupDeferred(RuntimeError):
    """The guarded launch permission changed before process creation."""


def launch_guard(hold_path):
    reason = _blocked_reason(hold_path)
    if reason:
        raise StartupDeferred(reason)


@dataclass(frozen=True)
class StartupRetryResult:
    status: str
    reason: str | None
    attempts: int


def _blocked_reason(hold_path):
    if read_hold(hold_path) is not None:
        return "PERSISTENT_LOCAL_HOLD"
    gate = evaluate_ebay_browser_work_gate(market="AU")
    if not gate.allowed or gate.availability_state != "HEALTHY" or gate.probe_in_flight:
        return "MARKETPLACE_GATE_CLOSED"
    if GamingResourcePauseController().should_block_new_jobs():
        return "GAMING_RESOURCE_PAUSE"
    return None


def _blocked_result(reason, attempts):
    return StartupRetryResult("held" if reason == "PERSISTENT_LOCAL_HOLD" else "deferred", reason, attempts)


def restore_missing_browser(hold_path: Path, *, sleep=time.sleep, now=utc_now) -> StartupRetryResult:
    """At most three durable startup reservations per unresolved local episode.

    The episode lock serializes scheduler and worker callers. An interrupted
    launch remains counted; only verified local readiness resets the counter.
    """
    path = ledger_path(hold_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(path) + ".episode.lock", timeout=0.1)
    try:
        with lock:
            ledger = LocalRetryLedger.load(path)
            return _restore(hold_path, ledger, sleep=sleep, now=now)
    except Timeout:
        return StartupRetryResult("deferred", "LOCAL_RETRY_EPISODE_BUSY", 0)
    except Exception:
        return StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE", 0)


def _restore(hold_path, ledger, *, sleep, now):
    attempts = 0
    last_reason = MISSING
    for delay in (0, *RETRY_DELAYS):
        if delay:
            sleep(delay)
        blocked = _blocked_reason(hold_path)
        if blocked:
            return _blocked_result(blocked, attempts)
        reason = preclaim_readiness()
        if reason is None:
            blocked = _blocked_reason(hold_path)
            if blocked:
                return _blocked_result(blocked, attempts)
            ledger.ready()
            return StartupRetryResult("ready", None, attempts)
        last_reason = reason
        if reason == TRANSPORT_WAIT:
            continue
        if reason != MISSING:
            return StartupRetryResult("held", reason, attempts)
        # Recheck the current gate before recording a startup reservation.
        blocked = _blocked_reason(hold_path)
        if blocked:
            return _blocked_result(blocked, attempts)
        admission = ledger.reserve(now())
        if admission == "wait":
            return StartupRetryResult("deferred", "LOCAL_RETRY_BACKOFF", attempts)
        if admission == "exhausted":
            return StartupRetryResult("held", MISSING, attempts)
        attempts += 1
        try:
            ensure_browser(before_launch=lambda: launch_guard(hold_path))
        except StartupDeferred as exc:
            return _blocked_result(str(exc), attempts)
        except (TimeoutError, URLError):
            ledger.failed(now())
            continue
        except RuntimeError as exc:
            if str(exc) == STARTUP_TIMEOUT:
                ledger.failed(now())
                continue
            return StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE", attempts)
        except Exception:
            return StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE", attempts)
        reason = preclaim_readiness()
        if reason is None:
            blocked = _blocked_reason(hold_path)
            if blocked:
                return _blocked_result(blocked, attempts)
            ledger.ready()
            return StartupRetryResult("ready", None, attempts)
        last_reason = reason
        if reason not in {MISSING, TRANSPORT_WAIT}:
            return StartupRetryResult("held", reason, attempts)
        ledger.failed(now())
    return StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE" if last_reason == TRANSPORT_WAIT else MISSING, attempts)
