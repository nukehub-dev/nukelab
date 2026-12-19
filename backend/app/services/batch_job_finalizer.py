# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""One terminal batch-job result plus separately idempotent runtime cleanup.

The admission service owns the terminal transaction and the volume-guard
release. This module adds the release-proof contract that every production
finalization supplies, the re-verification of that proof under the finalization
lock, and the durable cleanup state after the terminal commit. A cleanup
failure never turns into a different execution result.

``JobReleaseProof`` is the terminal evidence contract. It is gathered by the
runtime/monitor/reconciliation lanes while inspecting the daemon outside the
admission lock, then re-checked against the fresh fenced row inside the
terminal transaction. A proof whose executor claim, fence, checkpoints,
identity, helper state, or observation age no longer matches retains the
reservation, volume guard and credit hold instead of releasing them.
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.container.driver import ContainerDriver, ContainerDriverError
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.batch_job import ACTIVE_JOB_STATES, TERMINAL_JOB_STATES, BatchJob
from app.models.volume import Volume
from app.models.worker_heartbeat import WorkerHeartbeat
from app.models.workload_secret import (
    USE_AUTHORIZED,
    USE_CLEANED,
    USE_DELIVERED,
    USE_FAILED,
    USE_STAGED,
    BatchJobSecretUse,
)
from app.services.admission_service import acquire_admission_lock
from app.services.batch_job_admission_service import (
    BatchJobAdmissionService,
    JobAdmissionError,
)
from app.services.batch_job_evidence import ExecutionDisposition, JobExecutionEvidence
from app.services.batch_job_notifications import BatchJobNotifier
from app.services.batch_job_retry_service import maybe_stamp_retry_intent
from app.services.credit_hold_service import CreditHoldError
from app.services.worker_heartbeat import current_executor_id

logger = get_logger(__name__)

CLEANUP_PENDING = "pending"
CLEANUP_COMPLETE = "complete"
_TERMINAL_STATES = frozenset(TERMINAL_JOB_STATES)
_RESERVED_STATES = frozenset(state for state in ACTIVE_JOB_STATES if state != "queued")
_OUTCOME_STATES = frozenset({"succeeded", "failed", "cancelled", "timed_out", "expired"})

ReleaseKind = Literal["no_runtime", "removed", "exited", "absent"]
JobLiveness = Literal["alive", "stopped", "ambiguous"]


@dataclass(frozen=True, slots=True)
class JobReleaseProof:
    """Daemon and journal evidence that permits one terminal release.

    ``no_runtime``: no create/start checkpoint or container was ever recorded.
    ``removed``: the exact created-but-unstarted object was removed, so any
    pending start can no longer produce a runtime.
    ``exited``: the exact recorded container exited, with its daemon finish
    timestamp and exit code.
    ``absent``: the exact recorded/checkpointed runtime is absent and the
    executor claim is resolved (not live). ``claim_owned`` marks evidence
    observed by the same live fenced executor, which attests that it issued no
    create/start after cancellation or a definitive start failure; the
    finalizer accepts that witness only while the process still holds the row's
    executor claim.
    """

    kind: ReleaseKind
    observed_at: datetime
    container_id: str | None
    create_requested_at: datetime | None
    start_requested_at: datetime | None
    executor_id: uuid.UUID | None
    heartbeat_at: datetime | None
    stop_requested_at: datetime | None
    helper_absent: bool
    liveness: JobLiveness = "stopped"
    exit_code: int | None = None
    finished_at: datetime | None = None
    stop_applied: bool = False
    claim_owned: bool = False
    state: str | None = None
    fencing_token: uuid.UUID | None = None
    prepare_requested_at: datetime | None = None
    prepared_at: datetime | None = None
    started_at: datetime | None = None
    start_observed_at: datetime | None = None
    state_changed_at: datetime | None = None
    container_name: str | None = None
    volume_id: uuid.UUID | None = None
    volume_fencing_token: uuid.UUID | None = None
    volume_operation_id: uuid.UUID | None = None
    deadline_at: datetime | None = None
    execution_evidence: JobExecutionEvidence = field(
        default_factory=lambda: JobExecutionEvidence(ExecutionDisposition.UNKNOWN)
    )

    def __post_init__(self) -> None:
        if self.kind not in ("no_runtime", "removed", "exited", "absent"):
            raise ValueError("Invalid batch job release proof kind")
        if self.liveness not in ("alive", "stopped", "ambiguous"):
            raise ValueError("Invalid batch job release proof liveness")
        if not isinstance(self.observed_at, datetime):
            raise ValueError("Release proof requires an observation time")
        if not self.helper_absent:
            raise ValueError("Release proof requires the preparation helper to be absent")
        if self.claim_owned and self.executor_id is None:
            raise ValueError("Owned-claim proof requires an executor identity")
        if self.kind == "no_runtime":
            if (
                self.container_id is not None
                or self.create_requested_at is not None
                or self.start_requested_at is not None
            ):
                raise ValueError("No-runtime proof must not carry a runtime checkpoint")
        elif self.kind == "removed":
            if self.container_id is None or not self.stop_applied:
                raise ValueError("Removed proof requires a confirmed exact-object removal")
        elif self.kind == "exited":
            if self.container_id is None or type(self.exit_code) is not int:
                raise ValueError("Exit proof requires an identity and exit code")
            if self.finished_at is None:
                raise ValueError("Exit proof requires the daemon finish timestamp")
        elif self.kind == "absent":
            if (
                self.container_id is None
                and self.create_requested_at is None
                and self.start_requested_at is None
                and self.prepare_requested_at is None
            ):
                raise ValueError("Absent proof requires a recorded runtime checkpoint")
            if self.liveness != "stopped":
                raise ValueError("Absent proof requires a resolved executor claim")


