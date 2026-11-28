#!/usr/bin/env python3
"""
Shared Facebook browser lease. One live UI session, no second scan, no CDP kill.

Lease file:
  04_GROWTH/COMMUNITY_GROWTH_OS/queues/FACEBOOK_BROWSER_LEASE.json

Required on acquire: OWNER, ROUTINE, RUN_ID, ACQUIRED_AT, EXPECTED_RELEASE, PURPOSE.
Also stored: OWNER_PID (only if the caller passes a long-lived worker pid; acquire CLI sanitizes away its own pid/parent shell),
RUN_TERMINAL_PATH, WAITING_ROUTINES, PRIORITY, MAX_HOLD_MINUTES.
Release records RELEASED_AT. This module does not launch or kill Chrome.

Priority for live Facebook access, highest first:
  1 time_sensitive_reply
  2 conversation_watcher
  3 fresh_show
  4 canonical_resolution and rule_verification (current useful discovery only)
  5 page_publisher and other non-time-sensitive maintenance

Offline reporting does not acquire: daily_community_intelligence,
daily_growth_review. Reporting, aggregation, and ZIP creation stay offline.

A conversation_watcher does not get a fresh 12 minute window just because
it acquires late. More than 10 minutes after SCHEDULED_FOR, the live budget
is 4 minutes. Past EXPECTED_RELEASE with no Facebook write in progress,
recover-stale marks STALLED and releases the lease. A write in progress is
not released. Chrome is not killed. A late watcher does not take the lease
when a Page slot is already due unless a direct reply is already being written.

Fresh SHOW, when a Watcher or time-sensitive reply is in progress, waits at
most FRESH_SHOW_WAIT_FOR_WATCHER (4 minutes) and only if that release still
falls inside SAFE_SLOT_WINDOW (12 minutes after the slot was due).
It does not wait out the hour, and it does not start a second scan.
It does not steal a live canonical, rule, or page-publisher session.

Stale recovery (STALE_MARGIN, 5 minutes past EXPECTED_RELEASE):
A lease is recoverable only when one of these is true:
  - EXPECTED_RELEASE has passed by at least 5 minutes
  - OWNER_PID was recorded and that pid no longer exists
  - the recorded run terminal file is already a terminal state
  - OWNER is set but EXPECTED_RELEASE is missing
A worker still inside its expected release, or inside the 5 minute margin
after it, is left alone. Recovery never sends a signal to Chrome or to the
owner pid. Every recovery is appended to FACEBOOK_BROWSER_LEASE_RECOVERY.jsonl
beside the lease file. The next worker can then acquire. The log is not deleted.
"""
from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from win_compat import exclusive_file_lock, pid_alive

AEST = timezone(timedelta(hours=10))
DEFAULT_LEASE = Path("/workspace/CardScanR/04_GROWTH/COMMUNITY_GROWTH_OS/queues/FACEBOOK_BROWSER_LEASE.json")
FRESH_SHOW_RUN_ROOT = Path("/workspace/CardScanR/07_ARTIFACTS_AM/CS-OPS-GR-FB-FRESH-SHOW-WATCH/RUNS")


def fresh_show_run_root() -> Path:
    raw = os.environ.get("FRESH_SHOW_RUN_ROOT")
    return Path(raw) if raw else FRESH_SHOW_RUN_ROOT

# Fresh SHOW may wait this long for a Watcher or time-sensitive reply.
FRESH_SHOW_WAIT_FOR_WATCHER = timedelta(minutes=4)
# After this, the slot is no longer a safe window to start. Do not scan late.
SAFE_SLOT_WINDOW = timedelta(minutes=12)
# Do not treat a lease as free at the exact expected release. A live worker
# can still be closing its own page. Five minutes is long enough not to race
# that close, and short enough that a dead Watcher cannot block the next
# hourly Fresh SHOW (Watcher max hold is 12 minutes; 12+5 stays inside the hour).
STALE_MARGIN = timedelta(minutes=5)
STALE_MARGIN_MINUTES = 5
# Scheduled Page posts own the browser from 10 minutes before the slot
# until 20 minutes after it. Other owners are refused, not evicted.
# A non-publishing hold that would still be inside its stale margin when
# that window opens is refused or shortened so it ends before the window.
PAGE_PUBLISH_HOURS = (8, 12, 16, 20)
PAGE_PUBLISH_MINUTE = 15
RESERVATION_BEFORE = timedelta(minutes=10)
RESERVATION_AFTER = timedelta(minutes=20)
PUBLISH_RESERVATION_OWNERS = {"page_publisher"}
MIN_SHORTENED_HOLD = timedelta(minutes=3)
# On-time Watcher hold stays MAX_HOLD_MINUTES["conversation_watcher"] (12).
# A Watcher that acquires more than 10 minutes after SCHEDULED_FOR is a
# reply/check pass, not a new 12 minute session.
LATE_WATCHER_AFTER = timedelta(minutes=10)
LATE_WATCHER_BUDGET_MINUTES = 4
# A terminal file can be written while the worker is still closing its page.
# Do not recover on that file until it is two minutes old, and never when the
# recorded owner pid is still alive. This is not a Chrome kill.
TERMINAL_STALE_AGE = timedelta(minutes=2)

TERMINAL_STATES = {
    "COMPLETED",
    "QUALITY_EMPTY",
    "SKIPPED_BUSY",
    "FAILED",
    "STALLED",
    "MISSED_NO_WORKER",
    "UNREGISTERED_BROWSER_HOLD",
}

PRIORITIES = {
    "time_sensitive_reply": 1,
    "conversation_watcher": 2,
    "fresh_show": 3,
    "canonical_resolution": 4,
    "rule_verification": 4,
    "page_publisher": 5,
    "maintenance": 5,
}
MAX_HOLD_MINUTES = {
    "time_sensitive_reply": 8,
    "conversation_watcher": 12,
    "fresh_show": 25,
    "canonical_resolution": 10,
    "rule_verification": 10,
    "page_publisher": 8,
    "maintenance": 8,
}
# These owners are refused. They must not take the live browser.
OFFLINE_OWNERS = {"daily_community_intelligence", "daily_growth_review"}
# Live Facebook workers must name the owning run. A blank id is how the
# 2026-10-04 07:49 Fresh SHOW lease was stored as null. Do not invent one.
RUN_ID_REQUIRED_OWNERS = {"fresh_show", "conversation_watcher", "page_publisher"}



def _publish_slot(day: datetime, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, PAGE_PUBLISH_MINUTE, tzinfo=AEST)


