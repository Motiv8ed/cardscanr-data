"""Observe a held native pricing browser without submitting or resuming searches.

Run independently of the pricing worker so a disabled worker can still report
a recovered interface. An observed HTTP 200 never resolves a 403 incident.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from .continuous_worker_policy import classify_continuous_gate
from .challenge_incident_evidence import describe_incident_evidence
from .control_plane_incidents import get_incident
from .native_browser_recovery_status import inspect_native_browser_recovery

ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "reports" / "runtime" / "native_pricing_recovery_observer.json"


def utc_now():
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def prepare_403_review(incident_id, incident):
    """Create a privacy-bounded, read-only support handoff, never authorization."""
    evidence = incident.get("evidence") or {}
    iid = incident_id if isinstance(incident_id, str) and re.fullmatch(r"cpi_[0-9a-f]{16}", incident_id) else None
    raw_time = incident.get("recordedAt")
    recorded = None
    if isinstance(raw_time, str) and len(raw_time) <= 40:
        try:
            dt = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
            if dt.tzinfo is not None:
                recorded = dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        except (ValueError, OverflowError):
            pass
    return {
        "incidentId": iid,
        "recordedAtUtc": recorded,
        "documentHttpStatus": 403,
        "observedFailureKind": describe_incident_evidence(evidence),
        "market": "AU",
        "requiredEvidence": "PROVIDER_CONFIRMATION_AUTOMATED_ACCESS_RESTORED_FOR_AFFECTED_WORKFLOW",
    }


def observe(*, gate_reader=classify_continuous_gate, inspect=inspect_native_browser_recovery, incident_reader=get_incident):
    """Only inspect during a verified AU protective hold; never launch Chrome."""
    out = {
        "schema": "native-pricing-recovery-observer-v1",
        "checkedAtUtc": utc_now(),
        "readOnly": True,
        "searchSubmitted": False,
        "restartAuthorized": False,
        "interfaceRestored": False,
        "status": "GATE_UNVERIFIED",
    }
    try:
        gate = gate_reader(market="AU")
        out["availabilityState"] = gate.get("availabilityState")
        out["activeChallengeCount"] = gate.get("activeChallenges")
        if not gate.get("stateIntegrityOk"):
            return out
        if gate.get("gate", {}).get("allowed"):
            out["status"] = "NORMAL_GATE_OPEN"
            return out
        if gate.get("workerState") != "HARD_STOP" or not gate.get("activeChallenges"):
            out["status"] = "OTHER_HOLD"
            return out
        before_ids = gate.get("gate", {}).get("activeChallengeIds")
        if not before_ids:
            return out
        kinds = set()
        denial_reviews = []
        for incident_id in before_ids[:32]:
            incident = incident_reader(incident_id) or {}
            evidence = incident.get("evidence") or {}
            kinds.add(describe_incident_evidence(evidence))
            if evidence.get("documentHttpStatus") == 403:
                denial_reviews.append(prepare_403_review(incident_id, incident))
        out["observedFailureKinds"] = sorted(kinds)
        out["accountWideRestrictionProven"] = False
        view = inspect()
        after = gate_reader(market="AU")
        if (not after.get("stateIntegrityOk") or after.get("gate", {}).get("allowed")
                or after.get("gate", {}).get("activeChallengeIds") != before_ids
                or view.get("ordinaryGateAllowedBefore") or view.get("ordinaryGateAllowedAfter")
                or view.get("activeChallengeCount") != gate.get("activeChallenges")):
            out["status"] = "GATE_CHANGED_DURING_OBSERVATION"
            return out
        status = view.get("documentHttpStatus")
        out["documentHttpStatus"] = status if type(status) is int and 100 <= status <= 599 else None
        nav = view.get("documentNavigationType")
        out["documentNavigationType"] = nav if nav in ("navigate","reload","back_forward","prerender") else None
        if denial_reviews:
            out["accessDenialReview"] = {
                "stage": "ACCESS_RESTORATION_VERIFICATION_REQUIRED",
                "incidents": denial_reviews,
                "browserRestored": view.get("normalSearchInterface") is True and out["documentHttpStatus"] == 200,
                "accessRestorationVerified": False,
                "nextAction": "OBTAIN_PROVIDER_CONFIRMATION_FOR_DENIED_AUTOMATED_ACCESS",
                "afterVerifiedReconciliation": "EXISTING_OWNER_REVIEWED_SINGLE_PROBE",
            }
        if view.get("normalSearchInterface") is True and out["documentHttpStatus"] == 200:
            out.update(status="INTERFACE_RESTORED_ACCESS_REVIEW_REQUIRED",interfaceRestored=True)
            if kinds == {"HTTP_403_CAUSE_UNDETERMINED"}:
                out["reviewReason"] = "PRIOR_HTTP_403_CAUSE_UNDETERMINED_INTERFACE_NOW_NORMAL"
        elif out["documentHttpStatus"] == 403:
            out["status"] = "ACCESS_DENIED_PAGE_PRESENT"
        else:
            out["status"] = "INTERFACE_NOT_VERIFIED"
    except Exception as exc:
        out["status"] = "OBSERVATION_UNAVAILABLE"
        out["errorClass"] = type(exc).__name__
    return out


def publish(path=REPORT, *, observer=observe):
    """Atomic latest report, no credentials, raw URL, body, or unbounded history."""
    path = Path(path)
    result = observer()
    try:
        prior = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        prior = {}
    if not isinstance(prior,dict):
        prior = {}
    if prior.get("status") == result["status"]:
        result["statusSinceUtc"] = prior.get("statusSinceUtc") or result["checkedAtUtc"]
    else:
        result["statusSinceUtc"] = result["checkedAtUtc"]
    path.parent.mkdir(parents=True,exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(mode="w",encoding="utf-8",dir=path.parent,prefix=".native-observer-",delete=False) as f:
            temporary = Path(f.name)
            json.dump(result,f,indent=2)
            f.flush()
        os.replace(temporary,path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return result


if __name__ == "__main__":
    print(json.dumps(publish()))
