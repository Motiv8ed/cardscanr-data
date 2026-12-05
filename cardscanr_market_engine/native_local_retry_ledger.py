"""Durable, local-only startup retry admission.

The caller holds the separate episode lock across admission, launch and local
readiness checks. Reserve before launching: an interrupted attempt remains
counted, with a conservative delay before any subsequent local startup.
No marketplace request, queue write or availability transition is performed.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .atomic_json_state import atomic_write_json, read_json_object

SCHEMA = "native_local_startup_retry_v1"
MAX_ATTEMPTS = 3
INTERRUPTED_DELAY = 60
RETRY_DELAYS = (2, 5)


def utc_now():
    return datetime.now(timezone.utc)


def ledger_path(hold_path: Path) -> Path:
    return hold_path.with_name("native_pricing_startup_retry.json")


@dataclass
class LocalRetryLedger:
    path: Path
    attempts: int = 0
    next_at: datetime | None = None

    @classmethod
    def load(cls, path: Path):
        if path.is_symlink():
            raise RuntimeError("LOCAL_RETRY_LEDGER_INVALID")
        if not path.exists():
            return cls(path)
        raw = read_json_object(path)
        if (set(raw) != {"schema", "attempts", "nextAtUtc"}
                or raw["schema"] != SCHEMA or type(raw["attempts"]) is not int
                or not 0 <= raw["attempts"] <= MAX_ATTEMPTS):
            raise RuntimeError("LOCAL_RETRY_LEDGER_INVALID")
        attempts = raw["attempts"]
        value = raw["nextAtUtc"]
        if attempts == 0 and value is None:
            return cls(path)
        if attempts == 0 or not isinstance(value, str):
            raise RuntimeError("LOCAL_RETRY_LEDGER_INVALID")
        try:
            due = datetime.fromisoformat(value)
        except ValueError:
            raise RuntimeError("LOCAL_RETRY_LEDGER_INVALID") from None
        if due.tzinfo is None:
            raise RuntimeError("LOCAL_RETRY_LEDGER_INVALID")
        return cls(path, attempts, due)

    def _save(self):
        atomic_write_json(self.path, {"schema": SCHEMA, "attempts": self.attempts,
                                      "nextAtUtc": self.next_at.isoformat() if self.next_at else None})

    def reserve(self, now: datetime) -> str:
        if self.attempts >= MAX_ATTEMPTS:
            return "exhausted"
        if self.next_at is not None and now < self.next_at:
            return "wait"
        self.attempts += 1
        self.next_at = now + timedelta(seconds=INTERRUPTED_DELAY)
        self._save()
        return "reserved"

    def failed(self, now: datetime):
        if self.attempts < 1:
            raise RuntimeError("LOCAL_RETRY_NOT_RESERVED")
        delay = RETRY_DELAYS[min(self.attempts - 1, len(RETRY_DELAYS) - 1)]
        self.next_at = now + timedelta(seconds=delay)
        self._save()

    def ready(self):
        # Do not write a zero record on every healthy worker cycle.
        if self.attempts:
            self.attempts = 0
            self.next_at = None
            self._save()


def pending_episode(hold_path: Path) -> bool:
    """Read-only hint; malformed state must be inspected and fail closed."""
    path = ledger_path(hold_path)
    try:
        return LocalRetryLedger.load(path).attempts > 0
    except Exception:
        return True