def reservation_covering(moment: datetime) -> Optional[tuple[datetime, datetime, datetime]]:
    """Return (start, slot, end) when moment is inside a Page publish reservation."""
    moment = _now(moment)
    for delta in (-1, 0, 1):
        day = moment + timedelta(days=delta)
        for hour in PAGE_PUBLISH_HOURS:
            slot = _publish_slot(day, hour)
            start = slot - RESERVATION_BEFORE
            end = slot + RESERVATION_AFTER
            if start <= moment < end:
                return start, slot, end
    return None


def next_reservation_start(moment: datetime) -> Optional[datetime]:
    moment = _now(moment)
    found: list[datetime] = []
    for delta in (0, 1):
        day = moment + timedelta(days=delta)
        for hour in PAGE_PUBLISH_HOURS:
            start = _publish_slot(day, hour) - RESERVATION_BEFORE
            if start > moment:
                found.append(start)
    return min(found) if found else None


def _reservation_decision(owner: str, moment: datetime) -> Optional[dict[str, Any]]:
    """None means the full hold fits. A dict is either a refusal or a shorten."""
    if owner in PUBLISH_RESERVATION_OWNERS:
        return None
    moment = _now(moment)
    covering = reservation_covering(moment)
    if covering is not None:
        start, slot, end = covering
        return {
            "action": "skip",
            "reason": "publish_reservation",
            "reservation_start": _iso(start),
            "reservation_slot": _iso(slot),
            "reservation_end": _iso(end),
            "TIME_UNTIL_NEXT_PUBLISH_RESERVATION_SECONDS": 0,
        }
    nxt = next_reservation_start(moment)
    if nxt is None:
        return None
    full = timedelta(minutes=MAX_HOLD_MINUTES[owner])
    if moment + full + STALE_MARGIN <= nxt:
        return None
    room = nxt - STALE_MARGIN - moment
    if room < MIN_SHORTENED_HOLD:
        return {
            "action": "skip",
            "reason": "would_cross_publish_reservation",
            "reservation_start": _iso(nxt),
            "TIME_UNTIL_NEXT_PUBLISH_RESERVATION_SECONDS": int((nxt - moment).total_seconds()),
        }
    return {
        "action": "shorten",
        "max_hold_minutes": int(room.total_seconds() // 60),
        "reservation_start": _iso(nxt),
        "TIME_UNTIL_NEXT_PUBLISH_RESERVATION_SECONDS": int((nxt - moment).total_seconds()),
    }


def lease_path() -> Path:
    raw = os.environ.get("FACEBOOK_BROWSER_LEASE")
    return Path(raw) if raw else DEFAULT_LEASE


def recovery_log_path() -> Path:
    raw = os.environ.get("FACEBOOK_BROWSER_LEASE_RECOVERY_LOG")
    if raw:
        return Path(raw)
    return lease_path().with_name("FACEBOOK_BROWSER_LEASE_RECOVERY.jsonl")


def _now(value: Optional[datetime] = None) -> datetime:
    if value is None:
        return datetime.now(AEST)
    if value.tzinfo is None:
        return value.replace(tzinfo=AEST)
    return value.astimezone(AEST)


def _iso(value: datetime) -> str:
    return value.astimezone(AEST).isoformat(timespec="seconds")


def _parse(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return _now(value)
    if not isinstance(value, str) or not value.strip():
        return None
    parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=AEST)
    return parsed.astimezone(AEST)


def empty_lease() -> dict[str, Any]:
    return {
        "OWNER": None,
        "ROUTINE": None,
        "RUN_ID": None,
        "ACQUIRED_AT": None,
        "EXPECTED_RELEASE": None,
        "PURPOSE": None,
        "PID": None,
        "TERMINAL_STATE_PATH": None,
        "WAITING_ROUTINES": [],
        "PRIORITY": None,
        "OFFLINE_CAPABLE": False,
        "MAX_HOLD_MINUTES": None,
        "RELEASE_REQUESTED": False,
        "RELEASED_AT": None,
        "LAST_RELEASE": None,
        "SCHEDULED_SLOT_ID": None,
        "SCHEDULED_FOR": None,
        "ACTUAL_RUN_ID": None,
        "ACTUAL_START": None,
        "LEASE_REQUEST_AT": None,
        "PRIORITY_DECISION": None,
        "FACEBOOK_WRITE_IN_PROGRESS": False,
        "LATE_WATCHER": False,
    }


def _read(path: Path) -> dict[str, Any]:
    if not path.exists():
        return empty_lease()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return empty_lease()
    base = empty_lease()
    if isinstance(data, dict):
        base.update(data)
    if not isinstance(base.get("WAITING_ROUTINES"), list):
        base["WAITING_ROUTINES"] = []
    return base


def _write(path: Path, lease: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(lease, indent=2) + "\n", encoding="utf-8")


def _log_path(kind: str) -> Path:
    # Recoveries use the single append-only recovery log. Releases stay separate.
    # Both sit beside the lease file so a test lease does not touch the live log.
    if kind == "RECOVERIES":
        return recovery_log_path()
    return lease_path().with_name(f"FACEBOOK_BROWSER_LEASE_{kind}.jsonl")


def _append_log(kind: str, row: dict[str, Any]) -> None:
    path = _log_path(kind)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")


def _locked(mutator):
    path = lease_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = path.with_suffix(".lock")
    with exclusive_file_lock(lock):
        current = _read(path)
        updated, result = mutator(current)
        if updated is not None:
            _write(path, updated)
        return result


def _pid_alive(pid: Any) -> Optional[bool]:
    """True if the process exists. Never kills the process."""
    return pid_alive(pid)


def _sanitize_owner_pid(pid: Optional[int]) -> tuple[Optional[int], Optional[str]]:
    """
    Keep only a long-lived holder pid. Drop the acquire python process and its
    parent shell — those exit as soon as the acquire CLI returns, which made
    Watcher 2026-10-06-1018 look stale (owner_process_gone) within a minute.
    Omit --pid for computerUse-driven wakes; pass the node/python worker pid only.
    """
    if pid in (None, "", 0, "0"):
        return None, None
    try:
        ipid = int(pid)
    except (TypeError, ValueError):
        return None, "pid_unparseable_ignored"
    if ipid == os.getpid():
        return None, "pid_ignored_acquire_process"
    if ipid == os.getppid():
        return None, "pid_ignored_acquire_parent_shell"
    if _pid_alive(ipid) is False:
        return None, "pid_ignored_not_alive"
    return ipid, None


def _terminal_stale(lease: dict[str, Any], now: datetime) -> Optional[str]:
    raw = lease.get("TERMINAL_STATE_PATH")
    if not isinstance(raw, str) or not raw.strip():
        return None
    path = Path(raw)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    state = data.get("state") if isinstance(data, dict) else None
    if state not in TERMINAL_STATES:
        return None
    recorded = _parse(data.get("recorded_at")) if isinstance(data, dict) else None
    if recorded is None:
        recorded = datetime.fromtimestamp(path.stat().st_mtime, AEST)
    if now - recorded < TERMINAL_STALE_AGE:
        return None
    return str(state)


def _write_in_progress(lease: dict[str, Any]) -> bool:
    return lease.get("FACEBOOK_WRITE_IN_PROGRESS") in {True, "true", "yes", "YES", 1}


def _watcher_acquire_late(scheduled_for: Any, moment: datetime) -> bool:
    due = scheduled_for if isinstance(scheduled_for, datetime) else _parse(scheduled_for)
    if due is None:
        return False
    return moment - due > LATE_WATCHER_AFTER


def _page_slot_due(moment: datetime) -> Optional[datetime]:
    """The Page slot itself, once the clock has reached it and the reservation still covers now."""
    covering = reservation_covering(moment)
    if covering is None:
        return None
    _start, slot, _end = covering
    if moment >= slot:
        return slot
    return None


def _watcher_budget_minutes(owner: str, moment: datetime, scheduled_for: Any, minutes: int) -> tuple[int, bool]:
    if owner == "conversation_watcher" and _watcher_acquire_late(scheduled_for, moment):
        return min(int(minutes), LATE_WATCHER_BUDGET_MINUTES), True
    return int(minutes), False


def _mark_watcher_stalled(lease: dict[str, Any], moment: datetime, reason: str) -> bool:
    """Write STALLED only when a terminal path is set and not already terminal. Does not kill Chrome."""
    raw = lease.get("TERMINAL_STATE_PATH")
    if not isinstance(raw, str) or not raw.strip():
        return False
    path = Path(raw)
    existing = None
    if path.is_file():
        try:
            existing = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            existing = None
    if isinstance(existing, dict) and existing.get("state") in TERMINAL_STATES:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "state": "STALLED",
        "reason": reason,
        "recorded_at": _iso(moment),
        "OWNER": lease.get("OWNER"),
        "RUN_ID": lease.get("RUN_ID"),
        "SCHEDULED_SLOT_ID": lease.get("SCHEDULED_SLOT_ID"),
        "note": "Watcher passed EXPECTED_RELEASE with no Facebook write in progress. Lease released. Chrome was not killed.",
    }, indent=2) + "\n", encoding="utf-8")
    return True


