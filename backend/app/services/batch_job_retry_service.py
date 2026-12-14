# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Batch job retry classification, backoff and child spawning.

Terminal job rows are immutable. When a terminal result is retryable, the
finalization transaction stamps a spawn intent (``retry_spawn_pending`` plus
``next_attempt_at``) on the parent row. After that commit, the spawner creates
the next attempt as a brand-new queued job through the normal submission path
with a server-derived idempotency key, per-attempt credit hold, and the same
frozen choices. Clearing the intent happens only after the child exists, so a
crash between the terminal commit and the spawn is recovered by re-driving
the intent from the periodic scan; the derived key makes that re-drive return
the already-created child instead of a duplicate.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.models.user import User
from app.services.admission_service import acquire_admission_lock

logger = get_logger(__name__)

# Policy/control-plane terminal failures never respawn: the outcome says the
# submission itself is no longer acceptable, so retrying the same frozen
# choices would fail the same way (or, for billing, spend without authority).
NON_RETRYABLE_REASON_CODES = frozenset(
    {
        "billing_unavailable",
        "insufficient_credits",
        "plan_unavailable",
        "plan_changed",
        "paid_plan_unsupported",
        "revision_unavailable",
        "artifact_missing",
        "quota_exceeded",
        "permission_revoked",
        "cohort_not_allowed",
        "volume_unavailable",
        "volume_busy",
        "storage_limits_unenforced",
        "runtime_unverifiable",
        "settlement_evidence_untrusted",
        "queue_expired",
        "request_cancelled",
        "cancellation_requested",
    }
)

# Submission failures that may succeed on a later scan instead of exhausting
# the chain: owner queue capacity frees up, and host storage enforcement can
# come back. Every other JobError exhausts the chain truthfully.
_DEFERRABLE_ERROR_CODES = frozenset(
    {"job_limit_reached", "storage_limits_unenforced", "volume_busy"}
)
_BILLING_ERROR_CODES = frozenset({"insufficient_credits", "billing_unavailable"})

_HARD_MAX_ATTEMPTS = 5
_HARD_MAX_BACKOFF_SECONDS = 86400


def is_retryable_outcome(
    state: Any,
    outcome_code: Any,
    exit_code: Any,
    reason_code: Any,
) -> bool:
    """True only for observed runtime failures the frozen policy may retry.

    Retryable means a proof-backed ``timed_out`` or a ``failed`` result with
    an observed nonzero exit code whose reason is not a policy/control-plane
    failure. Succeeded, cancelled, expired, recovery-required (non-terminal),
    unobserved nonzero exits, and every policy failure reason are excluded.
    """
    if state == "timed_out":
        return outcome_code in ("timed_out", None)
    if state != "failed" or outcome_code not in ("failed", None):
        return False
    if isinstance(reason_code, str) and reason_code in NON_RETRYABLE_REASON_CODES:
        return False
    if outcome_code is None and reason_code not in (None, "nonzero_exit", "oom_killed"):
        return False
    return type(exit_code) is int and exit_code != 0


def _policy_field(raw: Any, name: str) -> Any:
    if isinstance(raw, dict):
        return raw.get(name)
    return getattr(raw, name, None)


def normalize_retry_policy(raw: Any) -> dict[str, int]:
    """Return the frozen policy snapshot for a submission or stored row.

    Raises ``ValueError("invalid_retry_policy")`` for values outside the hard
    bounds or the configured caps. ``None`` is the no-retry default policy.
    """
    if raw is None:
        max_attempts, base, cap = 1, None, None
    else:
        max_attempts = _policy_field(raw, "max_attempts")
        base = _policy_field(raw, "backoff_base_seconds")
        cap = _policy_field(raw, "backoff_cap_seconds")
        if max_attempts is None:
            max_attempts = 1
    for value in (max_attempts, base, cap):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int)):
            raise ValueError("invalid_retry_policy")
    if not 1 <= int(max_attempts) <= _HARD_MAX_ATTEMPTS:
        raise ValueError("invalid_retry_policy")
    if int(max_attempts) > settings.batch_jobs_retry_max_attempts:
        raise ValueError("invalid_retry_policy")
    if base is None:
        base = settings.batch_jobs_retry_default_backoff_seconds
    if cap is None:
        cap = settings.batch_jobs_retry_max_backoff_seconds
    if not (0 <= int(base) <= _HARD_MAX_BACKOFF_SECONDS):
        raise ValueError("invalid_retry_policy")
    if not (0 <= int(cap) <= _HARD_MAX_BACKOFF_SECONDS):
        raise ValueError("invalid_retry_policy")
    if int(base) > settings.batch_jobs_retry_max_backoff_seconds:
        raise ValueError("invalid_retry_policy")
    if int(cap) > settings.batch_jobs_retry_max_backoff_seconds:
        raise ValueError("invalid_retry_policy")
    if int(cap) < int(base):
        raise ValueError("invalid_retry_policy")
    return {
        "max_attempts": int(max_attempts),
        "backoff_base_seconds": int(base),
        "backoff_cap_seconds": int(cap),
    }


