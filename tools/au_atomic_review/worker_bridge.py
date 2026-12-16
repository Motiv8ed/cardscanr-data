"""Review-only worker/transaction adapter. No live RPC or activation switch.

The transport must be explicitly injected. This module does not establish
exact sale qualification, stage evidence, or promote a receipt to a
verified pricing success. A transport error must never fall back to the
legacy upsert/complete/fail methods.
"""
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Mapping
from uuid import UUID


def canonical_uuid(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise ValueError("invalid_uuid") from exc


def timestamp(value: Any) -> datetime:
    if not isinstance(value, (str, datetime)):
        raise ValueError("timestamp_required")
    stamp = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("timezone_required")
    return stamp


@dataclass(frozen=True)
class OriginalCacheObservation:
    read_confirmed: bool
    row: Mapping[str, Any] | None


@dataclass(frozen=True)
class ReviewCommit:
    job: str
    attempt: int
    worker: str
    locked_at: datetime
    key: str
    snapshot: str
    expected_revision: datetime | None
    stale_after: datetime

    @classmethod
    def from_worker(cls, *, job: Any, price_key: Any, staged_snapshot_id: str,
                    original_cache: OriginalCacheObservation, stale_after: datetime) -> "ReviewCommit":
        # Only take the lease from the claim result, never from a later lookup.
        raw = job.raw
        if job.status != "running" or raw.get("status") != "running":
            raise ValueError("running_claim_required")
        jid, kid = canonical_uuid(job.id), canonical_uuid(job.price_key_id)
        if canonical_uuid(raw.get("id")) != jid or canonical_uuid(raw.get("price_key_id")) != kid:
            raise ValueError("claim_identity_conflict")
        if canonical_uuid(price_key.id) != kid:
            raise ValueError("price_key_conflict")
        if (str(price_key.game).lower(), str(price_key.market_country).lower(),
                str(price_key.currency).lower()) != ("pokemon", "au", "aud"):
            raise ValueError("au_pokemon_scope_required")
        attempt = job.attempt_count
        if type(attempt) is not int or attempt < 1 or type(raw.get("attempt_count")) is not int or raw["attempt_count"] != attempt:
            raise ValueError("claim_attempt_conflict")
        worker = raw.get("worker_id")
        if not isinstance(worker, str) or not worker.strip() or worker != worker.strip():
            raise ValueError("claim_worker_required")
        locked = timestamp(raw.get("locked_at"))
        if original_cache.read_confirmed is not True:
            raise ValueError("cache_read_unconfirmed")
        row = original_cache.row
        revision = None
        if row is not None:
            if canonical_uuid(row.get("price_key_id")) != kid:
                raise ValueError("cache_key_conflict")
            revision = timestamp(row.get("updated_at"))
        due = timestamp(stale_after)
        if due <= locked:
            raise ValueError("invalid_freshness")
        return cls(jid,attempt,worker,locked,kid,canonical_uuid(staged_snapshot_id),revision,due)

    def params(self) -> dict[str, Any]:
        return {
            "p_job": self.job, "p_attempt": self.attempt, "p_worker": self.worker,
            "p_locked_at": self.locked_at.isoformat(), "p_key": self.key,
            "p_snapshot": self.snapshot,
            "p_expected_revision": self.expected_revision.isoformat() if self.expected_revision is not None else None,
            "p_stale_after": self.stale_after.isoformat(),
        }


@dataclass(frozen=True)
class ReviewResult:
    state: str
    receipt: Mapping[str, Any] | None = None
    reason: str | None = None
    # A transaction receipt is not an independently verified paid-sale receipt.
    verified_price_success: bool = False


def commit_review(request: ReviewCommit, transport: Callable[[dict[str, Any]], Any]) -> ReviewResult:
    """One call, no implicit retry, no legacy writes, no verified-price claim."""
    try:
        receipt = transport(request.params())
        if not isinstance(receipt, dict):
            raise ValueError("receipt_shape")
        if (canonical_uuid(receipt.get("job_id")) != request.job
            or canonical_uuid(receipt.get("price_key_id")) != request.key
            or canonical_uuid(receipt.get("snapshot_id")) != request.snapshot
            or type(receipt.get("attempt")) is not int
            or receipt["attempt"] != request.attempt
            or receipt.get("worker") != request.worker
            or timestamp(receipt.get("locked_at")) != request.locked_at):
            raise ValueError("receipt_identity_conflict")
        canonical_uuid(receipt.get("cache_id"))
        revision = timestamp(receipt.get("committed_revision"))
        if revision < request.locked_at or (request.expected_revision is not None and revision <= request.expected_revision):
            raise ValueError("receipt_revision_conflict")
        if type(receipt.get("replayed")) is not bool:
            raise ValueError("receipt_replay_flag")
        return ReviewResult("review_receipt_confirmed",dict(receipt))
    except Exception as exc:
        # No proof of failure after a transport timeout; do not reclassify as
        # failed pricing or invoke a cache-mutating failure RPC.
        return ReviewResult("review_finalization_unconfirmed",reason=type(exc).__name__)
