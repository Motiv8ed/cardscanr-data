"""Bounded local-only retries before a pricing job can be claimed.

Never recover an active marketplace hold, replay a submitted search, clear a
persistent local fault, close an existing browser or navigate to eBay.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import time
from urllib.error import URLError

from .ebay_browser_work_gate import evaluate_ebay_browser_work_gate
from .gaming_resource_pause import GamingResourcePauseController
from .native_local_fault_hold import preclaim_readiness, read_hold
from .native_windows_pricing_browser import ensure_browser

MISSING = "NATIVE_PRICING_BROWSER_NOT_READY"
TRANSPORT_WAIT = "PRECLAIM_NATIVE_BROWSER_TRANSPORT_WAIT"
# Only these exact startup failures have a known local, pre-navigation origin.
STARTUP_TIMEOUT = "Native Chrome listener did not start"
RETRY_DELAYS = (2, 5)


class StartupDeferred(RuntimeError):
    """The guarded launch permission changed before process creation."""


def launch_guard(hold_path):
    if read_hold(hold_path) is not None:
        raise StartupDeferred("PERSISTENT_LOCAL_HOLD")
    gate = evaluate_ebay_browser_work_gate(market="AU")
    if not gate.allowed or gate.availability_state != "HEALTHY" or gate.probe_in_flight:
        raise StartupDeferred("MARKETPLACE_GATE_CLOSED")
    if GamingResourcePauseController().should_block_new_jobs():
        raise StartupDeferred("GAMING_RESOURCE_PAUSE")


@dataclass(frozen=True)
class StartupRetryResult:
    status: str
    reason: str | None
    attempts: int


def restore_missing_browser(hold_path: Path, *, sleep=time.sleep) -> StartupRetryResult:
    """Try at most three local startups, with readiness checked each time.

    This is called at startup or a preclaim boundary, not after input delivery.
    A refusal or unknown ownership failure never authorizes a restart.
    """
    attempts = 0
    last_reason = MISSING
    for delay in (0, *RETRY_DELAYS):
        if delay:
            sleep(delay)
        # Never replace a hold or mistake an expired cooldown for permission.
        if read_hold(hold_path) is not None:
            return StartupRetryResult("held", "PERSISTENT_LOCAL_HOLD", attempts)
        gate = evaluate_ebay_browser_work_gate(market="AU")
        if not gate.allowed or gate.availability_state != "HEALTHY" or gate.probe_in_flight:
            return StartupRetryResult("deferred", "MARKETPLACE_GATE_CLOSED", attempts)
        if GamingResourcePauseController().should_block_new_jobs():
            return StartupRetryResult("deferred", "GAMING_RESOURCE_PAUSE", attempts)
        reason = preclaim_readiness()
        if reason is None:
            return StartupRetryResult("ready", None, attempts)
        last_reason = reason
        if reason == TRANSPORT_WAIT:
            # Only re-read the same local runtime; no restart or input.
            continue
        if reason != MISSING:
            return StartupRetryResult("held", reason, attempts)
        attempts += 1
        try:
            # The existing helper owns the browser lock and starts only its
            # dedicated verified profile and blank page. No external URL.
            ensure_browser(before_launch=lambda: launch_guard(hold_path))
        except StartupDeferred as exc:
            reason = str(exc)
            return StartupRetryResult("held" if reason == "PERSISTENT_LOCAL_HOLD" else "deferred", reason, attempts)
        except (TimeoutError, URLError):
            continue
        except RuntimeError as exc:
            if str(exc) == STARTUP_TIMEOUT:
                continue
            return StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE", attempts)
        except Exception:
            return StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE", attempts)
        # Re-read the real local state; a process PID alone does not prove it ready.
        reason = preclaim_readiness()
        if reason is None:
            gate = evaluate_ebay_browser_work_gate(market="AU")
            if read_hold(hold_path) is not None:
                return StartupRetryResult("held", "PERSISTENT_LOCAL_HOLD", attempts)
            if not gate.allowed or gate.availability_state != "HEALTHY" or gate.probe_in_flight:
                return StartupRetryResult("deferred", "MARKETPLACE_GATE_CLOSED", attempts)
            if GamingResourcePauseController().should_block_new_jobs():
                return StartupRetryResult("deferred", "GAMING_RESOURCE_PAUSE", attempts)
            return StartupRetryResult("ready", None, attempts)
        last_reason = reason
        if reason not in {MISSING, TRANSPORT_WAIT}:
            return StartupRetryResult("held", reason, attempts)
    return StartupRetryResult("held", "PRECLAIM_NATIVE_BROWSER_UNRESPONSIVE" if last_reason == TRANSPORT_WAIT else MISSING, attempts)
