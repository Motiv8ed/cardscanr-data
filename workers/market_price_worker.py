#!/usr/bin/env python3
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

import requests
import urllib3

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cardscanr_market_engine.canary_control_plane import parse_operation_mode
from cardscanr_market_engine.config import MarketEngineConfig
from cardscanr_market_engine.continuous_au_status import append_daily_metrics, write_continuous_status
from cardscanr_market_engine.continuous_safety import (
    SAFETY_LEDGER_FAIL_CLOSED,
    ContinuousSafetyBudget,
)
from cardscanr_market_engine.live_ebay_navigation_accounting import supplementary_submission_needs_cap
from cardscanr_market_engine.continuous_worker_policy import (
    HARD_STOP_OUTCOMES,
    classify_continuous_gate,
    maybe_resume_transient_halt,
)
from cardscanr_market_engine.international.fallback_runner import InternationalMarketPriceJobRunner
from cardscanr_market_engine.navigation_runtime_context import bind_persisted_nav_context_path
from cardscanr_market_engine.owned_daily_enablement import (
    apply_continuous_au_env,
    ensure_continuous_au_safety_env,
    owned_daily_full_enable,
    write_owned_daily_flag,
)
from cardscanr_market_engine.owned_daily_outcomes import (
    CHALLENGE_REQUIRED,
    FINALIZE_TIMEOUT_SAFE,
    POST_SOLD_CAPTURE_FAILURE,
    TEMPORARY_BROWSER_FAILURE,
    TEMPORARY_EBAY_SERVER_FAILURE,
    TRANSIENT_EBAY_FAILURE_OUTCOMES,
)
from cardscanr_market_engine.owned_daily_pacing import OwnedDailyPacingController
from cardscanr_market_engine.providers import create_market_comps_provider
from cardscanr_market_engine.providers.search_entry_contract import native_windows_pricing_selected
from cardscanr_market_engine.scheduler import parse_market_allowlist
from cardscanr_market_engine.supabase_client import SupabaseMarketEngineClient
from cardscanr_market_engine.x11_chrome_focus import is_local_runtime_failure_message

MIN_TRANSIENT_BACKOFF_SECONDS = 10
MAX_TRANSIENT_BACKOFF_SECONDS = 60
MAX_REPORT_ERROR_CHARS = 1000


def _ebay_pacing_enabled(config: MarketEngineConfig) -> bool:
    return str(getattr(config, "provider_name", "") or "").strip().lower() == "ebay_browser"


def _safety_budget_enforced(config: MarketEngineConfig) -> bool:
    """20/h and 60/24h caps default ON for ebay_browser (documented AU traffic limits)."""
    raw = os.getenv("MARKET_WORKER_ENFORCE_SAFETY_BUDGET", "").strip().lower()
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    return _ebay_pacing_enabled(config)


def _should_classify_ebay_availability_gate(*, config: MarketEngineConfig, continuous: bool, operation_mode: str) -> bool:
    """Classify AU availability even when owned_daily is false (scheduled worker recovery)."""
    if continuous or operation_mode in {"PROBE", "CANARY"}:
        return True
    return _ebay_pacing_enabled(config)


def _record_supplementary_submission(
    budget: ContinuousSafetyBudget,
    row: dict[str, Any],
    *,
    gate_market: str,
) -> None:
    """Count eBay navigations that were not reserved before search (fallback / cold-start extras)."""
    if not supplementary_submission_needs_cap(row):
        return
    market = str(row.get("marketCountry") or row.get("market") or gate_market or "AU").upper()
    blocked = budget.reserve_live_submission(market=market)
    if blocked is not None:
        assert blocked in {
            "HOURLY_SUBMISSION_CEILING",
            "DAILY_SUBMISSION_CEILING",
            SAFETY_LEDGER_FAIL_CLOSED,
            "MAX_CONSECUTIVE_TRANSIENT_MARKETPLACE_FAILURES",
            "MAX_TRANSIENT_MARKETPLACE_FAILURES_PER_HOUR",
        } or bool(budget.last_hard_stop)
        return


def _counts_toward_marketplace_transient_latch(outcome: str | None, row: dict[str, Any]) -> bool:
    """Marketplace SORRY/429 latch HARD_STOP; local GUI/runtime timeouts do not."""
    text = str(outcome or "").strip()
    if not text:
        return False
    if text in HARD_STOP_OUTCOMES or text in {CHALLENGE_REQUIRED, "EBAY_AUTH_REQUIRED"}:
        return False
    if is_local_runtime_failure_message(str(row.get("error") or "")):
        return False
    if text in {
        POST_SOLD_CAPTURE_FAILURE,
        FINALIZE_TIMEOUT_SAFE,
        TEMPORARY_BROWSER_FAILURE,
    }:
        return False
    return text in TRANSIENT_EBAY_FAILURE_OUTCOMES


