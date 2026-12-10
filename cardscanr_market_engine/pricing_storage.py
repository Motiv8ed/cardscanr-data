"""Local, fail-closed pricing evidence staging and verified archival.

No marketplace calls or database writes. A terminal handoff receipt is required
before archiving. Callers must issue it only after all readers have finished and
pricing persistence (or a terminal no-update outcome) has been verified.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import time
import uuid
import zipfile
from pathlib import Path

GB = 1_000_000_000
STAGING_LIMIT = 2 * GB
STAGING_FREE_FLOOR = 25 * GB
ARCHIVE_FREE_FLOOR = 50 * GB
CAPTURE_RESERVE = 64 * 1024 * 1024
ARCHIVE_INTERVAL = 15 * 60
RETENTION_SECONDS = 30 * 86400
RECEIPT = "terminal_handoff.json"
MANIFEST = "archive_manifest.json"
SAFE_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}\Z")


class StorageHold(RuntimeError):
    pass


def _ordinary(path: Path) -> os.stat_result:
    s = path.lstat()
    if path.is_symlink() or getattr(s, "st_file_attributes", 0) & 1024:
        raise StorageHold("linked_path")
    return s


def _root(path: Path) -> Path:
    if not path.is_absolute() or str(path).startswith(("//", chr(92) * 2)):
        raise StorageHold("local_absolute_root_required")
    for p in reversed([path, *path.parents]):
        if p.exists() or p.is_symlink():
            if not stat.S_ISDIR(_ordinary(p).st_mode):
                raise StorageHold("non_directory_root")
    if not path.is_dir():
        raise StorageHold("missing_root")
    return path


def _usage(path: Path) -> int:
    total = 0
    for entry in path.iterdir():
        s = _ordinary(entry)
        if stat.S_ISDIR(s.st_mode):
            total += _usage(entry)
        elif stat.S_ISREG(s.st_mode):
            total += s.st_size
        else:
            raise StorageHold("unexpected_staging_entry")
    return total


def require_capture_capacity(staging: Path, *, reserve: int = CAPTURE_RESERVE) -> None:
    """Admission check before any new capture; never automatically deletes evidence."""
    staging = _root(staging)
    if reserve <= 0 or reserve > STAGING_LIMIT:
        raise StorageHold("invalid_capture_reserve")
    if _usage(staging) + reserve > STAGING_LIMIT:
        raise StorageHold("staging_limit")
    if shutil.disk_usage(staging).free - reserve < STAGING_FREE_FLOOR:
        raise StorageHold("staging_free_floor")


def _digest(handle) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
        h.update(chunk)
    return h.hexdigest()


def _hash_file(path: Path) -> str:
    if not stat.S_ISREG(_ordinary(path).st_mode):
        raise StorageHold("non_regular_evidence")
    with path.open("rb") as f:
        return _digest(f)


def _attempt(staging: Path, job: str, attempt: str) -> Path:
    if not SAFE_ID.fullmatch(job) or not SAFE_ID.fullmatch(attempt):
        raise StorageHold("invalid_job_attempt")
    path = _root(staging) / "post_sold_captures" / job / attempt
    for part in (path.parent.parent, path.parent, path):
        if not stat.S_ISDIR(_ordinary(part).st_mode):
            raise StorageHold("invalid_attempt_dir")
    return path


def _snapshot(path: Path) -> dict[str, str]:
    files = {}
    for p in path.iterdir():
        if p.name == RECEIPT:
            continue
        if p.name == MANIFEST or ".tmp." in p.name:
            raise StorageHold("incomplete_attempt")
        files[p.name] = _hash_file(p)
    if not files:
        raise StorageHold("empty_attempt")
    return files


def _atomic_json(path: Path, value: dict) -> None:
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temp.open("x", encoding="utf-8") as f:
            json.dump(value, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def record_terminal_handoff(staging: Path, job: str, attempt: str, *,
                            outcome: str, durable_result_reference: str) -> None:
    """Explicit terminal receipt; caller owns persistence and reader-release proof."""
    if outcome not in {"updated", "checked_no_update"} or not durable_result_reference.strip():
        raise StorageHold("terminal_result_required")
    path = _attempt(staging, job, attempt)
    receipt = path / RECEIPT
    if receipt.exists():
        raise StorageHold("handoff_already_exists")
    _atomic_json(receipt, {"job": job, "attempt": attempt, "outcome": outcome,
                         "result_reference": durable_result_reference,
                         "finalized_at": time.time(), "files": _snapshot(path)})


def _read_receipt(path: Path, job: str, attempt: str) -> dict:
    f = path / RECEIPT
    if not f.exists() or not stat.S_ISREG(_ordinary(f).st_mode):
        raise StorageHold("terminal_handoff_missing")
    value = json.loads(f.read_text(encoding="utf-8"))
    if (value.get("job") != job or value.get("attempt") != attempt
            or value.get("outcome") not in {"updated", "checked_no_update"}
            or not value.get("result_reference") or not value.get("files")):
        raise StorageHold("invalid_terminal_handoff")
    for name, digest in value["files"].items():
        if Path(name).name != name or name in {RECEIPT, MANIFEST, ".", ".."} or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise StorageHold("invalid_manifest")
    return value


def _verify_archive(path: Path, manifest: dict) -> None:
    if not stat.S_ISREG(_ordinary(path).st_mode):
        raise StorageHold("invalid_archive")
    with zipfile.ZipFile(path) as z:
        expected = set(manifest["files"]) | {MANIFEST}
        if set(z.namelist()) != expected or len(z.namelist()) != len(expected):
            raise StorageHold("archive_members_mismatch")
        if json.loads(z.read(MANIFEST)) != manifest:
            raise StorageHold("archive_manifest_mismatch")
        for name, digest in manifest["files"].items():
            with z.open(name) as f:
                if _digest(f) != digest:
                    raise StorageHold("archive_hash_mismatch")


def archive_finalized_attempt(staging: Path, archive: Path, job: str, attempt: str,
                              *, now: float | None = None) -> Path:
    """Single-owner maintenance call. Archive verified bytes before source deletion."""
    path = _attempt(staging, job, attempt)
    archive = _root(archive)
    if archive == staging or archive.is_relative_to(staging) or staging.is_relative_to(archive):
        raise StorageHold("storage_roots_overlap")
    manifest = _read_receipt(path, job, attempt)
    clock = time.time() if now is None else now
    if clock - manifest["finalized_at"] < ARCHIVE_INTERVAL:
        raise StorageHold("handoff_grace_period")
    final = archive / f"{job}--{attempt}.zip"
    observed = _snapshot(path) if any(p.name != RECEIPT for p in path.iterdir()) else {}
    expected = manifest["files"]
    if any(expected.get(k) != v for k, v in observed.items()):
        raise StorageHold("source_changed")
    if final.exists():
        _verify_archive(final, manifest)
    else:
        if observed != expected:
            raise StorageHold("source_incomplete")
        raw_bytes = sum((path / name).stat().st_size for name in expected)
        if shutil.disk_usage(archive).free - raw_bytes - 1024 * 1024 < ARCHIVE_FREE_FLOOR:
            raise StorageHold("archive_free_floor")
        tmp = archive / (final.name + "." + uuid.uuid4().hex + ".tmp")
        try:
            with tmp.open("xb") as handle:
                with zipfile.ZipFile(handle, "w", compression=zipfile.ZIP_DEFLATED) as z:
                    for name in sorted(expected):
                        z.write(path / name, name)
                    z.writestr(MANIFEST, json.dumps(manifest, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            _verify_archive(tmp, manifest)
            if final.exists():
                raise StorageHold("archive_collision")
            os.replace(tmp, final)
        finally:
            tmp.unlink(missing_ok=True)
        _verify_archive(final, manifest)
    # Recheck all remaining files immediately before deletion. An interrupted
    # cleanup can resume against an already verified archive and receipt.
    current = _snapshot(path) if any(p.name != RECEIPT for p in path.iterdir()) else {}
    if current != observed:
        raise StorageHold("source_changed_during_archive")
    for name in current:
        (path / name).unlink()
    (path / RECEIPT).unlink()
    path.rmdir()
    return final


def expired_archive_candidates(archive: Path, *, now: float | None = None) -> list[Path]:
    """Report fully verified expired archives; deletion requires retention integration."""
    clock = time.time() if now is None else now
    result = []
    for path in _root(archive).glob("*.zip"):
        try:
            _ordinary(path)
            with zipfile.ZipFile(path) as z:
                m = json.loads(z.read(MANIFEST))
            if clock - m["finalized_at"] >= RETENTION_SECONDS:
                _verify_archive(path, m)
                result.append(path)
        except (OSError, ValueError, KeyError, StorageHold, zipfile.BadZipFile):
            continue
    return result