def compute_backoff_seconds(policy: dict[str, int], completed_attempt: int) -> int:
    """Deterministic capped exponential backoff after attempt ``n`` (1-based)."""
    attempt = max(1, int(completed_attempt or 1))
    base = int(policy.get("backoff_base_seconds") or 0)
    cap = int(policy.get("backoff_cap_seconds") or 0)
    return min(cap, base * (2 ** (attempt - 1)))


def maybe_stamp_retry_intent(job: Any, now) -> bool:
    """Stamp a pending respawn intent on a just-finalized row, in its txn.

    The caller owns the transaction and has already written the terminal
    fields. Anything non-retryable, already spawned, or out of attempts
    leaves the row untouched.
    """
    if getattr(job, "retry_spawn_pending", False):
        return False
    if getattr(job, "retry_spawned_child_id", None) is not None:
        return False
    try:
        policy = normalize_retry_policy(getattr(job, "retry_policy", None))
    except ValueError:
        return False
    attempt = int(getattr(job, "attempt_number", 1) or 1)
    if policy["max_attempts"] <= attempt:
        return False
    if not is_retryable_outcome(
        getattr(job, "state", None),
        getattr(job, "outcome_code", None),
        getattr(job, "exit_code", None),
        getattr(job, "reason_code", None),
    ):
        return False
    job.retry_spawn_pending = True
    job.next_attempt_at = now + timedelta(seconds=compute_backoff_seconds(policy, attempt))
    job.retry_exhausted_reason = None
    if hasattr(job, "updated_at"):
        job.updated_at = now
    return True


