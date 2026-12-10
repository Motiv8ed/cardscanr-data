#!/usr/bin/env python3
"""Bounded EN/JA artwork recovery using the existing resolver and catalogue tools.

A fresh in-process snapshot is required before and after work. Reports are
never consumed as input. A CDN binding is not proof of a downloadable image,
and a local recovery is not a public release. No new source permissions or
publication privileges are introduced by this coordinator.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REPORT = ROOT / "reports" / "image_independence"
TOOLS = ROOT / "tools"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tools.verify_en_jp_image_independence_closeout import verify
from contextlib import contextmanager


class Timeout(RuntimeError):
    """Another coordinator holds the local SQLite writer lock."""


@contextmanager
def FileLock(path: str, timeout: int = 0):
    # SQLite releases its operating-system locks after a process crash.
    # This small ledger is separate from every CardScanR catalogue database.
    p = Path(path)
    if p.is_symlink():
        raise ValueError("unsafe_pipeline_lock")
    conn = sqlite3.connect(str(p), timeout=timeout, isolation_level=None)
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            if "locked" in str(exc).lower() or "busy" in str(exc).lower():
                raise Timeout("artwork_pipeline_busy") from exc
            raise
        try:
            yield
        finally:
            conn.rollback()
    finally:
        conn.close()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def run(cmd: list[str]) -> int:
    print("+", " ".join(cmd), flush=True)
    return subprocess.call(cmd, cwd=str(ROOT))


def count(summary: dict, key: str) -> int:
    value = summary.get(key)
    if type(value) is not int or value < 0:
        raise ValueError("invalid_snapshot_count:" + key)
    return value


def assess(snapshot: dict) -> dict:
    """Reject empty/inconsistent snapshots and distinguish bindings from bytes."""
    if not isinstance(snapshot, dict):
        raise ValueError("invalid_snapshot")
    total = count(snapshot, "totalCards")
    hosted = count(snapshot, "hostedCount")
    local = count(snapshot, "localMasterCount")
    missing = count(snapshot, "missingCount")
    en = count(snapshot.get("en") or {}, "total")
    ja = count(snapshot.get("ja") or {}, "total")
    if not en or not ja or en + ja != total:
        raise ValueError("empty_or_incomplete_language_snapshot")
    if hosted > total or local > total or missing != total - hosted:
        raise ValueError("inconsistent_coverage_counts")
    absent_master = count(snapshot, "missingMasterCount")
    absent_display = count(snapshot, "missingDisplayCount")
    hash_mismatch = count(snapshot, "hashMismatchCount")
    if absent_master + absent_display + hash_mismatch != total - local:
        raise ValueError("inconsistent_local_master_counts")
    identity_issues = sum(count(snapshot, k) for k in (
        "duplicateCanonicalCount", "emptyCanonicalCount",
        "duplicatePublicUrlCount", "duplicateHostedKeyCount",
    ))
    gates = snapshot.get("gates")
    required = ("all_hosted_cdn", "no_duplicate_canonicals",
                "no_empty_canonicals", "master_covers_all",
                "hashes_match", "no_duplicate_cdn_mappings", "cdn_reachable")
    if not isinstance(gates, dict) or any(type(gates.get(k)) is not bool for k in required):
        raise ValueError("missing_snapshot_gates")
    if type(snapshot.get("allGatesPassed")) is not bool or snapshot["allGatesPassed"] != all(gates.values()):
        raise ValueError("inconsistent_snapshot_gates")
    if identity_issues or not all(gates[k] for k in (
        "no_duplicate_canonicals", "no_empty_canonicals", "no_duplicate_cdn_mappings",
    )):
        status = "identity_conflict"
    elif hash_mismatch or not gates["hashes_match"]:
        status = "local_integrity_conflict"
    elif missing:
        status = "binding_gaps"
    elif local != total or not gates["master_covers_all"]:
        status = "local_master_gaps"
    elif not gates["all_hosted_cdn"]:
        status = "binding_integrity_conflict"
    else:
        status = "local_coverage_complete"
    return {"status": status, "catalogueCards": total, "cdnBoundCards": hosted,
            "localMasterPresentCards": local, "missingBindings": missing,
            "missingLocalMasters": total - local, "identityIssues": identity_issues,
            "publicRenderVerified": False}


def fresh_snapshot() -> tuple[dict, dict]:
    # Read-only inspection. No backup, report mirror, CDN requests or stale file.
    result = verify(check_cdn=False, cdn_workers=1, hash_master=False)
    summary = result["summary"]
    return summary, assess(summary)


def write_summary(summary: dict) -> None:
    REPORT.mkdir(parents=True, exist_ok=True)
    dest = REPORT / "en_jp_gap_pipeline_summary.json"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8",
                                     dir=REPORT, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(summary, f, indent=2)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            temp.unlink(missing_ok=True)
            raise
    try:
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)
    print(json.dumps(summary, indent=2))


def orchestrate(args: argparse.Namespace, summary: dict) -> int:
    before, assessed = fresh_snapshot()
    summary["detect"] = before
    summary["before"] = assessed
    status = assessed["status"]
    if status == "local_coverage_complete":
        summary["status"] = status
        return 0
    if status != "binding_gaps" or args.report_only:
        summary["status"] = status
        return 2
    # Reuse the resolver. Never retry a nonzero exit or bypass its source policy.
    cmd = [sys.executable, str(TOOLS / "image_independence_multisource_resolver.py"),
           "--skip-hosted", "--limit", str(args.limit), "--concurrency", "2"]
    if args.upload:
        cmd.append("--upload")
    code = run(cmd)
    summary["steps"].append({"step": "resolve_gaps", "exitCode": code})
    if code:
        summary["status"] = "resolve_failed"
        return code
    if args.apply:
        code = run([sys.executable, str(TOOLS / "apply_image_independence_to_catalogue.py")])
        summary["steps"].append({"step": "apply_catalogue", "exitCode": code})
        if code:
            summary["status"] = "apply_failed"
            return code
    # A bounded successful resolver may leave other cards missing.
    after, assessed_after = fresh_snapshot()
    summary["afterSnapshot"] = after
    summary["after"] = assessed_after
    if assessed_after["catalogueCards"] != assessed["catalogueCards"]:
        summary["status"] = "catalogue_count_changed"
        return 2
    summary["newBindings"] = assessed_after["cdnBoundCards"] - assessed["cdnBoundCards"]
    summary["newLocalMasters"] = assessed_after["localMasterPresentCards"] - assessed["localMasterPresentCards"]
    if assessed_after["status"] != "local_coverage_complete":
        summary["status"] = assessed_after["status"]
        return 2
    code = run([sys.executable, "-m", "pytest",
                "tests/test_en_jp_image_independence_regression.py", "-q", "--tb=line"])
    summary["steps"].append({"step": "regression_gate", "exitCode": code})
    summary["status"] = "local_coverage_complete" if code == 0 else "regression_failed"
    return code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--upload", action="store_true", help="Existing authorized R2 path")
    parser.add_argument("--apply", action="store_true", help="Existing authorized local catalogue update")
    parser.add_argument("--limit", type=int, default=100, help="Bounded resolver limit (1-500)")
    parser.add_argument("--report-only", action="store_true")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= 500:
        parser.error("--limit must be between 1 and 500")
    if args.report_only and (args.upload or args.apply):
        parser.error("--report-only cannot mutate")
    if args.apply and not args.upload:
        parser.error("--apply requires --upload; use the existing reviewed local binding workflow otherwise")
    REPORT.mkdir(parents=True, exist_ok=True)
    summary = {"generatedAtUtc": utc_now(), "steps": [],
               "policy": {"skipAlreadyHosted": True, "failClosedIdentity": True,
                          "liveRenderVerified": False, "hashVerificationPerformed": False,
                          "sourceRightsNotExpanded": True}}
    try:
        with FileLock(str(REPORT / "en_jp_gap_pipeline.lock"), timeout=0):
            try:
                code = orchestrate(args, summary)
            except (OSError, ValueError, KeyError, TypeError) as exc:
                summary["status"] = "snapshot_or_pipeline_failed"
                summary["errorType"] = type(exc).__name__
                code = 2
            summary["finishedAtUtc"] = utc_now()
            write_summary(summary)
            return code
    except Timeout:
        # Do not overwrite the active run's receipt.
        print("artwork pipeline already active", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