def journal_matches(job: BatchJob, observation) -> bool:
    """Compare all release-relevant fields with the actual observed journal."""
    fields = (
        "fencing_token",
        "executor_id",
        "state",
        "state_changed_at",
        "container_id",
        "container_name",
        "volume_id",
        "volume_fencing_token",
        "volume_operation_id",
        "deadline_at",
        "prepare_requested_at",
        "prepared_at",
        "create_requested_at",
        "start_requested_at",
        "start_observed_at",
        "started_at",
        "stop_requested_at",
    )
    return all(getattr(job, name) == getattr(observation, name) for name in fields)


@dataclass(frozen=True, slots=True)
class CleanupResult:
    job_id: uuid.UUID
    state: str
    attempts: int
    retained: bool = False


@dataclass(frozen=True, slots=True)
class FinalizeResult:
    job_id: uuid.UUID
    applied: bool
    already_terminal: bool
    executor_unconfirmed: bool
    cleanup: CleanupResult | None = None
    error: str | None = None


def _status(error: BaseException) -> int | None:
    value = getattr(error, "status", None)
    return value if isinstance(value, int) else None


def _safe_labels(info: dict) -> dict:
    config = info.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    return labels if isinstance(labels, dict) else {}


def _as_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


@dataclass(frozen=True, slots=True)
class _CleanupOutcome:
    complete: bool
    retained: bool = False
    error_class: str | None = None