def _stale_reason(lease: dict[str, Any], now: datetime) -> Optional[str]:
    if not lease.get("OWNER"):
        return None
    alive = _pid_alive(lease.get("PID"))
    if alive is False:
        return "owner_process_gone"
    terminal = _terminal_stale(lease, now)
    if terminal and alive is not True:
        return f"run_terminal:{terminal}"
    if lease.get("OWNER") == "conversation_watcher" and _write_in_progress(lease):
        # An actual reply being written is not an idle overrun. Do not release it.
        return None
    expected = _parse(lease.get("EXPECTED_RELEASE"))
    if lease.get("OWNER") == "conversation_watcher" and expected is not None and now >= expected:
        return "watcher_idle_past_expected_release"
    if expected is None and alive is not True:
        return "missing_expected_release"
    if expected is not None and now >= expected + STALE_MARGIN:
        return "expected_release_passed_safe_margin"
    return None


def _clear_hold(lease: dict[str, Any], moment: datetime, *, how: str) -> dict[str, Any]:
    held = _held_seconds(lease, moment) if lease.get("OWNER") else 0
    last = {
        "OWNER": lease.get("OWNER"),
        "ROUTINE": lease.get("ROUTINE"),
        "RUN_ID": lease.get("RUN_ID"),
        "ACQUIRED_AT": lease.get("ACQUIRED_AT"),
        "EXPECTED_RELEASE": lease.get("EXPECTED_RELEASE"),
        "PURPOSE": lease.get("PURPOSE"),
        "PID": lease.get("PID"),
        "RELEASED_AT": _iso(moment),
        "held_seconds": held,
        "how": how,
    }
    cleared = empty_lease()
    cleared["LAST_RELEASE"] = last
    cleared["RELEASED_AT"] = last["RELEASED_AT"]
    # The queue survives a release. Start order must not wipe who was waiting.
    cleared["WAITING_ROUTINES"] = list(lease.get("WAITING_ROUTINES") or [])
    cleared["PRIORITY_DECISION"] = lease.get("PRIORITY_DECISION")
    return cleared


def _recover_if_stale(lease: dict[str, Any], moment: datetime) -> tuple[dict[str, Any], Optional[dict[str, Any]]]:
    reason = _stale_reason(lease, moment)
    if not reason:
        return lease, None
    # Record only. Do not signal or kill the owner process.
    stalled = False
    if reason == "watcher_idle_past_expected_release":
        stalled = _mark_watcher_stalled(lease, moment, reason)
    row = {
        "recovered_at": _iso(moment),
        "reason": reason,
        "terminal_state": "STALLED" if reason == "watcher_idle_past_expected_release" else None,
        "stalled_file_written": stalled,
        "OWNER": lease.get("OWNER"),
        "ROUTINE": lease.get("ROUTINE"),
        "RUN_ID": lease.get("RUN_ID"),
        "ACQUIRED_AT": lease.get("ACQUIRED_AT"),
        "EXPECTED_RELEASE": lease.get("EXPECTED_RELEASE"),
        "PURPOSE": lease.get("PURPOSE"),
        "PID": lease.get("PID"),
        "pid_alive": _pid_alive(lease.get("PID")),
        "held_seconds": _held_seconds(lease, moment),
        "killed_process": False,
    }
    _append_log("RECOVERIES", row)
    return _clear_hold(lease, moment, how=f"stale:{reason}"), row


def _active(lease: dict[str, Any], now: datetime) -> bool:
    owner = lease.get("OWNER")
    if not owner:
        return False
    if _stale_reason(lease, now):
        return False
    expected = _parse(lease.get("EXPECTED_RELEASE"))
    if expected is None:
        # A live pid with a partial record is still a hold. Do not steal it.
        return _pid_alive(lease.get("PID")) is True
    return now < expected + STALE_MARGIN


def _held_seconds(lease: dict[str, Any], now: datetime) -> Optional[int]:
    acquired = _parse(lease.get("ACQUIRED_AT"))
    if acquired is None:
        return None
    return max(0, int((now - acquired).total_seconds()))