def _outcome_from_result(row: dict[str, Any]) -> str | None:
    return (
        str(row.get("ownedDailyOutcome") or row.get("outcomeClass") or "").strip() or None
    )


def utc_iso(value: datetime | None = None) -> str:
    current = value or datetime.now(timezone.utc)
    return current.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")


def append_jsonl(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(payload, ensure_ascii=False) + "\n")


def _http_status_code(exc: BaseException) -> int | None:
    status_code = getattr(exc, "status_code", None)
    if isinstance(status_code, int):
        return status_code
    response = getattr(exc, "response", None)
    response_status = getattr(response, "status_code", None)
    if isinstance(response_status, int):
        return response_status
    return None


def is_transient_worker_error(exc: BaseException) -> bool:
    transient_types = (
        requests.exceptions.ConnectionError,
        requests.exceptions.Timeout,
        urllib3.exceptions.ProtocolError,
        urllib3.exceptions.ReadTimeoutError,
        urllib3.exceptions.ConnectTimeoutError,
        urllib3.exceptions.MaxRetryError,
        urllib3.exceptions.NewConnectionError,
        ConnectionResetError,
    )
    if isinstance(exc, transient_types):
        return True
    status_code = _http_status_code(exc)
    if status_code is not None and 500 <= status_code <= 599:
        return True
    for nested in (*getattr(exc, "args", ()), getattr(exc, "__cause__", None), getattr(exc, "__context__", None)):
        if isinstance(nested, transient_types):
            return True
    return False


def sanitized_error_message(exc: BaseException) -> str:
    message = str(exc)
    replacements = [
        (r"(?i)(apikey=)[^&\s'\",;]+", r"\1***REDACTED***"),
        (r"(?i)(Authorization:\s*Bearer\s+)[^\s'\",;]+", r"\1***REDACTED***"),
        (r"(?i)(Bearer\s+)[A-Za-z0-9._~+/=-]+", r"\1***REDACTED***"),
        (r"(?i)((?:service_role_key|supabase_service_role_key)\s*[:=]\s*)[^\s'\",;]+", r"\1***REDACTED***"),
    ]
    for pattern, replacement in replacements:
        message = re.sub(pattern, replacement, message)
    if len(message) > MAX_REPORT_ERROR_CHARS:
        message = message[:MAX_REPORT_ERROR_CHARS] + "...<truncated>"
    return message


def next_transient_backoff_seconds(current_backoff_seconds: int, *, poll_seconds: int) -> int:
    if current_backoff_seconds <= 0:
        return min(max(poll_seconds, MIN_TRANSIENT_BACKOFF_SECONDS), MAX_TRANSIENT_BACKOFF_SECONDS)
    return min(current_backoff_seconds * 2, MAX_TRANSIENT_BACKOFF_SECONDS)


def build_cycle_summary(
    *,
    config: MarketEngineConfig,
    cycle: int,
    started_at: str,
    results: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "startedAtUtc": started_at,
        "finishedAtUtc": utc_iso(),
        "cycle": cycle,
        "workerId": config.worker_id,
        "provider": config.provider_name,
        "jobCount": len(results),
        "results": results,
    }


def build_transient_error_summary(
    *,
    config: MarketEngineConfig,
    cycle: int,
    started_at: str,
    exc: BaseException,
    backoff_seconds: int,
) -> dict[str, Any]:
    return {
        "startedAtUtc": started_at,
        "finishedAtUtc": utc_iso(),
        "cycle": cycle,
        "workerId": config.worker_id,
        "provider": config.provider_name,
        "status": "transient_error",
        "jobCount": 0,
        "results": [],
        "error_type": exc.__class__.__name__,
        "error_message": sanitized_error_message(exc),
        "backoff_seconds": backoff_seconds,
        "retry_after_seconds": backoff_seconds,
    }


def _heartbeat_gate_mode(*, continuous: bool, operation_mode: str) -> str:
    """Preserve PROBE/CANARY in heartbeat metadata; otherwise continuous vs staged."""
    mode = str(operation_mode or "").strip().upper()
    if mode in {"PROBE", "CANARY"}:
        return mode
    return "continuous" if continuous else "staged"


def _ebay_browser_provider(config: MarketEngineConfig) -> bool:
    return str(getattr(config, "provider_name", "") or "").strip().lower() == "ebay_browser"


def _set_sweep_pre_job_gate_ok(*, worker_state: str, hard: Any) -> bool:
    return worker_state not in {"PROBE_REQUIRED", "HARD_STOP"} and not hard


