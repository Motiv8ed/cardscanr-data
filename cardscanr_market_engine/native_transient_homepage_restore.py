"""Restore a normal homepage once after an exact expired HTTP 5xx outage.

This is UI housekeeping, not a recovery probe. It cannot submit a search,
change marketplace state, clear a hold, override pacing, or authorize a worker.
"""
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path

from .control_plane_incidents import list_active_incidents
from .ebay_browser_work_gate import evaluate_ebay_browser_work_gate
from .native_au_pricing_recovery import (
    _matches_expired_transient_incident, _now, _reviewed_state,
    _reviewed_transient_error_page, _verify_browser, reviewed_browser_identity,
)
from .native_local_fault_hold import read_hold
from .native_windows_pricing_browser import browser_lock
from .providers.desktop_win32_ebay_nav import _HOME, _page_socket, _read, document_http_status
from .providers.post_sold_capture_cdp import DirectCdpSession
from .native_browser_recovery_status import classify_recovered_interface

def eligible_incident(gate, probe, incidents, *, now):
    """Only an attributable expired server outage, never 4xx or ambiguous errors."""
    if (gate.market != "AU" or gate.allowed or not gate.state_integrity_ok
            or gate.active_challenge_count or gate.probe_in_flight
            or gate.cooldown is not None or gate.availability_state != "PROBE_REQUIRED"
            or not probe.allowed or not probe.state_integrity_ok
            or probe.active_challenge_count or probe.probe_in_flight):
        return None
    candidates = []
    for item in incidents:
        iid = item.get("incidentId")
        evidence = item.get("evidence") or {}
        http = evidence.get("documentHttpStatus")
        if (not isinstance(iid, str) or not iid or type(http) is not int or not 500 <= http <= 599):
            continue
        if _matches_expired_transient_incident(item, iid, gate.availability or {}, now=now):
            candidates.append(item)
    return candidates[0] if len(candidates) == 1 else None

def _eligible_now():
    return eligible_incident(evaluate_ebay_browser_work_gate(market="AU"),
        evaluate_ebay_browser_work_gate(market="AU", for_probe=True),
        list_active_incidents(market="AU"), now=_now())

def restore_expired_transient_homepage(*, receipt_dir: Path, local_hold_path: Path):
    """One bounded attempt per incident across worker restarts, no new searches."""
    if read_hold(local_hold_path) is not None:
        return {"status": "LOCAL_HOLD"}
    incident = _eligible_now()
    if incident is None:
        return {"status": "NOT_ELIGIBLE"}
    iid = incident["incidentId"]
    receipt = receipt_dir / (hashlib.sha256(iid.encode()).hexdigest()+".jsonl")
    if receipt.exists():
        return {"status": "ALREADY_ATTEMPTED"}
    with browser_lock():
        baseline = _reviewed_state()
        if _eligible_now() != incident or read_hold(local_hold_path) is not None:
            return {"status": "GATE_CHANGED"}
        identity = reviewed_browser_identity()
        expires = _now()+timedelta(minutes=1)
        target, page = _read(identity["targetId"])
        _verify_browser(identity, expires, target)
        if classify_recovered_interface(page)["normalSearchInterface"]:
            return {"status": "ALREADY_NORMAL"}
        # Current document and persisted incident must both be genuine 5xx.
        if not _reviewed_transient_error_page(identity, expires):
            return {"status": "NOT_SERVER_ERROR_PAGE"}
        if document_http_status(page) != incident["evidence"]["documentHttpStatus"]:
            return {"status": "STATUS_MISMATCH"}
        _, socket = _page_socket(target)
        session = DirectCdpSession(socket, timeout=4, suppress_origin=True)
        try:
            history = session.call("Page.getNavigationHistory", timeout=4)
            index = history.get("currentIndex")
            entries = history.get("entries")
            if type(index) is not int or not isinstance(entries, list) or not 0 < index < len(entries):
                return {"status": "NO_PRIOR_PAGE"}
            prior = entries[index-1]
            # Never revisit a prior search URL. Only the plain AU homepage.
            if not isinstance(prior, dict) or prior.get("url") != _HOME or type(prior.get("id")) is not int:
                return {"status": "PRIOR_PAGE_NOT_HOMEPAGE"}
            if not _reviewed_transient_error_page(identity, expires):
                return {"status": "PAGE_CHANGED"}
            if (session.call("Page.getNavigationHistory", timeout=4) != history
                    or _reviewed_state() != baseline or _eligible_now() != incident
                    or read_hold(local_hold_path) is not None):
                return {"status": "GATE_OR_HISTORY_CHANGED"}
            receipt_dir.mkdir(parents=True, exist_ok=True)
            try:
                stream = receipt.open("x", encoding="utf-8")
            except FileExistsError:
                return {"status": "ALREADY_ATTEMPTED"}
            with stream:
                def write(status):
                    stream.write(json.dumps({"status":status,"incidentId":iid,"searchSubmitted":False})+"\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                write("CLAIMED")
                _verify_browser(identity, expires, target)
                if _reviewed_state() != baseline or _eligible_now() != incident or read_hold(local_hold_path) is not None:
                    write("GATE_CHANGED")
                    return {"status": "GATE_CHANGED"}
                # Sole action, after a durable receipt. No retries even on timeout.
                session.call("Page.navigateToHistoryEntry", {"entryId":prior["id"]}, timeout=4)
                write("BACK_DISPATCHED")
                import time
                deadline = time.monotonic()+12
                status = "BACK_UNVERIFIED"
                while time.monotonic() < deadline:
                    if _reviewed_state() != baseline or _eligible_now() != incident:
                        status = "GATE_CHANGED"
                        break
                    _, after = _read(target)
                    _verify_browser(identity, expires, target)
                    info = classify_recovered_interface(after)
                    if after.get("url") == _HOME and info["backForwardInterfaceRestored"]:
                        status = "HOMEPAGE_RESTORED"
                        break
                    if info["documentHttpStatus"] in (401,403,429) or info["interfaceReason"] in ("CHALLENGE_REQUIRED","EBAY_DOCUMENT_HTTP_ERROR"):
                        status = "ACCESS_RESTRICTION"
                        break
                    time.sleep(.5)
                write(status)
                return {"status":status,"searchSubmitted":False,"gateUnchanged":_reviewed_state()==baseline}
        finally:
            session.close()