def _view(lease: dict[str, Any], now: datetime) -> dict[str, Any]:
    return {
        "OWNER": lease.get("OWNER"),
        "ROUTINE": lease.get("ROUTINE"),
        "RUN_ID": lease.get("RUN_ID"),
        "ACQUIRED_AT": lease.get("ACQUIRED_AT"),
        "EXPECTED_RELEASE": lease.get("EXPECTED_RELEASE"),
        "PURPOSE": lease.get("PURPOSE"),
        "PID": lease.get("PID"),
        "WAITING_ROUTINES": list(lease.get("WAITING_ROUTINES") or []),
        "active": _active(lease, now),
        "held_seconds": _held_seconds(lease, now) if lease.get("OWNER") else None,
        "OFFLINE_CAPABLE": bool(lease.get("OFFLINE_CAPABLE")),
        "PRIORITY": lease.get("PRIORITY"),
        "RELEASED_AT": (lease.get("LAST_RELEASE") or {}).get("RELEASED_AT") if not lease.get("OWNER") else None,
        "LAST_RELEASE": lease.get("LAST_RELEASE"),
        "SCHEDULED_SLOT_ID": lease.get("SCHEDULED_SLOT_ID"),
        "SCHEDULED_FOR": lease.get("SCHEDULED_FOR"),
        "ACTUAL_RUN_ID": lease.get("ACTUAL_RUN_ID"),
        "ACTUAL_START": lease.get("ACTUAL_START"),
        "LEASE_REQUEST_AT": lease.get("LEASE_REQUEST_AT"),
        "PRIORITY_DECISION": lease.get("PRIORITY_DECISION"),
    }