def _set_sweep_cycle_stop_requested(sweep_result: Any) -> str | None:
    if sweep_result is None:
        return None
    return sweep_result.hard_stop_reason if getattr(sweep_result, "hard_stop_reason", None) else None


def _handle_set_sweep_hard_stop_in_cycle(
    *,
    cycle: int,
    stop_reason: str,
    budget: ContinuousSafetyBudget,
    runner: InternationalMarketPriceJobRunner,
    config: MarketEngineConfig,
    last_cycle: bool,
    started_at: str,
    continuous: bool,
    operation_mode: str,
    sleep_func: Any,
    poll_seconds: int,
    logger: Any,
) -> bool:
    """Apply HARD_STOP from set-sweep; return True when the worker should start the next cycle."""
    if continuous:
        write_owned_daily_flag(False)
    write_continuous_status(
        {
            "enabled": False,
            "workerState": "HARD_STOP",
            "lastHardStopReason": stop_reason,
            "consecutiveTransientFailures": budget.consecutive_transient,
        }
    )
    budget.reload()
    budget.persist()
    logger(
        "[market-engine] "
        f"cycle={cycle} status=HARD_STOP reason={stop_reason} source=set_sweep"
    )
    _emit_gated_heartbeat(
        runner,
        config,
        cycle=cycle,
        started_at=started_at,
        state="hard_stop",
        reason=stop_reason,
        mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode),
        logger=logger,
    )
    if last_cycle:
        return True
    sleep_func(max(poll_seconds, 60))
    return True


def _emit_gated_heartbeat(
    runner: InternationalMarketPriceJobRunner,
    config: MarketEngineConfig,
    *,
    cycle: int,
    started_at: str,
    state: str,
    reason: str | None,
    mode: str,
    logger: Any,
) -> None:
    try:
        if hasattr(runner.client, "upsert_pipeline_heartbeat"):
            runner.client.upsert_pipeline_heartbeat(
                component="worker",
                worker_id=config.worker_id,
                state=state,
                meta={
                    "startedAtUtc": started_at,
                    "finishedAtUtc": utc_iso(),
                    "jobCount": 0,
                    "jobsCompleted": 0,
                    "jobsFailed": 0,
                    "provider": config.provider_name,
                    "cycle": cycle,
                    "gateReason": reason,
                    "gateMode": mode,
                    "awaitingOwnerReview": state == "hard_stop",
                },
            )
    except Exception as heartbeat_exc:  # pragma: no cover - ops telemetry must not stop worker
        logger(f"[market-engine] heartbeat_warning={heartbeat_exc.__class__.__name__}")