def derived_child_idempotency_key(parent: Any) -> str:
    """Server-derived key for the child of ``parent`` (next attempt number)."""
    attempt = int(getattr(parent, "attempt_number", 1) or 1) + 1
    material = f"{parent.idempotency_key_hash}:{attempt}:{parent.request_fingerprint}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def derived_child_key_hash(parent: Any) -> str:
    """The stored ``idempotency_key_hash`` of the derived child row."""
    return hashlib.sha256(derived_child_idempotency_key(parent).encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class SpawnResult:
    parent_id: uuid.UUID
    child_id: uuid.UUID | None = None
    replayed: bool = False
    outcome: str = "not_due"  # spawned | replayed | exhausted | deferred | not_due | missing


@dataclass
class SpawnReport:
    scanned: int = 0
    spawned: int = 0
    replayed: int = 0
    exhausted: int = 0
    deferred: int = 0
    errors: int = 0

    def as_dict(self) -> dict[str, int]:
        return {
            "scanned": self.scanned,
            "spawned": self.spawned,
            "replayed": self.replayed,
            "exhausted": self.exhausted,
            "deferred": self.deferred,
            "errors": self.errors,
        }


@dataclass(frozen=True, slots=True)
class _ParentSnapshot:
    id: uuid.UUID
    user_id: uuid.UUID
    name: str
    idempotency_key_hash: str
    request_fingerprint: str
    revision_id: uuid.UUID
    plan_id: uuid.UUID | None
    volume_id: uuid.UUID | None
    argv: tuple[str, ...]
    declared_outputs: tuple[str, ...]
    max_runtime_seconds: int
    root_id: uuid.UUID | None
    attempt_number: int
    retry_policy: dict | None
    next_attempt_at: Any
    group_id: uuid.UUID | None
    retry_spawned_child_id: uuid.UUID | None
    input_volumes: tuple[dict, ...] = ()


def _snapshot_of(job: BatchJob) -> _ParentSnapshot:
    policy = job.retry_policy if isinstance(job.retry_policy, dict) else None
    try:
        from app.services.job_input_volumes import parse_input_volumes

        frozen_inputs = tuple(
            {"volume_id": entry["volume_id"], "mount_path": entry["mount_path"]}
            for entry in parse_input_volumes(
                getattr(job, "input_volumes", None), output_volume_id=job.volume_id
            )
        )
    except ValueError:
        frozen_inputs = ()
    return _ParentSnapshot(
        id=job.id,
        user_id=job.user_id,
        name=str(job.name or ""),
        idempotency_key_hash=str(job.idempotency_key_hash or ""),
        request_fingerprint=str(job.request_fingerprint or ""),
        revision_id=job.revision_id,
        plan_id=job.plan_id,
        volume_id=job.volume_id,
        argv=tuple(str(value) for value in (job.argv or [])),
        declared_outputs=tuple(
            str(value) for value in (getattr(job, "declared_outputs", None) or [])
        ),
        max_runtime_seconds=int(job.max_runtime_seconds or 0),
        root_id=getattr(job, "root_id", None) or job.id,
        attempt_number=int(getattr(job, "attempt_number", 1) or 1),
        retry_policy=policy,
        next_attempt_at=getattr(job, "next_attempt_at", None),
        group_id=getattr(job, "group_id", None),
        retry_spawned_child_id=getattr(job, "retry_spawned_child_id", None),
        input_volumes=frozen_inputs,
    )


class BatchJobRetryService:
    """Create retry children from stamped intents, idempotently."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def _clean_session(self) -> None:
        if self.db.new or self.db.dirty or self.db.deleted:
            raise RuntimeError("Batch job retry spawn requires a clean session")
        if self.db.in_transaction():
            await self.db.rollback()

    async def _load_snapshot(self, parent_id: uuid.UUID) -> _ParentSnapshot | None:
        await self._clean_session()
        job = await self.db.scalar(
            select(BatchJob)
            .where(BatchJob.id == parent_id)
            .execution_options(populate_existing=True)
        )
        snapshot = _snapshot_of(job) if job is not None else None
        await self.db.rollback()
        return snapshot

    async def _clear_intent(self, parent_id: uuid.UUID, child_id: uuid.UUID) -> None:
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self.db.scalar(
                select(BatchJob)
                .where(BatchJob.id == parent_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if job is None:
                return
            job.retry_spawn_pending = False
            job.retry_spawned_child_id = child_id
            job.next_attempt_at = None
            job.updated_at = utc_now()

    async def _mark_exhausted(self, parent_id: uuid.UUID, reason: str) -> None:
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self.db.scalar(
                select(BatchJob)
                .where(BatchJob.id == parent_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if job is None:
                return
            job.retry_spawn_pending = False
            job.next_attempt_at = None
            job.retry_exhausted_reason = str(reason)[:64]
            job.updated_at = utc_now()

    async def spawn_retry(self, parent_id: uuid.UUID) -> SpawnResult:
        """Spawn (or replay) the child for one pending parent, when due."""
        snapshot = await self._load_snapshot(parent_id)
        if snapshot is None:
            return SpawnResult(parent_id=parent_id, outcome="missing")
        if snapshot.retry_spawned_child_id is not None:
            return SpawnResult(
                parent_id=parent_id,
                child_id=snapshot.retry_spawned_child_id,
                replayed=True,
                outcome="replayed",
            )
        if snapshot.next_attempt_at is not None and snapshot.next_attempt_at > utc_now():
            return SpawnResult(parent_id=parent_id, outcome="not_due")
        return await self._spawn_from_snapshot(snapshot)

    async def spawn_due_retries(self, limit: int | None = None) -> SpawnReport:
        """Re-drive every due pending intent; bounded per scan."""
        if limit is None:
            limit = settings.batch_jobs_retry_spawn_batch_size
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
            raise ValueError("Batch job retry spawn limit must be between 1 and 500")
        await self._clean_session()
        now = utc_now()
        async with self.db.begin():
            parent_ids = list(
                (
                    await self.db.scalars(
                        select(BatchJob.id)
                        .where(
                            BatchJob.retry_spawn_pending.is_(True),
                            (BatchJob.next_attempt_at.is_(None))
                            | (BatchJob.next_attempt_at <= now),
                        )
                        .order_by(
                            BatchJob.next_attempt_at.asc().nulls_first(),
                            BatchJob.created_at.asc(),
                            BatchJob.id.asc(),
                        )
                        .limit(limit)
                    )
                ).all()
            )
        report = SpawnReport(scanned=len(parent_ids))
        for parent_id in parent_ids:
            try:
                result = await self.spawn_retry(parent_id)
            except Exception as exc:  # keep one bad intent from blocking the scan
                try:
                    await self.db.rollback()
                except Exception:
                    pass
                report.errors += 1
                logger.warning(
                    "Batch job retry spawn deferred",
                    extra={"job_id": str(parent_id), "error_class": type(exc).__name__},
                )
                continue
            if result.outcome == "spawned":
                report.spawned += 1
            elif result.outcome == "replayed":
                report.replayed += 1
            elif result.outcome == "exhausted":
                report.exhausted += 1
            elif result.outcome == "deferred":
                report.deferred += 1
        return report

    async def _spawn_from_snapshot(self, snapshot: _ParentSnapshot) -> SpawnResult:
        # Imported lazily: batch_job_service imports this module's helpers.
        from app.schemas.batch_job import BatchJobSubmitRequest, JobInputVolume
        from app.services.batch_job_service import BatchJobService, JobError, SubmitLineage

        try:
            policy = normalize_retry_policy(snapshot.retry_policy)
        except ValueError:
            await self._mark_exhausted(snapshot.id, "invalid_retry_policy")
            return SpawnResult(parent_id=snapshot.id, outcome="exhausted")
        if policy["max_attempts"] <= snapshot.attempt_number:
            await self._mark_exhausted(snapshot.id, "max_attempts_exceeded")
            return SpawnResult(parent_id=snapshot.id, outcome="exhausted")

        await self._clean_session()
        owner = await self.db.get(User, snapshot.user_id, populate_existing=True)
        if owner is None or not owner.is_active:
            await self.db.rollback()
            await self._mark_exhausted(snapshot.id, "permission_revoked")
            return SpawnResult(parent_id=snapshot.id, outcome="exhausted")

        probe = _ParentProbe(snapshot)
        lineage = SubmitLineage(
            parent_id=snapshot.id,
            root_id=snapshot.root_id or snapshot.id,
            attempt_number=snapshot.attempt_number + 1,
            retry_policy=policy,
            next_attempt_at=snapshot.next_attempt_at,
            group_id=None,
            fingerprint=snapshot.request_fingerprint,
        )
        request = BatchJobSubmitRequest(
            name=snapshot.name,
            revision_id=snapshot.revision_id,
            plan_id=snapshot.plan_id or uuid.UUID(int=0),
            volume_id=snapshot.volume_id or uuid.UUID(int=0),
            argv=list(snapshot.argv),
            max_runtime_seconds=snapshot.max_runtime_seconds,
            scheduled_for=None,
            outputs=list(snapshot.declared_outputs),
            retry_policy=None,
            input_volumes=[
                JobInputVolume(volume_id=entry["volume_id"], mount_path=entry["mount_path"])
                for entry in snapshot.input_volumes
            ],
        )
        try:
            detail = await BatchJobService(self.db).submit(
                owner,
                derived_child_idempotency_key(probe),
                request,
                lineage=lineage,
            )
        except JobError as exc:
            try:
                await self.db.rollback()
            except Exception:
                pass
            if exc.code in _DEFERRABLE_ERROR_CODES:
                return SpawnResult(parent_id=snapshot.id, outcome="deferred")
            reason = "billing_unavailable" if exc.code in _BILLING_ERROR_CODES else exc.code
            await self._mark_exhausted(snapshot.id, reason)
            return SpawnResult(parent_id=snapshot.id, outcome="exhausted")
        await self._clear_intent(snapshot.id, detail.id)
        return SpawnResult(
            parent_id=snapshot.id,
            child_id=detail.id,
            replayed=bool(detail.replayed),
            outcome="replayed" if detail.replayed else "spawned",
        )


class _ParentProbe:
    """Duck-typed parent view for the derived-key helpers."""

    def __init__(self, snapshot: _ParentSnapshot):
        self.idempotency_key_hash = snapshot.idempotency_key_hash
        self.request_fingerprint = snapshot.request_fingerprint
        self.attempt_number = snapshot.attempt_number


__all__ = [
    "NON_RETRYABLE_REASON_CODES",
    "BatchJobRetryService",
    "SpawnReport",
    "SpawnResult",
    "compute_backoff_seconds",
    "derived_child_idempotency_key",
    "derived_child_key_hash",
    "is_retryable_outcome",
    "maybe_stamp_retry_intent",
    "normalize_retry_policy",
]