def _late_watcher_fresh_window(scheduled_for: Any, moment: datetime) -> Optional[datetime]:
    """A :48 Watcher already past that hour's :49 yields while Fresh SHOW
    is still inside SAFE_SLOT_WINDOW and has no terminal yet.

    An on-time Watcher, before :49, is unchanged. This does not open Facebook.
    """
    due = scheduled_for if isinstance(scheduled_for, datetime) else _parse(scheduled_for)
    if due is None or due.minute != 48:
        return None
    fresh_due = due.replace(minute=49, second=0, microsecond=0)
    if not (fresh_due <= moment <= fresh_due + SAFE_SLOT_WINDOW):
        return None
    slot = fresh_due.strftime("%Y%m%d-%H%M")
    terminal = fresh_show_run_root() / slot / "TERMINAL_STATE.json"
    if terminal.is_file():
        try:
            data = json.loads(terminal.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            data = {}
        if isinstance(data, dict) and data.get("state") in TERMINAL_STATES:
            return None
    return fresh_due


def _blocking_from(lease: dict[str, Any], moment: datetime) -> dict[str, Any]:
    held = _held_seconds(lease, moment)
    return {
        "LEASE_REQUEST_AT": _iso(moment),
        "BLOCKING_OWNER": lease.get("OWNER"),
        "BLOCKING_SCHEDULED_SLOT_ID": lease.get("SCHEDULED_SLOT_ID"),
        "BLOCKING_ACTUAL_RUN_ID": lease.get("ACTUAL_RUN_ID") or lease.get("RUN_ID"),
        "BLOCKING_ACQUIRED_AT": lease.get("ACQUIRED_AT"),
        "BLOCKING_EXPECTED_RELEASE": lease.get("EXPECTED_RELEASE"),
        "BLOCKING_RUN": lease.get("RUN_ID"),
        "OWNER": lease.get("OWNER"),
        "ROUTINE": lease.get("ROUTINE"),
        "RUN_ID": lease.get("RUN_ID"),
        "ACQUIRED_AT": lease.get("ACQUIRED_AT"),
        "EXPECTED_RELEASE": lease.get("EXPECTED_RELEASE"),
        "PURPOSE": lease.get("PURPOSE"),
        "held_seconds": held,
        "BLOCKING_HELD_SECONDS": held if held is not None else "unknown",
        "WAITING_ROUTINES": list(lease.get("WAITING_ROUTINES") or []),
        "PRIORITY_DECISION": lease.get("PRIORITY_DECISION") or "active_authoritative_lease",
    }


def _enqueue(lease: dict[str, Any], owner: str) -> list:
    waiting = list(lease.get("WAITING_ROUTINES") or [])
    if owner not in waiting:
        waiting.append(owner)
    return waiting


def acquire(
    owner: str,
    *,
    now: Optional[datetime] = None,
    purpose: str = "live_facebook",
    routine: str = "",
    run_id: str = "",
    pid: Optional[int] = None,
    terminal_state_path: str = "",
    scheduled_slot_id: str = "",
    scheduled_for: Any = None,
    actual_run_id: str = "",
    actual_start: str = "",
    direct_reply_in_progress: bool = False,
) -> dict[str, Any]:
    """
    Take the lease only when it is free, stale, or held by an offline reporter.
    Does not steal a live Watcher, Fresh SHOW, resolution, or Page session.
    Does not open or kill Chrome.

    If the lease is already held, the refusal names that authoritative lease.
    It does not guess an owner. A late :48 Watcher does not take a free lease
    during the same hour's Fresh SHOW window; the queue records that decision.
    """
    moment = _now(now)
    if owner in OFFLINE_OWNERS:
        return {
            "acquired": False,
            "reason": "reporting_runs_from_artifacts_live_browser_not_taken",
            "owner": owner,
        }
    if owner not in PRIORITIES:
        return {"acquired": False, "reason": "unknown_owner", "owner": owner}
    if owner in RUN_ID_REQUIRED_OWNERS and not str(run_id or "").strip():
        return {
            "acquired": False,
            "reason": "run_id_required",
            "owner": owner,
            "RUN_ID": None,
        }

    pid, pid_note = _sanitize_owner_pid(pid)

    def mutate(lease: dict[str, Any]):
        lease, recovered = _recover_if_stale(lease, moment)
        late_watcher = owner == "conversation_watcher" and _watcher_acquire_late(scheduled_for, moment)
        due_page = _page_slot_due(moment) if late_watcher else None
        if late_watcher and due_page is not None and not direct_reply_in_progress:
            waiting = _enqueue(lease, owner)
            lease = dict(lease)
            lease["WAITING_ROUTINES"] = waiting
            if not _active(lease, moment):
                lease["PRIORITY_DECISION"] = "late_watcher_yields_due_page_slot"
            row = {
                "recorded_at": _iso(moment),
                "OWNER": owner,
                "ROUTINE": routine or owner,
                "RUN_ID": run_id or None,
                "reason": "late_watcher_yields_due_page_slot",
                "page_slot": _iso(due_page),
            }
            _append_log("RESERVATION_SKIPS", row)
            return lease, {
                "acquired": False,
                "reason": "late_watcher_yields_due_page_slot",
                "PRIORITY_DECISION": "late_watcher_yields_due_page_slot",
                "page_slot": _iso(due_page),
                "WAITING_ROUTINES": waiting,
                "LEASE_REQUEST_AT": _iso(moment),
                "stale_recovered": recovered,
                "OWNER": lease.get("OWNER"),
                "direct_reply_in_progress": False,
            }
        reservation = _reservation_decision(owner, moment)
        if (
            reservation
            and reservation.get("action") == "skip"
            and not (late_watcher and direct_reply_in_progress and due_page is not None)
        ):
            waiting = _enqueue(lease, owner)
            lease = dict(lease)
            lease["WAITING_ROUTINES"] = waiting
            if not _active(lease, moment):
                lease["PRIORITY_DECISION"] = reservation["reason"]
            row = {
                "recorded_at": _iso(moment),
                "OWNER": owner,
                "ROUTINE": routine or owner,
                "RUN_ID": run_id or None,
                "reason": reservation["reason"],
                "WATCHER_CYCLE_SKIPPED_FOR_PAGE_PUBLISH": owner == "conversation_watcher",
                "reservation_start": reservation.get("reservation_start"),
                "reservation_slot": reservation.get("reservation_slot"),
                "reservation_end": reservation.get("reservation_end"),
                "TIME_UNTIL_NEXT_PUBLISH_RESERVATION_SECONDS": reservation.get("TIME_UNTIL_NEXT_PUBLISH_RESERVATION_SECONDS"),
            }
            _append_log("RESERVATION_SKIPS", row)
            return lease, {
                "acquired": False,
                "reason": reservation["reason"],
                "PRIORITY_DECISION": reservation["reason"],
                "WATCHER_CYCLE_SKIPPED_FOR_PAGE_PUBLISH": owner == "conversation_watcher",
                "reservation_start": reservation.get("reservation_start"),
                "reservation_slot": reservation.get("reservation_slot"),
                "reservation_end": reservation.get("reservation_end"),
                "TIME_UNTIL_NEXT_PUBLISH_RESERVATION_SECONDS": reservation.get("TIME_UNTIL_NEXT_PUBLISH_RESERVATION_SECONDS"),
                "WAITING_ROUTINES": waiting,
                "LEASE_REQUEST_AT": _iso(moment),
                "stale_recovered": recovered,
                "OWNER": lease.get("OWNER"),
            }
        shorten_minutes = reservation.get("max_hold_minutes") if reservation else None
        if owner in OFFLINE_OWNERS or MAX_HOLD_MINUTES[owner] <= 0:
            return lease, {
                "acquired": False,
                "reason": "reporting_runs_from_artifacts_live_browser_not_taken",
                "owner": owner,
                "OWNER": lease.get("OWNER"),
                "held_seconds": _held_seconds(lease, moment) if lease.get("OWNER") else None,
                "stale_recovered": recovered,
            }
        if _active(lease, moment) and lease.get("OWNER") not in {None, owner}:
            if lease.get("OFFLINE_CAPABLE") or lease.get("OWNER") in OFFLINE_OWNERS:
                released = lease.get("OWNER")
                held = _held_seconds(lease, moment)
                _append_log("RELEASES", {
                    "OWNER": released,
                    "ROUTINE": lease.get("ROUTINE"),
                    "RUN_ID": lease.get("RUN_ID"),
                    "ACQUIRED_AT": lease.get("ACQUIRED_AT"),
                    "EXPECTED_RELEASE": lease.get("EXPECTED_RELEASE"),
                    "PURPOSE": lease.get("PURPOSE"),
                    "RELEASED_AT": _iso(moment),
                    "how": "released_offline_owner",
                })
                lease = _grant(
                    owner, moment, purpose,
                    routine=routine, run_id=run_id, pid=pid,
                    terminal_state_path=terminal_state_path, previous=lease,
                    scheduled_slot_id=scheduled_slot_id,
                    scheduled_for=scheduled_for,
                    actual_run_id=actual_run_id,
                    actual_start=actual_start,
                    priority_decision="released_offline_owner",
                )
                return lease, {
                    "acquired": True,
                    "reason": "released_offline_owner",
                    "released_owner": released,
                    "held_seconds": held,
                    "EXPECTED_RELEASE": lease["EXPECTED_RELEASE"],
                    "RUN_ID": lease["RUN_ID"],
                    "ROUTINE": lease["ROUTINE"],
                    "SCHEDULED_SLOT_ID": lease.get("SCHEDULED_SLOT_ID"),
                    "ACTUAL_RUN_ID": lease.get("ACTUAL_RUN_ID"),
                    "LEASE_REQUEST_AT": lease.get("LEASE_REQUEST_AT"),
                    "PRIORITY_DECISION": lease.get("PRIORITY_DECISION"),
                }
            waiting = _enqueue(lease, owner)
            lease = dict(lease)
            lease["WAITING_ROUTINES"] = waiting
            lease["PRIORITY_DECISION"] = "active_authoritative_lease"
            blocked = _blocking_from(lease, moment)
            blocked.update({
                "acquired": False,
                "reason": "held_by_live_owner",
                "stale_recovered": recovered,
            })
            return lease, blocked
        fresh_due = None
        if owner == "conversation_watcher":
            fresh_due = _late_watcher_fresh_window(scheduled_for, moment)
        if fresh_due is not None:
            waiting = _enqueue(lease, owner)
            lease = dict(lease)
            lease["WAITING_ROUTINES"] = waiting
            lease["PRIORITY_DECISION"] = "late_watcher_yields_fresh_show_slot_window"
            return lease, {
                "acquired": False,
                "reason": "late_watcher_yields_fresh_show_slot_window",
                "PRIORITY_DECISION": "late_watcher_yields_fresh_show_slot_window",
                "WAITING_ROUTINES": waiting,
                "LEASE_REQUEST_AT": _iso(moment),
                "fresh_show_due": _iso(fresh_due),
                "SCHEDULED_SLOT_ID": scheduled_slot_id or None,
                "ACTUAL_RUN_ID": actual_run_id or None,
                "stale_recovered": recovered,
            }
        waiting = list(lease.get("WAITING_ROUTINES") or [])
        yielded = lease.get("PRIORITY_DECISION") == "late_watcher_yields_fresh_show_slot_window"
        if (
            owner == "fresh_show"
            and "conversation_watcher" in waiting
            and not yielded
        ):
            waiting = _enqueue(lease, owner)
            lease = dict(lease)
            lease["WAITING_ROUTINES"] = waiting
            lease["PRIORITY_DECISION"] = "watcher_priority_over_waiting_fresh_show"
            return lease, {
                "acquired": False,
                "reason": "priority_queue",
                "PRIORITY_DECISION": "watcher_priority_over_waiting_fresh_show",
                "WAITING_ROUTINES": waiting,
                "LEASE_REQUEST_AT": _iso(moment),
                "stale_recovered": recovered,
            }
        if owner == "fresh_show" and "conversation_watcher" in waiting and yielded:
            decision = "fresh_show_granted_after_late_watcher_yield"
            keep = [name for name in waiting if name != "fresh_show"]
        elif owner == "conversation_watcher" and "fresh_show" in waiting:
            decision = "watcher_priority_over_waiting_fresh_show"
            keep = [name for name in waiting if name != "conversation_watcher"]
        else:
            decision = "granted" if not recovered else "granted_after_stale_recovery"
            keep = [name for name in waiting if name != owner]
        lease = _grant(
            owner, moment, purpose,
            routine=routine, run_id=run_id, pid=pid,
            terminal_state_path=terminal_state_path, previous=lease,
            scheduled_slot_id=scheduled_slot_id,
            scheduled_for=scheduled_for,
            actual_run_id=actual_run_id,
            actual_start=actual_start,
            keep_waiting=keep,
            priority_decision=decision,
            max_hold_minutes=shorten_minutes,
            direct_reply_in_progress=direct_reply_in_progress,
        )
        return lease, {
            "acquired": True,
            "HOLD_SHORTENED_FOR_PUBLISH_RESERVATION": shorten_minutes is not None,
            "reason": decision if decision in {"granted", "granted_after_stale_recovery"} else decision,
            "OWNER": owner,
            "ROUTINE": lease["ROUTINE"],
            "RUN_ID": lease["RUN_ID"],
            "ACQUIRED_AT": lease["ACQUIRED_AT"],
            "EXPECTED_RELEASE": lease["EXPECTED_RELEASE"],
            "PURPOSE": lease["PURPOSE"],
            "MAX_HOLD_MINUTES": lease["MAX_HOLD_MINUTES"],
            "SCHEDULED_SLOT_ID": lease.get("SCHEDULED_SLOT_ID"),
            "ACTUAL_RUN_ID": lease.get("ACTUAL_RUN_ID"),
            "LEASE_REQUEST_AT": lease.get("LEASE_REQUEST_AT"),
            "WAITING_ROUTINES": lease.get("WAITING_ROUTINES"),
            "PRIORITY_DECISION": lease.get("PRIORITY_DECISION"),
            "LATE_WATCHER": lease.get("LATE_WATCHER"),
            "FACEBOOK_WRITE_IN_PROGRESS": lease.get("FACEBOOK_WRITE_IN_PROGRESS"),
            "stale_recovered": recovered,
        }

    result = _locked(mutate)
    if pid_note and isinstance(result, dict):
        result = dict(result)
        result["PID_NOTE"] = pid_note
        if result.get("acquired"):
            result["PID_SANITIZED"] = True
    return result


def _grant(
    owner: str,
    moment: datetime,
    purpose: str,
    *,
    routine: str,
    run_id: str,
    pid: Optional[int],
    terminal_state_path: str,
    previous: dict[str, Any],
    scheduled_slot_id: str = "",
    scheduled_for: Any = None,
    actual_run_id: str = "",
    actual_start: str = "",
    keep_waiting: Optional[list] = None,
    priority_decision: Optional[str] = None,
    max_hold_minutes: Optional[int] = None,
    direct_reply_in_progress: bool = False,
) -> dict[str, Any]:
    minutes = max_hold_minutes if max_hold_minutes is not None else MAX_HOLD_MINUTES[owner]
    minutes, late_watcher = _watcher_budget_minutes(owner, moment, scheduled_for, minutes)
    due = scheduled_for if isinstance(scheduled_for, datetime) else _parse(scheduled_for)
    started = _parse(actual_start) if actual_start else moment
    return {
        "OWNER": owner,
        "ROUTINE": routine or owner,
        "RUN_ID": run_id or None,
        "ACQUIRED_AT": _iso(moment),
        "EXPECTED_RELEASE": _iso(moment + timedelta(minutes=minutes)),
        "WAITING_ROUTINES": list(keep_waiting or []),
        "PRIORITY": PRIORITIES[owner],
        "PRIORITY_DECISION": priority_decision,
        "OFFLINE_CAPABLE": owner in OFFLINE_OWNERS,
        "PURPOSE": purpose,
        "PID": int(pid) if pid not in (None, "") else None,
        "OWNER_PID": int(pid) if pid not in (None, "") else None,
        "TERMINAL_STATE_PATH": terminal_state_path or None,
        "MAX_HOLD_MINUTES": minutes,
        "RELEASE_REQUESTED": False,
        "RELEASED_AT": None,
        "LAST_RELEASE": previous.get("LAST_RELEASE"),
        "SCHEDULED_SLOT_ID": scheduled_slot_id or None,
        "SCHEDULED_FOR": _iso(due) if due else None,
        "ACTUAL_RUN_ID": actual_run_id or None,
        "ACTUAL_START": _iso(started) if started else None,
        "LEASE_REQUEST_AT": _iso(moment),
        "FACEBOOK_WRITE_IN_PROGRESS": bool(direct_reply_in_progress) if owner == "conversation_watcher" else False,
        "LATE_WATCHER": late_watcher,
    }


def release(owner: str, *, now: Optional[datetime] = None) -> dict[str, Any]:
    moment = _now(now)

    def mutate(lease: dict[str, Any]):
        lease, recovered = _recover_if_stale(lease, moment)
        if lease.get("OWNER") not in {None, owner}:
            return lease, {
                "released": False,
                "reason": "not_owner",
                "OWNER": lease.get("OWNER"),
                "RUN_ID": lease.get("RUN_ID"),
                "held_seconds": _held_seconds(lease, moment),
                "stale_recovered": recovered,
            }
        if not lease.get("OWNER"):
            return lease, {
                "released": True,
                "owner": owner,
                "held_seconds": 0,
                "reason": "already_clear",
                "RELEASED_AT": (lease.get("LAST_RELEASE") or {}).get("RELEASED_AT"),
                "stale_recovered": recovered,
            }
        held = _held_seconds(lease, moment) if lease.get("OWNER") else 0
        released_at = _iso(moment)
        row = {
            "OWNER": lease.get("OWNER"),
            "ROUTINE": lease.get("ROUTINE"),
            "RUN_ID": lease.get("RUN_ID"),
            "ACQUIRED_AT": lease.get("ACQUIRED_AT"),
            "EXPECTED_RELEASE": lease.get("EXPECTED_RELEASE"),
            "PURPOSE": lease.get("PURPOSE"),
            "RELEASED_AT": released_at,
            "held_seconds": held,
            "how": "release",
        }
        _append_log("RELEASES", row)
        cleared = _clear_hold(lease, moment, how="release")
        return cleared, {
            "released": True,
            "owner": owner,
            "OWNER": owner,
            "ROUTINE": row["ROUTINE"],
            "RUN_ID": row["RUN_ID"],
            "ACQUIRED_AT": row["ACQUIRED_AT"],
            "EXPECTED_RELEASE": row["EXPECTED_RELEASE"],
            "PURPOSE": row["PURPOSE"],
            "held_seconds": held,
            "RELEASED_AT": released_at,
        }

    return _locked(mutate)


def prepare_fresh_show(
    *,
    now: Optional[datetime] = None,
    due: Optional[datetime] = None,
    slot: str = "",
) -> dict[str, Any]:
    """
    Decide run, one bounded wait, or SKIPPED_BUSY before Fresh SHOW connects.
    Offline owners are released. A live Watcher or time-sensitive reply is
    waited on only inside the bound. Other live owners are not stolen.
    """
    moment = _now(now)
    due_at = _now(due) if due else moment

    def mutate(lease: dict[str, Any]):
        lease, recovered = _recover_if_stale(lease, moment)
        view = _view(lease, moment)
        if due and moment > due_at + SAFE_SLOT_WINDOW and view["active"]:
            return lease, _skip(lease, view, "outside_safe_slot_window", slot, moment)
        if not view["active"]:
            return lease, {
                "action": "run",
                "reason": "lease_free_or_expired" if not recovered else "stale_recovered",
                "slot": slot,
                "previous_owner": None if not recovered else (recovered or {}).get("OWNER"),
                "wait_seconds": 0,
                "stale_recovered": recovered,
            }
        if view["OFFLINE_CAPABLE"] or lease.get("OWNER") in OFFLINE_OWNERS:
            released = lease.get("OWNER")
            held = view["held_seconds"]
            _append_log("RELEASES", {
                "OWNER": released,
                "ROUTINE": lease.get("ROUTINE"),
                "RUN_ID": lease.get("RUN_ID"),
                "ACQUIRED_AT": lease.get("ACQUIRED_AT"),
                "EXPECTED_RELEASE": lease.get("EXPECTED_RELEASE"),
                "PURPOSE": lease.get("PURPOSE"),
                "RELEASED_AT": _iso(moment),
                "how": "released_offline_owner",
            })
            return _clear_hold(lease, moment, how="released_offline_owner"), {
                "action": "run",
                "reason": "released_offline_owner",
                "released_owner": released,
                "held_seconds": held,
                "slot": slot,
                "wait_seconds": 0,
            }
        if lease.get("OWNER") == "fresh_show":
            return lease, _skip(lease, view, "fresh_show_already_holds_lease_no_second_scan", slot, moment)
        expected = _parse(lease.get("EXPECTED_RELEASE"))
        if expected is None:
            return lease, _skip(lease, view, "lease_held_past_wait_bound", slot, moment)
        remaining = expected - moment
        window_left = (due_at + SAFE_SLOT_WINDOW) - moment
        can_wait = (
            remaining <= FRESH_SHOW_WAIT_FOR_WATCHER
            and remaining <= window_left
            and remaining.total_seconds() > 0
        )
        if can_wait and (lease.get("PRIORITY") or 99) <= 2:
            waiting = list(lease.get("WAITING_ROUTINES") or [])
            if "fresh_show" not in waiting:
                waiting.append("fresh_show")
            lease = dict(lease)
            lease["WAITING_ROUTINES"] = waiting
            lease["RELEASE_REQUESTED"] = True
            wait_seconds = int(remaining.total_seconds()) + 2
            return lease, {
                "action": "wait",
                "reason": "watcher_or_reply_finishing",
                "wait_seconds": wait_seconds,
                "wait_bound_seconds": int(FRESH_SHOW_WAIT_FOR_WATCHER.total_seconds()),
                "OWNER": view["OWNER"],
                "ROUTINE": view["ROUTINE"],
                "RUN_ID": view["RUN_ID"],
                "BLOCKING_OWNER": view["OWNER"],
                "BLOCKING_RUN": view["RUN_ID"],
                "ACQUIRED_AT": view["ACQUIRED_AT"],
                "EXPECTED_RELEASE": view["EXPECTED_RELEASE"],
                "held_seconds": view["held_seconds"],
                "slot": slot,
                "WAITING_ROUTINES": waiting,
                "LEASE_REQUEST_AT": _iso(moment),
                "PRIORITY_DECISION": "watcher_or_reply_still_inside_wait_bound",
                "BLOCKING_SCHEDULED_SLOT_ID": view.get("SCHEDULED_SLOT_ID"),
                "BLOCKING_ACTUAL_RUN_ID": view.get("ACTUAL_RUN_ID") or view.get("RUN_ID"),
                "BLOCKING_EXPECTED_RELEASE": view.get("EXPECTED_RELEASE"),
            }
        return lease, _skip(lease, view, "lease_held_past_wait_bound", slot, moment)

    return _locked(mutate)


def _skip(lease: dict[str, Any], view: dict[str, Any], reason: str, slot: str, requested_at: Optional[datetime] = None) -> dict[str, Any]:
    """SKIPPED_BUSY only when the lease view is an active authoritative hold.

    If nothing authoritative is held, the state is UNREGISTERED_BROWSER_HOLD.
    The owner is not guessed.
    """
    moment = _now(requested_at)
    if not view.get("active") or not view.get("OWNER"):
        return {
            "action": "skip",
            "state": "UNREGISTERED_BROWSER_HOLD",
            "reason": "UNREGISTERED_BROWSER_HOLD",
            "OWNER": None,
            "BLOCKING_OWNER": None,
            "BLOCKING_SCHEDULED_SLOT_ID": None,
            "BLOCKING_ACTUAL_RUN_ID": None,
            "BLOCKING_RUN": None,
            "BLOCKING_ACQUIRED_AT": None,
            "BLOCKING_EXPECTED_RELEASE": None,
            "ACQUIRED_AT": None,
            "EXPECTED_RELEASE": None,
            "LEASE_REQUEST_AT": _iso(moment),
            "held_seconds": None,
            "HELD_DURATION_SECONDS": "unknown",
            "BLOCKING_HELD_SECONDS": "unknown",
            "WAITING_ROUTINES": list(view.get("WAITING_ROUTINES") or []),
            "PRIORITY_DECISION": "no_authoritative_lease",
            "slot": slot,
            "wait_seconds": 0,
        }
    owner = view.get("OWNER")
    held = view.get("held_seconds")
    return {
        "action": "skip",
        "state": "SKIPPED_BUSY",
        "reason": reason,
        "OWNER": owner,
        "ROUTINE": view.get("ROUTINE"),
        "RUN_ID": view.get("RUN_ID"),
        "BLOCKING_OWNER": owner,
        "BLOCKING_SCHEDULED_SLOT_ID": view.get("SCHEDULED_SLOT_ID"),
        "BLOCKING_ACTUAL_RUN_ID": view.get("ACTUAL_RUN_ID") or view.get("RUN_ID"),
        "BLOCKING_RUN": view.get("RUN_ID"),
        "ACQUIRED_AT": view.get("ACQUIRED_AT"),
        "EXPECTED_RELEASE": view.get("EXPECTED_RELEASE"),
        "BLOCKING_ACQUIRED_AT": view.get("ACQUIRED_AT"),
        "BLOCKING_EXPECTED_RELEASE": view.get("EXPECTED_RELEASE"),
        "PURPOSE": lease.get("PURPOSE"),
        "held_seconds": held,
        "HELD_DURATION_SECONDS": held if held is not None else "unknown",
        "BLOCKING_HELD_SECONDS": held if held is not None else "unknown",
        "LEASE_REQUEST_AT": _iso(moment),
        "WAITING_ROUTINES": list(view.get("WAITING_ROUTINES") or []),
        "PRIORITY_DECISION": "active_authoritative_lease",
        "slot": slot,
        "wait_seconds": 0,
    }


def status(*, now: Optional[datetime] = None) -> dict[str, Any]:
    moment = _now(now)

    def mutate(lease: dict[str, Any]):
        lease, recovered = _recover_if_stale(lease, moment)
        view = _view(lease, moment)
        view["path"] = str(lease_path())
        view["stale_recovered"] = recovered
        view["stale_recovery_active"] = True
        view["stale_margin_seconds"] = int(STALE_MARGIN.total_seconds())
        return lease, view

    return _locked(mutate)


def mark_facebook_write(owner: str, active: bool, *, now: Optional[datetime] = None) -> dict[str, Any]:
    """Record that this owner is or is not in the middle of a Facebook write. Does not open Facebook."""
    moment = _now(now)

    # Controller / write-hold fence: never arm write-in-progress when writes are held.
    if active:
        try:
            from pathlib import Path
            import json as _json

            lock_path = Path(r"D:\CardScanRRuntime\handoff\CONTROLLER_LOCK.json")
            hold_path = Path(r"D:\CardScanRRuntime\facebook\state\FACEBOOK_WRITE_HOLD.json")
            cfg_path = Path(r"D:\CardScanR-Ops\facebook_coordinator\windows_config.json")
            active_ctrl = "NONE"
            writers = False
            hold_active = True
            if lock_path.is_file():
                lock = _json.loads(lock_path.read_text(encoding="utf-8-sig"))
                active_ctrl = str(lock.get("activeController") or "NONE").upper()
                writers = bool((lock.get("safety") or {}).get("writersEnabled"))
            if cfg_path.is_file():
                cfg = _json.loads(cfg_path.read_text(encoding="utf-8"))
                writers = writers or bool(cfg.get("writersEnabled"))
                active_ctrl = str(cfg.get("activeController") or active_ctrl).upper()
            if hold_path.is_file():
                hold = _json.loads(hold_path.read_text(encoding="utf-8-sig"))
                hold_active = hold.get("facebookWriteHold") == "ACTIVE" or hold.get(
                    "level"
                ) == "L0_READ_ONLY"
            if active_ctrl not in {"GROK", "CURSOR"} or not writers or hold_active:
                return {
                    "updated": False,
                    "reason": "write_guard_blocked",
                    "activeController": active_ctrl,
                    "writersEnabled": writers,
                    "writeHoldActive": hold_active,
                    "OWNER": None,
                }
        except Exception as exc:
            return {
                "updated": False,
                "reason": f"write_guard_error:{type(exc).__name__}",
                "OWNER": None,
            }

    def mutate(lease: dict[str, Any]):
        if lease.get("OWNER") != owner:
            return lease, {"updated": False, "reason": "not_owner", "OWNER": lease.get("OWNER")}
        updated = dict(lease)
        updated["FACEBOOK_WRITE_IN_PROGRESS"] = bool(active)
        updated["WRITE_FLAG_AT"] = _iso(moment)
        return updated, {
            "updated": True,
            "OWNER": owner,
            "FACEBOOK_WRITE_IN_PROGRESS": bool(active),
            "WRITE_FLAG_AT": updated["WRITE_FLAG_AT"],
        }

    return _locked(mutate)


def main() -> None:
    parser = argparse.ArgumentParser(description="Facebook browser lease")
    parser.add_argument(
        "command",
        choices=["acquire", "release", "status", "prepare-fresh-show", "recover-stale", "mark-write"],
    )
    parser.add_argument("--owner", default="")
    parser.add_argument("--purpose", default="live_facebook")
    parser.add_argument("--routine", default="")
    parser.add_argument("--run-id", default="")
    parser.add_argument("--pid", type=int, default=0, help="Long-lived holder PID only. Never pass $$ of the acquire shell; omit for computerUse wakes.")
    parser.add_argument("--terminal-state", default="")
    parser.add_argument("--slot", default="")
    parser.add_argument("--due", default="")
    parser.add_argument("--now", default="")
    parser.add_argument("--scheduled-slot-id", default="")
    parser.add_argument("--scheduled-for", default="")
    parser.add_argument("--actual-run-id", default="")
    parser.add_argument("--actual-start", default="")
    parser.add_argument("--direct-reply-in-progress", action="store_true")
    parser.add_argument("--write-active", default="")
    args = parser.parse_args()
    moment = _parse(args.now) if args.now else None
    if args.command == "status":
        print(json.dumps(status(now=moment), indent=2))
        return
    if args.command == "recover-stale":
        print(json.dumps(status(now=moment), indent=2))
        return
    if args.command == "acquire":
        if not args.owner:
            raise SystemExit("acquire needs --owner")
        print(json.dumps(acquire(
            args.owner,
            now=moment,
            purpose=args.purpose,
            routine=args.routine,
            run_id=args.run_id,
            pid=args.pid or None,
            terminal_state_path=args.terminal_state,
            scheduled_slot_id=args.scheduled_slot_id,
            scheduled_for=args.scheduled_for,
            actual_run_id=args.actual_run_id,
            actual_start=args.actual_start,
            direct_reply_in_progress=args.direct_reply_in_progress,
        ), indent=2))
        return
    if args.command == "mark-write":
        if not args.owner:
            raise SystemExit("mark-write needs --owner")
        active = str(args.write_active).lower() in {"1", "true", "yes", "active"}
        print(json.dumps(mark_facebook_write(args.owner, active, now=moment), indent=2))
        return
    if args.command == "release":
        if not args.owner:
            raise SystemExit("release needs --owner")
        print(json.dumps(release(args.owner, now=moment), indent=2))
        return
    due = _parse(args.due) if args.due else None
    print(json.dumps(prepare_fresh_show(now=moment, due=due, slot=args.slot), indent=2))


if __name__ == "__main__":
    main()