def run_worker_loop(
    *,
    args: argparse.Namespace,
    config: MarketEngineConfig,
    runner: InternationalMarketPriceJobRunner,
    poll_seconds: int,
    max_jobs: int,
    sleep_func: Any = time.sleep,
    logger: Any = print,
    pacing: OwnedDailyPacingController | None = None,
) -> int:
    cycle = 0
    transient_backoff_seconds = 0
    pacing_controller = pacing
    if pacing_controller is None and _ebay_pacing_enabled(config):
        pacing_controller = OwnedDailyPacingController()
    ensure_continuous_au_safety_env()
    from cardscanr_market_engine.navigation_runtime_context import mint_nav_handoff_writer_run_id

    mint_nav_handoff_writer_run_id()
    native_windows = _ebay_browser_provider(config) and native_windows_pricing_selected()
    budget = ContinuousSafetyBudget.from_env()
    enforce_budget = _safety_budget_enforced(config)
    min_spacing_seconds = max(0, int(os.getenv("MARKET_WORKER_MIN_JOB_SPACING_SECONDS", "0") or 0))
    last_success = None
    last_transient = None
    healthy_times: list[str] = []
    per_card_submissions_since_sweep = 0
    from cardscanr_market_engine.native_local_fault_hold import (
        local_fault_code, read_hold, persist_hold, preclaim_readiness, PreclaimReadinessRetry,
    )
    preclaim_retry = PreclaimReadinessRetry()
    last_homepage_restore_gate = None
    local_hold_path = config.latest_report_path.parent / "runtime" / "native_pricing_local_fault_hold.json"

    while True:
        cycle += 1
        last_cycle = args.once or (args.max_cycles > 0 and cycle >= args.max_cycles)
        started_at = utc_iso()
        cycle_t0 = time.monotonic()
        continuous = owned_daily_full_enable()
        operation_mode = parse_operation_mode()
        allowed_markets = parse_market_allowlist(os.getenv("MARKET_WORKER_ALLOWED_MARKETS", ""))
        gate_market = allowed_markets[0] if len(allowed_markets) == 1 else "AU"
        gate_info: dict[str, Any] = {}
        worker_state = "SELECTING"
        hard = None
        budget_reason = None
        # Scheduled AU eBay worker must classify availability (PROBE_REQUIRED recovery)
        # even when owned_daily_full_enable is false.
        if _should_classify_ebay_availability_gate(
            config=config, continuous=continuous, operation_mode=operation_mode
        ):
            gate_info = classify_continuous_gate(market=gate_market)
            # Staged (owned_daily disabled) eBay workers use this same pacing
            # controller. A temporary SORRY halt must be reconsidered when the
            # authoritative availability/probe gate permits recovery, without
            # enabling owned-daily or clearing hard-stop/challenge latches.
            if pacing_controller is not None:
                maybe_resume_transient_halt(pacing_controller, gate_info)
            if continuous:
                budget_reason = budget.budget_exhausted()
            elif enforce_budget:
                budget_reason = budget.budget_exhausted()
            if continuous:
                transient_stop = budget.transient_hard_stop()
                hard = gate_info.get("hardStop") or transient_stop
                if pacing_controller is not None and pacing_controller.state.halt_reason in HARD_STOP_OUTCOMES:
                    hard = pacing_controller.state.halt_reason
            else:
                hard = gate_info.get("hardStop")
            worker_state = str(gate_info.get("workerState") or "SELECTING")
            if budget_reason:
                worker_state = "BUDGET_WAIT"
            if hard:
                worker_state = "HARD_STOP"
                if continuous:
                    write_owned_daily_flag(False)
                    budget.last_hard_stop = str(hard)
                    budget.persist()
            if continuous:
                write_continuous_status(
                    {
                        "enabled": continuous and not hard,
                        "market": gate_market,
                        "workerState": worker_state,
                        "submissions1h": budget.submissions_1h(),
                        "submissions24h": budget.submissions_24h(),
                        "healthy1h": len(healthy_times),
                        "healthy24h": len(healthy_times),
                        "transientFailures1h": budget.transients_1h(),
                        "consecutiveTransientFailures": budget.consecutive_transient,
                        "lastSuccessfulJobAt": last_success,
                        "lastTransientFailureAt": last_transient,
                        "cooldownUntil": gate_info.get("cooldownUntil"),
                        "nextProbeAt": gate_info.get("nextProbeAt"),
                        "lastHardStopReason": hard or budget.last_hard_stop,
                        "activeChallenges": gate_info.get("activeChallenges") or 0,
                    }
                )
                # Keep ledger updatedAtUtc fresh on every cycle so health checks do
                # not mark an idle but healthy worker unhealthy while status is live.
                budget.persist()
            if hard:
                logger(
                    "[market-engine] "
                    f"cycle={cycle} status=HARD_STOP reason={hard} market={gate_market} "
                    f"mode={operation_mode} awaiting owner review"
                )
                _emit_gated_heartbeat(
                    runner,
                    config,
                    cycle=cycle,
                    started_at=started_at,
                    state="hard_stop",
                    reason=str(hard),
                    mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode),
                    logger=logger,
                )
                if last_cycle:
                    return 2
                sleep_func(max(poll_seconds, 60))
                continue
            if budget_reason:
                logger(
                    "[market-engine] "
                    f"cycle={cycle} status=BUDGET_WAIT reason={budget_reason}"
                )
                _emit_gated_heartbeat(
                    runner,
                    config,
                    cycle=cycle,
                    started_at=started_at,
                    state="budget_wait",
                    reason=str(budget_reason),
                    mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode),
                    logger=logger,
                )
                if last_cycle:
                    return 0
                sleep_func(max(poll_seconds, 60))
                continue
            native_gate_closed = native_windows and (
                operation_mode == "PROBE" or not (gate_info.get("gate") or {}).get("allowed")
            )
            if worker_state == "COOLDOWN" or native_gate_closed:
                # Only restore the browser UI once an exact temporary 5xx outage
                # has expired. This does not authorize the required recovery probe.
                if (native_windows and worker_state == "PROBE_REQUIRED"
                        and gate_info.get("probeAllowed") and not hard
                        and not budget_reason):
                    restore_gate = ((gate_info.get("gate") or {}).get("availability") or {}).get("updatedAtUtc")
                    if restore_gate and restore_gate != last_homepage_restore_gate:
                        last_homepage_restore_gate = restore_gate
                        try:
                            from cardscanr_market_engine.native_transient_homepage_restore import restore_expired_transient_homepage
                            restore = restore_expired_transient_homepage(
                                receipt_dir=local_hold_path.parent / "native_transient_homepage_restore",
                                local_hold_path=local_hold_path,
                            )
                            logger(f"[market-engine] transient_homepage_restore={restore['status']} no_search")
                        except Exception as exc:
                            logger(f"[market-engine] transient_homepage_restore=FAILED_SAFE errorType={type(exc).__name__}")
                logger(
                    "[market-engine] "
                    f"cycle={cycle} status={worker_state} market={gate_market} "
                    f"until={gate_info.get('cooldownUntil')} "
                    f"nextProbeAt={gate_info.get('nextProbeAt')} no provider"
                )
                _emit_gated_heartbeat(
                    runner,
                    config,
                    cycle=cycle,
                    started_at=started_at,
                    state="gate_wait" if native_gate_closed else "cooldown",
                    reason=worker_state,
                    mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode),
                    logger=logger,
                )
                if last_cycle:
                    return 0
                sleep_func(max(poll_seconds, 30))
                continue

        if enforce_budget and not continuous:
            staged_hard = budget.transient_hard_stop() or budget.last_hard_stop
            staged_budget = budget.budget_exhausted()
            if staged_hard:
                logger(f"[market-engine] cycle={cycle} status=HARD_STOP reason={staged_hard} mode=staged awaiting owner review")
                _emit_gated_heartbeat(
                    runner,
                    config,
                    cycle=cycle,
                    started_at=started_at,
                    state="hard_stop",
                    reason=str(staged_hard),
                    mode=_heartbeat_gate_mode(continuous=False, operation_mode=operation_mode),
                    logger=logger,
                )
                if last_cycle:
                    return 2
                sleep_func(max(poll_seconds, 60))
                continue
            if staged_budget:
                logger(f"[market-engine] cycle={cycle} status=BUDGET_WAIT reason={staged_budget} mode=staged")
                _emit_gated_heartbeat(
                    runner,
                    config,
                    cycle=cycle,
                    started_at=started_at,
                    state="budget_wait",
                    reason=str(staged_budget),
                    mode=_heartbeat_gate_mode(continuous=False, operation_mode=operation_mode),
                    logger=logger,
                )
                if last_cycle:
                    return 0
                sleep_func(max(poll_seconds, 60))
                continue

        if pacing_controller is not None and pacing_controller.state.browser_halted:
            halt = pacing_controller.state.halt_reason
            if halt in HARD_STOP_OUTCOMES:
                logger(
                    "[market-engine] "
                    f"cycle={cycle} status=browser_halted reason={halt} "
                    "awaiting human eBay session restoration"
                )
                _emit_gated_heartbeat(
                    runner,
                    config,
                    cycle=cycle,
                    started_at=started_at,
                    state="browser_halted",
                    reason=str(halt) if halt else None,
                    mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode),
                    logger=logger,
                )
                if last_cycle:
                    return 0
                sleep_func(max(poll_seconds, pacing_controller.config.max_inter_job_delay_seconds))
                continue
            logger(
                "[market-engine] "
                f"cycle={cycle} status=transient_halt reason={halt} waiting control plane"
            )
            _emit_gated_heartbeat(
                runner,
                config,
                cycle=cycle,
                started_at=started_at,
                state="transient_halt",
                reason=str(halt) if halt else None,
                mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode),
                logger=logger,
            )
            if last_cycle:
                return 0
            sleep_func(max(poll_seconds, 30))
            continue

        if native_windows:
            local_hold = read_hold(local_hold_path)
            if local_hold is None:
                from cardscanr_market_engine.gaming_resource_pause import GamingResourcePauseController
                # No browser work during gaming. A fresh read-only readiness check
                # is required before the first post-pause claim, and every later claim.
                if not GamingResourcePauseController().should_block_new_jobs():
                    local_hold = preclaim_readiness()
                    if local_hold == "NATIVE_PRICING_RENDERER_NOT_READY":
                        # Temporary occlusion is not a marketplace incident or a
                        # persistent fault. No queue claim or provider call here.
                        logger(f"[market-engine] cycle={cycle} status=RENDERER_WAIT no provider")
                        _emit_gated_heartbeat(runner, config, cycle=cycle, started_at=started_at,
                            state="renderer_wait", reason=local_hold,
                            mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode), logger=logger)
                        if last_cycle:
                            return 0
                        sleep_func(max(poll_seconds, 15))
                        continue
                    retry_delay = preclaim_retry.next_delay(local_hold)
                    if retry_delay is not None:
                        # Return to the top of the loop: budgets, marketplace gate
                        # and persistent holds are checked afresh before any input.
                        logger(f"[market-engine] cycle={cycle} status=LOCAL_READINESS_RETRY reason={local_hold} retryAfter={retry_delay}s no provider")
                        _emit_gated_heartbeat(runner, config, cycle=cycle, started_at=started_at,
                            state="local_readiness_retry", reason=local_hold,
                            mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode), logger=logger)
                        if last_cycle:
                            return 0
                        sleep_func(max(poll_seconds, retry_delay))
                        continue
                    if local_hold:
                        persist_hold(local_hold_path, local_hold)
            if local_hold:
                # Request a reviewed probe only by tightening an otherwise healthy gate.
                # Existing cooldowns, challenges and in-flight probes win the race.
                if worker_state == "SELECTING" and str(gate_info.get("availabilityState")) == "HEALTHY":
                    from cardscanr_market_engine.ebay_availability import request_native_local_recovery_probe
                    try:
                        request_native_local_recovery_probe()
                    except RuntimeError:
                        pass  # An intervening marketplace hold must remain intact.
                logger(f"[market-engine] cycle={cycle} status=LOCAL_RUNTIME_HOLD reason={local_hold} no provider")
                _emit_gated_heartbeat(runner, config, cycle=cycle, started_at=started_at,
                    state="local_runtime_hold", reason=local_hold,
                    mode=_heartbeat_gate_mode(continuous=continuous, operation_mode=operation_mode), logger=logger)
                if last_cycle:
                    return 0
                sleep_func(max(poll_seconds, 60))
                continue

        runner._ebay_probe_mode = (  # noqa: SLF001
            worker_state == "PROBE_REQUIRED"
            or operation_mode == "PROBE"
            or str(gate_info.get("availabilityState") or "").upper() == "PROBE_REQUIRED"
        )
        runner._safety_budget = budget  # noqa: SLF001
        runner._continuous_worker = continuous  # noqa: SLF001
        runner._enforce_safety_budget = enforce_budget  # noqa: SLF001
        cycle_max_jobs = min(max_jobs, 1) if getattr(runner, "_ebay_probe_mode", False) else max_jobs
        if (
            continuous
            and not native_windows
            and _ebay_browser_provider(config)
            and _set_sweep_pre_job_gate_ok(worker_state=worker_state, hard=hard)
        ):
            try:
                from cardscanr_market_engine.ebay_scale.set_sweep_worker_hook import try_set_sweep_worker_cycle

                sweep_result = try_set_sweep_worker_cycle(
                    client=runner.client,
                    budget=budget,
                    logger=logger,
                    worker_state=worker_state,
                    availability_state=str(gate_info.get("availabilityState") or ""),
                    hard_stop=str(hard) if hard else None,
                )
                stop_reason = _set_sweep_cycle_stop_requested(sweep_result)
                if stop_reason:
                    if _handle_set_sweep_hard_stop_in_cycle(
                        cycle=cycle,
                        stop_reason=str(stop_reason),
                        budget=budget,
                        runner=runner,
                        config=config,
                        last_cycle=last_cycle,
                        started_at=started_at,
                        continuous=continuous,
                        operation_mode=operation_mode,
                        sleep_func=sleep_func,
                        poll_seconds=poll_seconds,
                        logger=logger,
                    ):
                        if last_cycle:
                            return 2
                        continue
            except Exception as sweep_exc:
                logger(f"[market-engine] set_sweep_cycle_warning={sweep_exc.__class__.__name__}:{sweep_exc}")
        try:
            # eBay-sold freshness (not reference TTL) is enforced in MarketPriceJobRunner.run_job.
            results = runner.run_once(max_jobs=1 if native_windows else cycle_max_jobs)
            # A local runtime fault is not an eBay rate-limit incident. Preserve
            # the queue and require reviewed recovery rather than spinning.
            if native_windows:
                for row in results:
                    code = local_fault_code(row)
                    if code:
                        persist_hold(local_hold_path, code)
                        logger(f"[market-engine] LOCAL_RUNTIME_HOLD reason={code}")
                        break
            budget.reload()
        except Exception as exc:
            if not is_transient_worker_error(exc):
                raise
            transient_backoff_seconds = next_transient_backoff_seconds(
                transient_backoff_seconds,
                poll_seconds=poll_seconds,
            )
            summary = build_transient_error_summary(
                config=config,
                cycle=cycle,
                started_at=started_at,
                exc=exc,
                backoff_seconds=transient_backoff_seconds,
            )
            write_json(config.latest_report_path, summary)
            append_jsonl(config.runs_report_path, summary)
            logger(
                "[market-engine] "
                f"cycle={cycle} status=transient_error errorType={summary['error_type']} "
                f"retryAfter={transient_backoff_seconds}s report={config.latest_report_path}"
            )

            if last_cycle:
                return 0
            sleep_func(transient_backoff_seconds)
            continue

        transient_backoff_seconds = 0
        if pacing_controller is not None and results:
            elapsed = time.monotonic() - cycle_t0
            per_job = elapsed / max(1, len(results))
            for row in results:
                pacing_controller.record_check_duration(per_job)
                outcome = _outcome_from_result(row)
                pacing_controller.observe_outcome(
                    outcome,
                    last_good_retained=bool(row.get("lastGoodRetained")),
                )
                if outcome in HARD_STOP_OUTCOMES:
                    break
                if (
                    (continuous or enforce_budget)
                    and not getattr(runner, "_ebay_probe_mode", False)
                    and _counts_toward_marketplace_transient_latch(outcome, row)
                ):
                    last_transient = utc_iso()
                    # No-op (no extra history) when already HARD_STOPPED; still
                    # returns the latched reason.
                    stop_reason = budget.record_transient(hard_stop_source="worker")
                    budget.persist()
                    if stop_reason:
                        write_owned_daily_flag(False)
                        write_continuous_status(
                            {
                                "enabled": False,
                                "workerState": "HARD_STOP",
                                "lastHardStopReason": stop_reason,
                                "consecutiveTransientFailures": budget.consecutive_transient,
                            }
                        )
                        logger(
                            "[market-engine] "
                            f"cycle={cycle} status=HARD_STOP reason={stop_reason}"
                        )
                        if last_cycle:
                            return 2
                        break
                elif outcome in {"UPDATED_FROM_EBAY", "UNCHANGED_FROM_EBAY", "CHECKED_NO_NEW_EXACT_EVIDENCE"}:
                    if continuous or enforce_budget:
                        budget.record_healthy()
                        budget.persist()
                    last_success = utc_iso()
                    healthy_times.append(last_success)
        if enforce_budget and results:
            for row in results:
                _record_supplementary_submission(budget, row, gate_market=gate_market)

        per_card_submissions_this_cycle = sum(
            1 for row in results if bool(row.get("searchSubmissionStarted"))
        )
        if (
            not continuous
            and not native_windows
            and enforce_budget
            and _ebay_browser_provider(config)
            and _set_sweep_pre_job_gate_ok(worker_state=worker_state, hard=hard)
        ):
            try:
                from cardscanr_market_engine.ebay_scale.set_sweep_worker_hook import (
                    live_au_set_sweep_interleave_due,
                    live_au_set_sweep_shadow_hook_enabled,
                    try_set_sweep_worker_cycle,
                )

                queue_idle = len(results) == 0
                if live_au_set_sweep_shadow_hook_enabled() and live_au_set_sweep_interleave_due(
                    queue_idle=queue_idle,
                    per_card_submissions_since_last_sweep=per_card_submissions_since_sweep,
                ):
                    sweep_result = try_set_sweep_worker_cycle(
                        client=runner.client,
                        budget=budget,
                        logger=logger,
                        worker_state=worker_state,
                        availability_state=str(gate_info.get("availabilityState") or ""),
                        hard_stop=str(hard) if hard else None,
                    )
                    if sweep_result is not None and bool(sweep_result.submission_consumed):
                        per_card_submissions_since_sweep = 0
                    stop_reason = _set_sweep_cycle_stop_requested(sweep_result)
                    if stop_reason:
                        if _handle_set_sweep_hard_stop_in_cycle(
                            cycle=cycle,
                            stop_reason=str(stop_reason),
                            budget=budget,
                            runner=runner,
                            config=config,
                            last_cycle=last_cycle,
                            started_at=started_at,
                            continuous=False,
                            operation_mode=operation_mode,
                            sleep_func=sleep_func,
                            poll_seconds=poll_seconds,
                            logger=logger,
                        ):
                            if last_cycle:
                                return 2
                            continue
            except Exception as sweep_exc:
                logger(f"[market-engine] set_sweep_cycle_warning={sweep_exc.__class__.__name__}:{sweep_exc}")
        per_card_submissions_since_sweep += per_card_submissions_this_cycle

        summary = build_cycle_summary(
            config=config,
            cycle=cycle,
            started_at=started_at,
            results=results,
        )
        if pacing_controller is not None:
            summary["ownedDailyPacing"] = pacing_controller.state.snapshot()
        write_json(config.latest_report_path, summary)
        append_jsonl(config.runs_report_path, summary)
        append_daily_metrics(
            {
                "cycle": cycle,
                "jobCount": len(results),
                "workerState": worker_state,
                "submissions1h": budget.submissions_1h(),
                "submissions24h": budget.submissions_24h(),
            }
        )
        try:
            if hasattr(runner.client, "upsert_pipeline_heartbeat"):
                completed = sum(1 for row in results if str(row.get("status") or "") == "completed")
                failed = sum(1 for row in results if str(row.get("status") or "") == "failed")
                runner.client.upsert_pipeline_heartbeat(
                    component="worker",
                    worker_id=config.worker_id,
                    state="processing" if results else "idle",
                    meta={
                        "startedAtUtc": started_at,
                        "finishedAtUtc": summary.get("finishedAtUtc"),
                        "jobCount": len(results),
                        "jobsCompleted": completed,
                        "jobsFailed": failed,
                        "provider": config.provider_name,
                        "cycle": cycle,
                    },
                )
            if hasattr(runner.client, "recover_abandoned_refresh_jobs") and cycle % 5 == 1:
                runner.client.recover_abandoned_refresh_jobs(
                    stale_after_minutes=int(os.getenv("MARKET_WORKER_STALE_LOCK_MINUTES", "90")),
                    max_jobs=10,
                )
        except Exception as heartbeat_exc:  # pragma: no cover - ops telemetry must not stop worker
            logger(f"[market-engine] heartbeat_warning={heartbeat_exc.__class__.__name__}")
        logger(f"[market-engine] cycle={cycle} jobCount={len(results)} report={config.latest_report_path}")

        if last_cycle:
            return 0
        if pacing_controller is not None and results:
            delay = pacing_controller.next_delay_seconds(more_jobs_pending=True)
            logger(f"[market-engine] paced_cooldown={delay}s outcome={pacing_controller.state.last_outcome}")
            sleep_func(max(delay if delay > 0 else poll_seconds, min_spacing_seconds))
        elif results:
            sleep_func(max(poll_seconds, min_spacing_seconds))
        else:
            sleep_func(poll_seconds)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run the CardScanR market price worker.")
    parser.add_argument("--once", action="store_true", help="Process one poll cycle and exit.")
    parser.add_argument("--max-cycles", type=int, default=0, help="Optional cycle limit for loop mode.")
    parser.add_argument("--max-jobs", type=int, default=0, help="Override MARKET_WORKER_MAX_JOBS_PER_RUN.")
    parser.add_argument("--poll-seconds", type=int, default=0, help="Override MARKET_WORKER_POLL_SECONDS.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    bind_persisted_nav_context_path()
    args = parse_args(argv)
    explicitly_native = native_windows_pricing_selected()
    if explicitly_native and os.name != "nt":
        raise ValueError("desktop_win32 pricing requires Windows")
    ensure_continuous_au_safety_env()
    config = MarketEngineConfig.from_env(require_supabase=True)
    if explicitly_native and not _ebay_browser_provider(config):
        raise ValueError("Native Windows pricing requires MARKET_LOOKUP_PROVIDER=ebay_browser")
    if config.provider_name == "ebay_browser" and os.getenv("CONFIRM_LIVE_EBAY_WORKER", "").strip().lower() != "true":
        raise ValueError(
            "MARKET_LOOKUP_PROVIDER=ebay_browser requires CONFIRM_LIVE_EBAY_WORKER=true for the bulk worker. "
            "Use the one-card live write smoke for controlled validation."
        )
    native_windows = _ebay_browser_provider(config) and native_windows_pricing_selected()
    if native_windows:
        from cardscanr_market_engine.native_windows_pricing_browser import require_active_console_session

        require_active_console_session()
        allowed = os.getenv("MARKET_WORKER_ALLOWED_MARKETS")
        if allowed is not None and "AU" not in parse_market_allowlist(allowed):
            raise ValueError("Native Windows pricing requires AU in MARKET_WORKER_ALLOWED_MARKETS")
        os.environ["MARKET_WORKER_ALLOWED_MARKETS"] = "AU"
    if config.worker_concurrency != 1:
        print("[market-engine] MARKET_WORKER_CONCURRENCY>1 is not used for local browser provider; continuing sequentially.")

    client = SupabaseMarketEngineClient(
        supabase_url=config.supabase_url,
        service_role_key=config.supabase_service_role_key,
    )
    runner = InternationalMarketPriceJobRunner(
        client=client,
        provider=create_market_comps_provider(config.provider_name),
        config=config,
    )
    poll_seconds = args.poll_seconds if args.poll_seconds > 0 else config.poll_seconds
    max_jobs = args.max_jobs if args.max_jobs > 0 else config.max_jobs_per_run
    return run_worker_loop(
        args=args,
        config=config,
        runner=runner,
        poll_seconds=poll_seconds,
        max_jobs=min(1, max_jobs) if native_windows else max_jobs,
    )


if __name__ == "__main__":
    raise SystemExit(main())