class BatchJobFinalizer:
    """Apply exactly one terminal result, then retry container removal."""

    def __init__(
        self,
        db: AsyncSession,
        driver: ContainerDriver,
        *,
        admission: BatchJobAdmissionService | None = None,
        notifier: BatchJobNotifier | None = None,
    ):
        self.db = db
        self.driver = driver
        self.admission = admission or BatchJobAdmissionService(db, driver)
        self.notifier = notifier or BatchJobNotifier(db)

    async def _clean_session(self) -> None:
        if self.db.new or self.db.dirty or self.db.deleted:
            raise RuntimeError("Batch job finalization requires a clean session")
        if self.db.in_transaction():
            await self.db.rollback()

    async def finalize(
        self,
        job_id: uuid.UUID,
        *,
        fencing_token: uuid.UUID,
        state: str,
        outcome_code: str,
        reason_code: str | None = None,
        proof_class: str | None = None,
        exit_code: int | None = None,
        executor_terminated: bool = True,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        log_state: str | None = None,
        log_text: str | None = None,
        log_truncated: bool = False,
        log_size_bytes: int | None = None,
        log_expires_at: datetime | None = None,
        observed_runtime_identity: dict | None = None,
        proof: JobReleaseProof | None = None,
    ) -> FinalizeResult:
        """Commit one terminal result and then attempt bounded cleanup.

        Production lanes pass ``proof``. Without it the legacy admission call is
        retained only for direct service/tests that exercise the idempotent
        terminal transaction; no runtime, monitor, recovery or admin lane may
        finalize a runtime-backed row without a proof.
        """
        if proof is not None and executor_terminated:
            outcome = await self._release_verified(
                job_id,
                fencing_token=fencing_token,
                state=state,
                outcome_code=outcome_code,
                reason_code=reason_code,
                proof_class=proof_class,
                exit_code=exit_code,
                started_at=started_at,
                finished_at=finished_at,
                log_state=log_state,
                log_text=log_text,
                log_truncated=log_truncated,
                log_size_bytes=log_size_bytes,
                log_expires_at=log_expires_at,
                observed_runtime_identity=observed_runtime_identity,
                proof=proof,
            )
        else:
            outcome = await self._release_legacy(
                job_id,
                fencing_token=fencing_token,
                state=state,
                outcome_code=outcome_code,
                reason_code=reason_code,
                proof_class=proof_class,
                exit_code=exit_code,
                executor_terminated=executor_terminated,
                started_at=started_at,
                finished_at=finished_at,
                log_state=log_state,
                log_text=log_text,
                log_truncated=log_truncated,
                log_size_bytes=log_size_bytes,
                log_expires_at=log_expires_at,
                observed_runtime_identity=observed_runtime_identity,
            )
        if outcome.error is not None:
            if outcome.error == "settlement_evidence_untrusted":
                await self._notify_recovery_required(job_id)
            return outcome

        job = outcome.job
        if job is None:
            return outcome
        already_terminal = outcome.already_terminal
        job_state = job.state
        if job_state in _TERMINAL_STATES and not already_terminal:
            await self._notify_terminal(
                job_id=job.id,
                owner_id=job.user_id,
                job_name=job.name,
                state=job_state,
                outcome_code=job.outcome_code,
            )
        if (
            job_state in _TERMINAL_STATES
            and not already_terminal
            and getattr(job, "retry_spawn_pending", False)
        ):
            # Post-commit spawn is best-effort: the spawned child commits in
            # its own submission transaction, and any failure here leaves the
            # stamped intent for the periodic scan to re-drive idempotently.
            try:
                from app.services.batch_job_retry_service import BatchJobRetryService

                await BatchJobRetryService(self.db).spawn_retry(job.id)
            except Exception as exc:
                try:
                    await self.db.rollback()
                except Exception:
                    pass
                logger.warning(
                    "Batch job retry spawn deferred to scan",
                    extra={
                        "job_id": str(job_id),
                        "error_class": type(exc).__name__,
                    },
                )
        cleanup = None
        if job_state in _TERMINAL_STATES:
            try:
                cleanup = await self.cleanup(job_id)
            except Exception as exc:
                # The terminal result is already durable. Cleanup is a separate
                # idempotent concern and must never reopen the result.
                logger.warning(
                    "Batch job cleanup deferred",
                    extra={
                        "job_id": str(job_id),
                        "error_class": type(exc).__name__,
                    },
                )
        return FinalizeResult(
            job_id=job_id,
            applied=outcome.applied,
            already_terminal=already_terminal,
            executor_unconfirmed=False,
            cleanup=cleanup,
        )

    async def _release_legacy(
        self,
        job_id: uuid.UUID,
        *,
        fencing_token: uuid.UUID,
        state: str,
        outcome_code: str,
        reason_code: str | None,
        proof_class: str | None,
        exit_code: int | None,
        executor_terminated: bool,
        started_at: datetime | None,
        finished_at: datetime | None,
        log_state: str | None,
        log_text: str | None,
        log_truncated: bool,
        log_size_bytes: int | None,
        log_expires_at: datetime | None,
        observed_runtime_identity: dict | None,
    ) -> _ReleaseOutcome:
        was_terminal = await self._is_terminal(job_id)
        try:
            job = await self.admission.release_terminal(
                job_id,
                fencing_token=fencing_token,
                state=state,
                outcome_code=outcome_code,
                reason_code=reason_code,
                proof_class=proof_class,
                exit_code=exit_code,
                executor_terminated=executor_terminated,
                started_at=started_at,
                finished_at=finished_at,
                log_state=log_state,
                log_text=log_text,
                log_truncated=log_truncated,
                log_size_bytes=log_size_bytes,
                log_expires_at=log_expires_at,
                observed_runtime_identity=observed_runtime_identity,
            )
        except JobAdmissionError as exc:
            if exc.code == "executor_unconfirmed":
                return _ReleaseOutcome(executor_unconfirmed=True, error=exc.code)
            if exc.code in ("job_not_active", "operation_conflict", "proof_required"):
                return _ReleaseOutcome(error=exc.code)
            raise
        if job is None:
            return _ReleaseOutcome(error="job_not_found")
        return _ReleaseOutcome(
            job=job,
            applied=job.result_recorded_at is not None and not was_terminal,
            already_terminal=was_terminal,
        )

    async def _release_verified(
        self,
        job_id: uuid.UUID,
        *,
        fencing_token: uuid.UUID,
        state: str,
        outcome_code: str,
        reason_code: str | None,
        proof_class: str | None,
        exit_code: int | None,
        started_at: datetime | None,
        finished_at: datetime | None,
        log_state: str | None,
        log_text: str | None,
        log_truncated: bool,
        log_size_bytes: int | None,
        log_expires_at: datetime | None,
        observed_runtime_identity: dict | None,
        proof: JobReleaseProof,
    ) -> _ReleaseOutcome:
        if state not in _TERMINAL_STATES or outcome_code not in _OUTCOME_STATES:
            raise JobAdmissionError("invalid_operation")
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(job_id)
            if job is None:
                return _ReleaseOutcome(error="job_not_found")
            if job.fencing_token != fencing_token:
                return _ReleaseOutcome(error="operation_conflict")
            if job.state in _TERMINAL_STATES and not job.reservation_active:
                return _ReleaseOutcome(job=job, already_terminal=True)
            now = utc_now()
            if not await self._proof_matches(job, proof, now=now):
                logger.warning(
                    "Batch job release proof rejected",
                    extra={"job_id": str(job_id), "proof_kind": proof.kind},
                )
                return _ReleaseOutcome(error="proof_rejected")
            if job.state not in _RESERVED_STATES and job.state not in _TERMINAL_STATES:
                return _ReleaseOutcome(error="job_not_active")

            try:
                await self.admission._settle_billing(
                    job, execution_evidence=proof.execution_evidence
                )
            except CreditHoldError as exc:
                if exc.code != "settlement_evidence_untrusted":
                    raise
                if job.state not in _TERMINAL_STATES and (
                    job.state != "recovery_required" or job.reason_code != exc.code
                ):
                    job.state = "recovery_required"
                    job.reason_code = exc.code
                    job.state_changed_at = now
                    job.updated_at = now
                return _ReleaseOutcome(error=exc.code)
            if job.state in _TERMINAL_STATES:
                job.updated_at = now
                await self.admission._record_output_evidence(job)
                await self.admission._release_volume_guard(
                    job, succeeded=job.outcome_code == "succeeded"
                )
                # Proof matched above; devices release with the guard here,
                # never on the settlement-untrusted/recovery path.
                await self.admission._release_gpu(job)
                job.reservation_active = False
                maybe_stamp_retry_intent(job, now)
                return _ReleaseOutcome(job=job, already_terminal=True)

            job.state = state
            job.outcome_code = outcome_code
            job.reason_code = reason_code
            job.proof_class = proof_class
            job.exit_code = exit_code
            if started_at is not None:
                job.started_at = started_at
            job.finished_at = finished_at or now
            if observed_runtime_identity is not None:
                job.runtime_identity = copy.deepcopy(observed_runtime_identity)
            job.result_recorded_at = now
            job.state_changed_at = now
            job.reservation_active = False
            job.updated_at = now
            await self.admission._record_output_evidence(job)
            await self.admission._release_volume_guard(job, succeeded=state == "succeeded")
            await self.admission._release_gpu(job)
            await self.admission._write_terminal_log(
                job,
                log_state=log_state,
                log_text=log_text,
                log_truncated=log_truncated,
                log_size_bytes=log_size_bytes,
                log_expires_at=log_expires_at,
                now=now,
            )
            # Stamp the respawn intent inside this same transaction: a crash
            # after commit but before spawning is recovered by the scan.
            maybe_stamp_retry_intent(job, now)
            return _ReleaseOutcome(job=job, applied=True)

    async def _proof_matches(self, job: BatchJob, proof: JobReleaseProof, *, now: datetime) -> bool:
        """Re-check the observed evidence against the freshly locked row."""
        if job.reservation_active is not True:
            return False
        if job.state not in _RESERVED_STATES and job.state not in _TERMINAL_STATES:
            return False
        if not journal_matches(job, proof):
            return False
        observed_at = _as_naive_utc(proof.observed_at)
        if observed_at is None or observed_at > now:
            return False
        if now - observed_at > timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds):
            logger.warning(
                "Batch job release proof is stale",
                extra={"job_id": str(job.id), "proof_kind": proof.kind},
            )
            return False
        if proof.kind == "no_runtime":
            return not (job.prepared_at or job.started_at or job.start_observed_at)
        if proof.kind == "exited":
            return True
        if proof.kind == "removed":
            return job.start_requested_at is None or (
                proof.claim_owned and current_executor_id() == proof.executor_id
            )
        if proof.liveness != "stopped":
            return False
        if proof.claim_owned:
            return (
                proof.executor_id is not None
                and current_executor_id() == proof.executor_id
                and job.start_requested_at is None
            )
        if (
            job.prepare_requested_at is None
            or job.prepared_at is None
            or job.create_requested_at is not None
            or job.start_requested_at is not None
        ):
            return False
        if job.state == "cancelling" or job.stop_requested_at is not None:
            return True
        if job.executor_id is None:
            return False
        # A process proved stopped outside the lock must still own the same
        # journal claim. A fresh registration invalidates that observation.
        heartbeat = await self.db.get(WorkerHeartbeat, job.executor_id, populate_existing=True)
        if heartbeat is None:
            return False
        if heartbeat.state == "stopped":
            return True
        heartbeat_at = _as_naive_utc(heartbeat.heartbeat_at)
        if heartbeat_at is None:
            return False
        stale = timedelta(seconds=settings.worker_heartbeat_stale_seconds)
        return now - heartbeat_at >= stale

    async def _locked_job(self, job_id: uuid.UUID) -> BatchJob | None:
        return await self.db.scalar(
            select(BatchJob)
            .where(BatchJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def _notify_terminal(
        self,
        *,
        job_id: uuid.UUID,
        owner_id: uuid.UUID,
        job_name: str | None,
        state: str,
        outcome_code: str | None = None,
    ) -> None:
        try:
            await self.notifier.notify_terminal(
                job_id=job_id,
                owner_id=owner_id,
                job_name=job_name,
                state=state,
            )
        except Exception as exc:
            # Delivery is never allowed to fail or alter finalization.
            logger.warning(
                "Batch job completion notification deferred",
                extra={
                    "job_id": str(job_id),
                    "error_class": type(exc).__name__,
                },
            )
        # Post-commit system webhook: independent of owner preferences and
        # best-effort, so it runs even when the owner notification was
        # suppressed, and never alters the committed terminal result.
        try:
            from app.services.system_webhook_service import (
                EVENT_JOB_CANCELLED,
                EVENT_JOB_COMPLETED,
                emit_system_webhook,
            )

            await emit_system_webhook(
                self.db,
                EVENT_JOB_CANCELLED if state == "cancelled" else EVENT_JOB_COMPLETED,
                {
                    "job_id": str(job_id),
                    "state": state,
                    "outcome_code": outcome_code or state,
                },
            )
        except Exception as exc:
            logger.warning(
                "Batch job system webhook deferred",
                extra={"job_id": str(job_id), "error_class": type(exc).__name__},
            )

    async def _notify_recovery_required(self, job_id: uuid.UUID) -> None:
        """Emit job.recovery_required after a settlement-evidence handoff.

        The verified release committed ``recovery_required`` (retaining the
        hold/guard/reservation) before returning the bounded error; re-read
        the row and emit only when it really is in that state. Best-effort:
        a failure never changes the retained protections.
        """
        try:
            job = await self.db.scalar(
                select(BatchJob)
                .where(BatchJob.id == job_id)
                .execution_options(populate_existing=True)
            )
            if job is None or job.state != "recovery_required":
                return
            from app.services.system_webhook_service import (
                EVENT_JOB_RECOVERY_REQUIRED,
                emit_system_webhook,
            )

            await emit_system_webhook(
                self.db,
                EVENT_JOB_RECOVERY_REQUIRED,
                {
                    "job_id": str(job_id),
                    "state": "recovery_required",
                    "outcome_code": job.reason_code or "recovery_required",
                },
            )
        except Exception as exc:
            logger.warning(
                "Batch job recovery webhook deferred",
                extra={"job_id": str(job_id), "error_class": type(exc).__name__},
            )
            try:
                await self.db.rollback()
            except Exception:
                pass

    async def _is_terminal(self, job_id: uuid.UUID) -> bool:
        await self._clean_session()
        async with self.db.begin():
            job = await self.db.scalar(
                select(BatchJob)
                .where(BatchJob.id == job_id)
                .execution_options(populate_existing=True)
            )
            return bool(job is not None and job.state in _TERMINAL_STATES)

    async def cleanup(self, job_id: uuid.UUID) -> CleanupResult:
        """Remove one terminal job's container without changing its result."""
        await self._clean_session()
        async with self.db.begin():
            job = await self.db.scalar(
                select(BatchJob)
                .where(BatchJob.id == job_id)
                .execution_options(populate_existing=True)
            )
            if job is None:
                return CleanupResult(job_id=job_id, state="missing", attempts=0)
            if job.state not in _TERMINAL_STATES:
                return CleanupResult(
                    job_id=job_id,
                    state=CLEANUP_PENDING,
                    attempts=int(job.cleanup_attempts or 0),
                )
            if job.cleanup_state == CLEANUP_COMPLETE:
                return CleanupResult(
                    job_id=job_id,
                    state=CLEANUP_COMPLETE,
                    attempts=int(job.cleanup_attempts or 0),
                )
            container_id = job.container_id
            container_name = job.container_name
            fencing_token = job.fencing_token
            attempts = int(job.cleanup_attempts or 0)
            volume_name = (
                await self.db.scalar(select(Volume.name).where(Volume.id == job.volume_id))
                if job.volume_id is not None
                else None
            )
            # Import lazily because the runtime delegates terminal work here.
            from app.services.batch_job_runtime import BatchJobRuntimeService, _snapshot

            snapshot = _snapshot(job, volume_name=volume_name)

        outcome = await self._remove_runtime(
            job_id=job_id,
            fencing_token=fencing_token,
            container_id=container_id,
            container_name=container_name,
        )
        if outcome.complete:
            runtime = BatchJobRuntimeService(self.db, self.driver, finalizer=self)
            snapshot = await runtime.recover_preparation_helper(snapshot)
            if await runtime.helper_state(snapshot) != "absent":
                outcome = _CleanupOutcome(complete=False, retained=True)
        now = utc_now()
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self.db.scalar(
                select(BatchJob)
                .where(BatchJob.id == job_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if job is None or job.state not in _TERMINAL_STATES:
                return CleanupResult(
                    job_id=job_id,
                    state=CLEANUP_PENDING,
                    attempts=attempts,
                    retained=outcome.retained,
                )
            if job.container_id != container_id:
                # A later verified observation recorded a different runtime.
                return CleanupResult(
                    job_id=job_id,
                    state=CLEANUP_PENDING,
                    attempts=attempts,
                    retained=True,
                )
            job.cleanup_attempts = int(job.cleanup_attempts or 0) + 1
            job.last_cleanup_at = now
            if outcome.complete:
                job.cleanup_state = CLEANUP_COMPLETE
                # The secret lived only inside the removed container, so a
                # complete cleanup is the proof it is gone. Never-staged pins
                # end failed (nothing was delivered); staged/delivered pins
                # end cleaned. Cleanup failure leaves the row untouched.
                secret_use = await self.db.scalar(
                    select(BatchJobSecretUse)
                    .where(BatchJobSecretUse.job_id == job_id)
                    .execution_options(populate_existing=True)
                )
                if secret_use is not None:
                    if secret_use.state in (USE_STAGED, USE_DELIVERED):
                        secret_use.state = USE_CLEANED
                    elif secret_use.state == USE_AUTHORIZED:
                        secret_use.state = USE_FAILED
                    if secret_use.state in (USE_CLEANED, USE_FAILED):
                        secret_use.cleaned_at = now
                        secret_use.updated_at = now
            job.updated_at = now
            if not outcome.complete:
                logger.warning(
                    "Batch job container retained for cleanup retry",
                    extra={
                        "job_id": str(job_id),
                        "error_class": outcome.error_class,
                    },
                )
            return CleanupResult(
                job_id=job_id,
                state=CLEANUP_COMPLETE if outcome.complete else CLEANUP_PENDING,
                attempts=job.cleanup_attempts,
                retained=outcome.retained or not outcome.complete,
            )

    async def _remove_runtime(
        self,
        *,
        job_id: uuid.UUID,
        fencing_token: uuid.UUID,
        container_id: str | None,
        container_name: str | None,
    ) -> _CleanupOutcome:
        resolved_id = container_id
        if resolved_id is None and container_name:
            try:
                resolved_id = await self.driver.get_container_by_name(container_name)
            except Exception as exc:
                return _CleanupOutcome(
                    complete=False,
                    retained=True,
                    error_class=type(exc).__name__,
                )
            if resolved_id is None:
                try:
                    info = await self.driver.get_container_info(container_name)
                except ContainerDriverError as exc:
                    if _status(exc) == 404:
                        return _CleanupOutcome(complete=True)
                    return _CleanupOutcome(
                        complete=False,
                        retained=True,
                        error_class=type(exc).__name__,
                    )
                except Exception as exc:
                    return _CleanupOutcome(
                        complete=False,
                        retained=True,
                        error_class=type(exc).__name__,
                    )
                identifier = info.get("Id")
                if isinstance(identifier, str) and identifier:
                    resolved_id = identifier
                else:
                    return _CleanupOutcome(
                        complete=False,
                        retained=True,
                        error_class="unresolved_container",
                    )
            try:
                info = await self.driver.get_container_info(resolved_id)
            except Exception as exc:
                return _CleanupOutcome(
                    complete=False,
                    retained=True,
                    error_class=type(exc).__name__,
                )
            labels = _safe_labels(info)
            if (
                labels.get("nukelab.job.id") != str(job_id)
                or labels.get("nukelab.job.fence") != str(fencing_token)
                or labels.get("nukelab.workload") != "job"
            ):
                # A colliding deterministic name is never ours to remove.
                return _CleanupOutcome(
                    complete=False,
                    retained=True,
                    error_class="identity_mismatch",
                )
        if resolved_id is None:
            return _CleanupOutcome(complete=True)
        try:
            await self.driver.delete_container(resolved_id, force=False)
        except ContainerDriverError as exc:
            if _status(exc) == 404:
                return _CleanupOutcome(complete=True)
            return _CleanupOutcome(
                complete=False,
                retained=True,
                error_class=type(exc).__name__,
            )
        except Exception as exc:
            return _CleanupOutcome(
                complete=False,
                retained=True,
                error_class=type(exc).__name__,
            )
        return _CleanupOutcome(complete=True)


@dataclass(frozen=True, slots=True)
class _ReleaseOutcome:
    job: BatchJob | None = None
    applied: bool = False
    already_terminal: bool = False
    executor_unconfirmed: bool = False
    error: str | None = None


__all__ = [
    "BatchJobFinalizer",
    "CLEANUP_COMPLETE",
    "CLEANUP_PENDING",
    "CleanupResult",
    "FinalizeResult",
    "JobReleaseProof",
    "ReleaseKind",
]
