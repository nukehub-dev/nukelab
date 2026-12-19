# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Batch job admission: prove the approved artifact, then reserve once.

The runtime lane must not create containers from this module. Admission proves
the persisted revision identity outside the shared lock, rechecks current policy
and accounting under that lock, writes the durable reservation plus exclusive
volume guard in one transaction, and returns a frozen :class:`JobAdmission`.
"""

from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.container.driver import ContainerDriver, ContainerDriverError
from app.core.logging import get_logger
from app.core.permissions import Permission
from app.core.security import has_permission
from app.core.time_utils import utc_now
from app.models.batch_job import (
    ACTIVE_JOB_STATES,
    TERMINAL_JOB_STATES,
    BatchJob,
    BatchJobLog,
)
from app.models.credit_hold import CreditHold
from app.models.environment_revision import EnvironmentRevision
from app.models.environment_template import EnvironmentTemplate
from app.models.server_plan import ServerPlan
from app.models.user import User
from app.models.volume import Volume
from app.models.volume_operation import VolumeOperation
from app.models.workload_secret import USE_AUTHORIZED, USE_FAILED, BatchJobSecretUse
from app.schemas.environment_manifest import ImageIdentity
from app.services.admission_service import acquire_admission_lock
from app.services.batch_job_evidence import ExecutionDisposition, JobExecutionEvidence
from app.services.batch_job_retry_service import maybe_stamp_retry_intent
from app.services.credit_hold_service import (
    HELD,
    RELEASED,
    CreditHoldError,
    CreditHoldService,
)
from app.services.environment_revision_service import (
    EnvironmentRevisionService,
    RevisionUnavailable,
)
from app.services.environment_service import EnvironmentService
from app.services.gpu_allocator import GpuAllocatorService
from app.services.job_input_volumes import parse_input_volumes
from app.services.job_output_evidence import collect_output_evidence
from app.services.plan_service import PlanService
from app.services.quota_service import QuotaService
from app.services.registry_artifact_service import RegistryArtifactService
from app.services.registry_client import RegistryError, VerifiedImage
from app.services.resource_pool_service import ResourcePoolService
from app.services.storage_capability_service import (
    SelectedVolumeStorageProof,
    StorageCapabilityService,
)
from app.services.volume_access_service import VolumeAccessService
from app.services.volume_operation_service import (
    ACTIVE_STATES as ACTIVE_VOLUME_STATES,
)
from app.services.volume_operation_service import (
    VolumeOperationError,
    acquire_volume_operations,
    transition_volume_operation,
)
from app.services.workload_secret_service import (
    SecretPinUnavailable,
    validate_pinned_secret,
)

_RESERVED_JOB_STATES = tuple(state for state in ACTIVE_JOB_STATES if state != "queued")
_TERMINAL_JOB_STATES = frozenset(TERMINAL_JOB_STATES)
_BUSY_VOLUME_STATUSES = frozenset({"restoring", "restore_failed", "deleting"})
_OUTCOME_STATES = frozenset({"succeeded", "failed", "cancelled", "timed_out", "expired"})
_POLICY_PROOF = "control_plane"
_ARTIFACT_PROOF = "artifact"
_RUNTIME_PROOF = "runtime"

logger = get_logger(__name__)


class JobAdmissionError(ValueError):
    """A typed admission/finalization conflict for the runtime lane."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class JobAdmission:
    """One committed reservation and the exact runtime inputs the lane may use."""

    job_id: uuid.UUID
    owner_id: uuid.UUID
    revision_id: uuid.UUID
    plan_id: uuid.UUID
    volume_id: uuid.UUID
    volume_name: str
    container_name: str
    fencing_token: uuid.UUID
    volume_fencing_token: uuid.UUID
    image: str
    runtime_identity: dict
    toolchain_identity: dict | None
    toolchain_mounts: list[str]
    configuration: dict
    cpu: float
    memory_mib: int
    disk_mib: int
    max_runtime_seconds: int
    # Exclusive GPU reservation journaled at admission. ``gpu_devices`` holds
    # allocator pool names in exclusive mode and is empty in shared/legacy
    # mode (driver falls back to the configured CDI device / count).
    gpu_count: int = 0
    gpu_devices: tuple[str, ...] = ()
    # Frozen read-only input mounts: volume_id, daemon volume_name,
    # mount_path, target ("/inputs/<slug>"), visibility and guard token.
    input_volumes: list[dict] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class _ProofInput:
    runtime_identity: ImageIdentity
    toolchain_identity: ImageIdentity | None
    configuration: dict


class _ProofFailure(Exception):
    def __init__(self, reason: str, proof_class: str):
        self.reason = reason
        self.proof_class = proof_class
        super().__init__(reason)


def _parse_identity(value: object) -> ImageIdentity | None:
    if not isinstance(value, dict):
        return None
    try:
        return ImageIdentity.model_validate(value)
    except ValueError:
        return None


def _identity_key(identity: ImageIdentity) -> tuple:
    return (
        identity.local_id,
        identity.os,
        identity.architecture,
        identity.registry_verified,
        identity.verified_reference,
        identity.manifest_digest,
    )


def _identity_payload(identity: ImageIdentity) -> dict:
    payload = identity.model_dump(mode="json")
    payload["image"] = identity.spawn_reference
    payload["spawn_reference"] = identity.spawn_reference
    payload["platform"] = {
        "os": identity.os,
        "architecture": identity.architecture,
        "variant": identity.variant,
    }
    return payload


def _safe_memory_mib(value: object) -> int | None:
    try:
        return int(ResourcePoolService._parse_memory(str(value or "0")))
    except (TypeError, ValueError):
        return None


def _snapshot_plan_values(snapshot: object) -> dict | None:
    if not isinstance(snapshot, dict):
        return None
    try:
        cpu = float(snapshot.get("cpu") or 0)
        memory_mib = int(snapshot.get("memory_mib") or 0)
        disk_mib = int(snapshot.get("disk_mib") or 0)
        gpu_count = int(snapshot.get("gpu_count") or 0)
        cost_per_hour = int(snapshot.get("cost_per_hour") or 0)
    except (TypeError, ValueError):
        return None
    return {
        "cpu": cpu,
        "memory_mib": memory_mib,
        "disk_mib": disk_mib,
        "gpu_count": gpu_count,
        "cost_per_hour": cost_per_hour,
    }


def _current_plan_values(plan: ServerPlan) -> dict | None:
    memory_mib = _safe_memory_mib(plan.memory_limit)
    disk_mib = _safe_memory_mib(plan.disk_limit)
    if memory_mib is None or disk_mib is None:
        return None
    try:
        return {
            "cpu": float(plan.cpu_limit or 0),
            "memory_mib": memory_mib,
            "disk_mib": disk_mib,
            "gpu_count": int(plan.gpu_limit or 0),
            "cost_per_hour": int(plan.cost_per_hour or 0),
        }
    except (TypeError, ValueError):
        return None


def _bounded_log_text(value: str) -> tuple[str, bool, int]:
    """Keep the newest UTF-8 bytes within the configured retention cap."""
    encoded = value.encode("utf-8", errors="replace")
    limit = settings.batch_jobs_log_tail_bytes
    if len(encoded) <= limit:
        return value, False, len(encoded)
    return encoded[-limit:].decode("utf-8", errors="ignore"), True, len(encoded)


class BatchJobAdmissionService:
    """Owner-scoped admission into the shared platform reservation model."""

    def __init__(
        self,
        db: AsyncSession,
        driver: ContainerDriver,
        *,
        artifacts: RegistryArtifactService | None = None,
    ):
        self.db = db
        self.driver = driver
        self.artifacts = artifacts or RegistryArtifactService.from_settings(driver)

    async def _clean_session(self) -> None:
        if self.db.new or self.db.dirty or self.db.deleted:
            raise RuntimeError("Batch job admission requires a clean session")
        if self.db.in_transaction():
            await self.db.rollback()

    async def _locked_job(self, job_id: uuid.UUID) -> BatchJob | None:
        return await self.db.scalar(
            select(BatchJob)
            .where(BatchJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    async def _load_storage_proof(self, job_id: uuid.UUID) -> SelectedVolumeStorageProof | None:
        """Probe the selected volume outside the admission lock.

        The proof snapshots the exact volume identity/capacity/usage, the plan
        disk allocation, and the enforcement policy. Native XFS queries must
        stay outside the shared lock; admission re-reads the volume and compares
        the snapshot under the lock before taking the writer guard.
        """
        await self._clean_session()
        try:
            result = await self.db.execute(
                select(ServerPlan, Volume, BatchJob.scheduled_for, BatchJob.activated_at)
                .select_from(BatchJob)
                .outerjoin(ServerPlan, ServerPlan.id == BatchJob.plan_id)
                .outerjoin(Volume, Volume.id == BatchJob.volume_id)
                .where(BatchJob.id == job_id, BatchJob.state == "queued")
                .execution_options(populate_existing=True)
            )
            row = result.one_or_none()
            if row is None:
                return None
            plan, volume, scheduled_for, activated_at = row
            if scheduled_for is not None and activated_at is None and scheduled_for > utc_now():
                return None
            if plan is None:
                raise _ProofFailure("plan_unavailable", _POLICY_PROOF)
            if volume is None:
                raise _ProofFailure("volume_unavailable", _POLICY_PROOF)
            try:
                plan_limit = StorageCapabilityService.plan_storage_bytes(plan)
            except (TypeError, ValueError) as exc:
                raise _ProofFailure("plan_changed", _POLICY_PROOF) from exc
            storage_input = StorageCapabilityService.selected_volume_input(volume)
        finally:
            await self.db.rollback()
        return await StorageCapabilityService.probe_selected_volume_async(
            storage_input, plan_limit_bytes=plan_limit, driver=self.driver
        )

    async def _load_proof_input(self, job_id: uuid.UUID) -> _ProofInput | None:
        """Read the frozen submission snapshot and immutable revision metadata."""
        await self._clean_session()
        job = await self.db.scalar(
            select(BatchJob).where(BatchJob.id == job_id).execution_options(populate_existing=True)
        )
        if job is None or job.state != "queued":
            await self.db.rollback()
            return None
        if self._is_dormant(job, utc_now()):
            # Not yet due: leave the dormant row queued and unexpired.
            await self.db.rollback()
            return None
        if self._before_next_attempt(job, utc_now()):
            await self.db.rollback()
            return None
        if self._queue_deadline_passed(job, utc_now()):
            await self.db.rollback()
            await self._update_queued(job_id)
            return None
        snapshot = job.revision_snapshot if isinstance(job.revision_snapshot, dict) else {}
        runtime = _parse_identity(snapshot.get("runtime_identity"))
        configuration = snapshot.get("configuration")
        if runtime is None or not isinstance(configuration, dict):
            await self.db.rollback()
            raise _ProofFailure("revision_unavailable", _POLICY_PROOF)

        revision = await self.db.scalar(
            select(EnvironmentRevision)
            .where(EnvironmentRevision.id == job.revision_id)
            .execution_options(populate_existing=True)
        )
        if revision is None or revision.revoked:
            await self.db.rollback()
            raise _ProofFailure("revision_unavailable", _POLICY_PROOF)
        approved_runtime = _parse_identity(revision.runtime_identity)
        if approved_runtime is None or _identity_key(approved_runtime) != _identity_key(runtime):
            await self.db.rollback()
            raise _ProofFailure("revision_unavailable", _POLICY_PROOF)

        toolchain = None
        if revision.toolchain_identity is not None:
            toolchain = _parse_identity(revision.toolchain_identity)
            if toolchain is None:
                await self.db.rollback()
                raise _ProofFailure("revision_unavailable", _POLICY_PROOF)
        proof = _ProofInput(
            runtime_identity=runtime,
            toolchain_identity=toolchain,
            configuration=copy.deepcopy(configuration),
        )
        # Release the read transaction before any external artifact proof.
        await self.db.rollback()
        return proof

    @staticmethod
    def _verified_image(identity: ImageIdentity) -> VerifiedImage:
        if (
            identity.verified_reference is None
            or identity.manifest_digest is None
            or identity.descriptor_media_type is None
        ):
            raise _ProofFailure("revision_unavailable", _POLICY_PROOF)
        try:
            return VerifiedImage(
                requested_reference=identity.requested_reference,
                verified_reference=identity.verified_reference,
                manifest_digest=identity.manifest_digest,
                index_digest=identity.index_digest,
                descriptor_media_type=identity.descriptor_media_type,
                os=identity.os,
                architecture=identity.architecture,
                variant=identity.variant,
            )
        except ValueError:
            raise _ProofFailure("revision_unavailable", _POLICY_PROOF) from None

    @staticmethod
    def _registry_failure(code: str) -> tuple[str, str]:
        if code == "artifact_missing":
            return "artifact_missing", _ARTIFACT_PROOF
        return "runtime_unverifiable", _RUNTIME_PROOF

    async def _prove_identity(self, approved: ImageIdentity) -> ImageIdentity:
        """Prove the approved artifact without resolving a moved tag."""
        if approved.registry_verified:
            verified = self._verified_image(approved)
            try:
                local = await self.artifacts.ensure_local(verified)
            except RegistryError as exc:
                raise _ProofFailure(*self._registry_failure(exc.code)) from None
            if (local.local_id, local.os, local.architecture) != (
                approved.local_id,
                approved.os,
                approved.architecture,
            ):
                raise _ProofFailure("revision_unavailable", _POLICY_PROOF)
            return local

        if not await self.driver.image_exists(approved.local_id):
            raise _ProofFailure("artifact_missing", _ARTIFACT_PROOF)
        try:
            raw = await self.driver.resolve_image(approved.local_id)
        except ContainerDriverError:
            raise _ProofFailure("artifact_missing", _ARTIFACT_PROOF) from None
        actual = _parse_identity(raw)
        if actual is None or actual.registry_verified:
            raise _ProofFailure("runtime_unverifiable", _RUNTIME_PROOF)
        if (actual.local_id, actual.os, actual.architecture) != (
            approved.local_id,
            approved.os,
            approved.architecture,
        ):
            raise _ProofFailure("revision_unavailable", _POLICY_PROOF)
        return actual

    async def _prove_artifacts(
        self, proof: _ProofInput
    ) -> tuple[ImageIdentity, ImageIdentity | None]:
        runtime = await self._prove_identity(proof.runtime_identity)
        toolchain = (
            await self._prove_identity(proof.toolchain_identity)
            if proof.toolchain_identity is not None
            else None
        )
        return runtime, toolchain

    async def _release_hold(self, job: BatchJob) -> None:
        """Release an active hold without charging; safe to repeat."""
        released = await CreditHoldService.release(self.db, job.id)
        # A dormant scheduled paid job that fails before its deferred hold was
        # created keeps billing_state "none": no hold ever existed to release.
        if released or job.billing_state == HELD:
            job.billing_state = RELEASED
            job.charged_credits = 0

    async def _mark_secret_use_terminal(self, job: BatchJob, now) -> None:
        """A queued job failing before reservation never received its secret."""
        use = await self.db.scalar(
            select(BatchJobSecretUse)
            .where(BatchJobSecretUse.job_id == job.id)
            .execution_options(populate_existing=True)
        )
        if use is not None and use.state == USE_AUTHORIZED:
            use.state = USE_FAILED
            use.cleaned_at = now
            use.updated_at = now

    async def _release_gpu(self, job: BatchJob) -> None:
        """Release this job's exclusive GPU devices inside the caller txn.

        Only terminal paths call this: admission failures that never reserved
        devices are a no-op delete, the fenced finalizer calls it after
        executor-termination proof, and recovery-required rows never reach it.
        """
        await GpuAllocatorService(self.db).release_for_job(str(job.id), commit=False)

    async def _fail_job(self, job: BatchJob, reason: str, proof_class: str, now) -> None:
        await self._release_gpu(job)
        await self._release_hold(job)
        await self._mark_secret_use_terminal(job, now)
        job.state = "failed"
        job.outcome_code = "failed"
        job.reason_code = reason
        job.proof_class = proof_class
        job.state_changed_at = now
        job.finished_at = now
        job.result_recorded_at = now
        job.reservation_active = False
        job.updated_at = now
        # Policy failures classify as non-retryable, so this is a no-op for
        # every admission failure today; stamping here keeps one funnel.
        maybe_stamp_retry_intent(job, now)

    async def _expire_job(self, job: BatchJob, now) -> None:
        await self._release_gpu(job)
        await self._release_hold(job)
        await self._mark_secret_use_terminal(job, now)
        job.state = "expired"
        job.outcome_code = "expired"
        job.reason_code = "queue_expired"
        job.proof_class = _POLICY_PROOF
        job.state_changed_at = now
        job.finished_at = now
        job.result_recorded_at = now
        job.reservation_active = False
        job.updated_at = now
        # Expired queued jobs never retry.
        maybe_stamp_retry_intent(job, now)

    @staticmethod
    def _is_dormant(job: BatchJob, now: datetime) -> bool:
        """A scheduled job that has not reached its activation instant yet."""
        return (
            getattr(job, "scheduled_for", None) is not None
            and getattr(job, "activated_at", None) is None
            and job.scheduled_for > now
        )

    @staticmethod
    def _before_next_attempt(job: BatchJob, now: datetime) -> bool:
        """A queued retry child whose backoff instant has not arrived yet.

        Such rows simply wait: admission neither expires nor fails them, and
        their queue deadline (next_attempt_at + TTL) cannot have passed
        while the backoff instant is still in the future.
        """
        next_attempt_at = getattr(job, "next_attempt_at", None)
        return next_attempt_at is not None and next_attempt_at > now

    @staticmethod
    def _queue_deadline_passed(job: BatchJob, now: datetime) -> bool:
        # Dormant scheduled jobs never expire: their queue deadline is only
        # stamped at activation.
        if BatchJobAdmissionService._is_dormant(job, now):
            return False
        return job.queue_expires_at is not None and job.queue_expires_at <= now

    async def _update_queued(
        self, job_id: uuid.UUID, reason: str | None = None, proof_class: str | None = None
    ) -> bool:
        """Apply expiry first, then any preflight failure or deferral."""
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(job_id)
            if job is None or job.state != "queued":
                return False
            now = utc_now()
            if self._is_dormant(job, now):
                return False
            if self._before_next_attempt(job, now):
                return False
            if self._queue_deadline_passed(job, now):
                await self._expire_job(job, now)
            elif reason is None:
                return False
            elif proof_class is not None:
                await self._fail_job(job, reason, proof_class, now)
            else:
                job.reason_code = reason
                job.updated_at = now
            return True

    async def admit(
        self, job_id: uuid.UUID, *, executor_id: uuid.UUID | None
    ) -> JobAdmission | None:
        """Prove artifacts, then reserve capacity, quota and the volume writer."""
        # Storage probing is read-only and deliberately outside every admission
        # lock. Host-level capability remains an operator preflight; admission
        # proves the exact selected volume's quota below.
        try:
            proof = await self._load_proof_input(job_id)
        except _ProofFailure as failure:
            await self._update_queued(job_id, failure.reason, failure.proof_class)
            return None
        if proof is None:
            return None

        try:
            runtime, toolchain = await self._prove_artifacts(proof)
        except _ProofFailure as failure:
            await self._update_queued(job_id, failure.reason, failure.proof_class)
            return None

        try:
            storage_proof = await self._load_storage_proof(job_id)
        except _ProofFailure as failure:
            await self._update_queued(job_id, failure.reason, failure.proof_class)
            return None
        except Exception as exc:
            logger.warning(
                "Batch job selected-volume storage proof failed",
                extra={"job_id": str(job_id), "error_class": type(exc).__name__},
            )
            await self._update_queued(job_id, "storage_limits_unenforced")
            return None
        if storage_proof is None:
            return None
        selected_storage = storage_proof
        if not selected_storage.capacity_ok:
            await self._update_queued(job_id, "quota_exceeded", _POLICY_PROOF)
            return None
        if selected_storage.required and not selected_storage.enforced:
            logger.info(
                "Batch job selected-volume storage enforcement unavailable",
                extra={
                    "job_id": str(job_id),
                    "reason_code": selected_storage.reason_code or "storage_limits_unenforced",
                },
            )
            await self._update_queued(job_id, "storage_limits_unenforced")
            return None

        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(job_id)
            if job is None or job.state != "queued":
                return None

            now = utc_now()
            if self._is_dormant(job, now):
                return None
            if self._before_next_attempt(job, now):
                return None
            # Activation: the queue deadline (and, for paid jobs, the credit
            # hold below) starts at the first locked admission attempt at or
            # after scheduled_for — never at submission time.
            if getattr(job, "scheduled_for", None) is not None and job.activated_at is None:
                job.activated_at = now
                job.queue_expires_at = now + timedelta(
                    seconds=settings.batch_jobs_queue_ttl_seconds
                )
            if self._queue_deadline_passed(job, now):
                await self._expire_job(job, now)
                return None

            user = await self.db.scalar(
                select(User).where(User.id == job.user_id).execution_options(populate_existing=True)
            )
            if (
                user is None
                or not user.is_active
                or not has_permission(user, Permission.JOBS_WRITE_OWN)
            ):
                await self._fail_job(job, "permission_revoked", _POLICY_PROOF, now)
                return None
            cohort = settings.batch_jobs_allowed_user_id_set
            if cohort and user.id not in cohort:
                await self._fail_job(job, "cohort_not_allowed", _POLICY_PROOF, now)
                return None

            async def authorize_template(template: EnvironmentTemplate) -> None:
                if (
                    user is None
                    or not user.is_active
                    or not has_permission(user, Permission.JOBS_WRITE_OWN)
                    or not await EnvironmentService(self.db).can_user_use_env(
                        str(template.id), user.role
                    )
                ):
                    raise RevisionUnavailable("The approved environment is unavailable")

            try:
                revision = await EnvironmentRevisionService(
                    self.db, authorize_template
                ).require_available(job.revision_id)
            except RevisionUnavailable:
                await self._fail_job(job, "revision_unavailable", _POLICY_PROOF, now)
                return None

            template = await self.db.scalar(
                select(EnvironmentTemplate)
                .where(EnvironmentTemplate.id == revision.template_id)
                .execution_options(populate_existing=True)
            )
            snapshot = job.revision_snapshot if isinstance(job.revision_snapshot, dict) else {}
            snapshot_environment_id = snapshot.get("environment_id")
            if (
                template is None
                or not template.is_active
                or str(template.id) != str(snapshot_environment_id)
            ):
                await self._fail_job(job, "revision_unavailable", _POLICY_PROOF, now)
                return None

            # Secret pin revalidation under the admission lock: a secret
            # revoked/rotated or re-scoped since submission fails the queued
            # job truthfully before any reservation or runtime exists.
            try:
                await validate_pinned_secret(
                    self.db,
                    job_id=job.id,
                    owner_id=job.user_id,
                    template_id=revision.template_id,
                )
            except SecretPinUnavailable:
                await self._fail_job(job, "secret_unavailable", _POLICY_PROOF, now)
                return None

            current_runtime = _parse_identity(revision.runtime_identity)
            current_toolchain = (
                _parse_identity(revision.toolchain_identity)
                if revision.toolchain_identity is not None
                else None
            )
            if (
                current_runtime is None
                or _identity_key(current_runtime) != _identity_key(runtime)
                or (proof.toolchain_identity is not None) != (current_toolchain is not None)
                or (
                    proof.toolchain_identity is not None
                    and current_toolchain is not None
                    and _identity_key(current_toolchain) != _identity_key(proof.toolchain_identity)
                )
            ):
                await self._fail_job(job, "revision_unavailable", _POLICY_PROOF, now)
                return None

            plan = await self.db.scalar(
                select(ServerPlan)
                .where(ServerPlan.id == job.plan_id)
                .execution_options(populate_existing=True)
            )
            if plan is None or not plan.is_active:
                await self._fail_job(job, "plan_unavailable", _POLICY_PROOF, now)
                return None
            if not await PlanService(self.db).can_user_use_plan(
                str(plan.id), user.role, str(user.id)
            ):
                await self._fail_job(job, "plan_unavailable", _POLICY_PROOF, now)
                return None
            if not plan.allow_batch_jobs:
                await self._fail_job(job, "plan_unavailable", _POLICY_PROOF, now)
                return None
            # GPU plans are admitted like CPU plans: allow_batch_jobs is the
            # sole opt-in, and the snapshot comparison below still fails a
            # plan whose gpu_count changed since submission as plan_changed.

            snapshot_values = _snapshot_plan_values(job.plan_snapshot)
            current_values = _current_plan_values(plan)
            if snapshot_values is None or current_values is None:
                await self._fail_job(job, "plan_changed", _POLICY_PROOF, now)
                return None
            if snapshot_values != current_values:
                await self._fail_job(job, "plan_changed", _POLICY_PROOF, now)
                return None
            if snapshot_values["cost_per_hour"] > 0:
                if not (settings.batch_jobs_allow_paid_plans and settings.credits_enabled):
                    await self._fail_job(job, "paid_plan_unsupported", _POLICY_PROOF, now)
                    return None
                if job.billing_mode != "paid":
                    await self._fail_job(job, "billing_unavailable", _POLICY_PROOF, now)
                    return None
                if job.billing_state != HELD:
                    # Deferred activation hold: scheduled submissions create
                    # no hold at submit time, so the first admission attempt
                    # creates (and balance-proves) it now, under the same
                    # admission -> user -> hold lock order as submission.
                    # Immediate jobs without a hold keep failing closed.
                    if getattr(job, "scheduled_for", None) is None:
                        await self._fail_job(job, "billing_unavailable", _POLICY_PROOF, now)
                        return None
                    try:
                        await CreditHoldService.create_hold(
                            self.db,
                            user_id=job.user_id,
                            job_id=job.id,
                            amount=int(job.authorized_credits or 0),
                        )
                    except CreditHoldError as exc:
                        await self._fail_job(
                            job,
                            "insufficient_credits"
                            if exc.code == "insufficient_credits"
                            else "billing_unavailable",
                            _POLICY_PROOF,
                            now,
                        )
                        return None
                    job.billing_state = HELD
                hold = await self.db.scalar(
                    select(CreditHold)
                    .where(CreditHold.job_id == job.id)
                    .execution_options(populate_existing=True)
                )
                if (
                    hold is None
                    or hold.state != HELD
                    or int(hold.amount) != int(job.authorized_credits or 0)
                ):
                    await self._fail_job(job, "billing_unavailable", _POLICY_PROOF, now)
                    return None
                # Lock the user row for the rest of the admission transaction so
                # a concurrent debit cannot spend the rechecked hold funding.
                funded_user = await self.db.scalar(
                    select(User)
                    .where(User.id == job.user_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if funded_user is None or int(funded_user.nuke_balance or 0) < int(hold.amount):
                    await self._fail_job(job, "insufficient_credits", _POLICY_PROOF, now)
                    return None
                user = funded_user

            volume = await self.db.scalar(
                select(Volume)
                .where(Volume.id == job.volume_id)
                .execution_options(populate_existing=True)
            )
            if volume is None or volume.owner_id != job.user_id or volume.visibility != "private":
                await self._fail_job(job, "volume_unavailable", _POLICY_PROOF, now)
                return None
            if volume.status in _BUSY_VOLUME_STATUSES:
                job.reason_code = "volume_busy"
                job.updated_at = now
                return None
            if volume.status != "active":
                await self._fail_job(job, "volume_unavailable", _POLICY_PROOF, now)
                return None

            # Frozen read-only inputs revalidate under this lock exactly like
            # the output volume: a revocation, deletion or status change
            # since submission fails the queued job truthfully instead of
            # mounting a volume the owner may no longer read. A busy input
            # only defers (volume_busy), mirroring the output-volume rule.
            try:
                parsed_inputs = parse_input_volumes(
                    getattr(job, "input_volumes", None),
                    output_volume_id=job.volume_id,
                )
            except ValueError:
                await self._fail_job(job, "volume_unavailable", _POLICY_PROOF, now)
                return None
            input_volume_rows: list[Volume] = []
            input_access = VolumeAccessService(self.db)
            for entry in parsed_inputs:
                input_volume = await self.db.scalar(
                    select(Volume)
                    .where(Volume.id == entry["volume_id"])
                    .execution_options(populate_existing=True)
                )
                if input_volume is None:
                    await self._fail_job(job, "volume_unavailable", _POLICY_PROOF, now)
                    return None
                if input_volume.status in _BUSY_VOLUME_STATUSES:
                    job.reason_code = "volume_busy"
                    job.updated_at = now
                    return None
                if input_volume.status != "active":
                    await self._fail_job(job, "volume_unavailable", _POLICY_PROOF, now)
                    return None
                if await input_access.job_input_access(input_volume, str(job.user_id)) is None:
                    await self._fail_job(job, "volume_unavailable", _POLICY_PROOF, now)
                    return None
                input_volume_rows.append(input_volume)

            locked_plan_bytes = StorageCapabilityService.plan_storage_bytes(plan)
            if not selected_storage.matches(volume, plan_limit_bytes=locked_plan_bytes):
                # The volume or plan changed after the native proof. Retry from
                # a fresh preflight rather than accepting stale evidence.
                job.reason_code = "waiting_capacity"
                job.updated_at = now
                return None
            if not selected_storage.ready:
                job.reason_code = "storage_limits_unenforced"
                job.updated_at = now
                return None

            owner_active = int(
                await self.db.scalar(
                    select(func.count())
                    .select_from(BatchJob)
                    .where(
                        BatchJob.user_id == job.user_id,
                        BatchJob.id != job.id,
                        BatchJob.state.in_(_RESERVED_JOB_STATES),
                    )
                )
                or 0
            )
            fleet_active = int(
                await self.db.scalar(
                    select(func.count())
                    .select_from(BatchJob)
                    .where(
                        BatchJob.id != job.id,
                        BatchJob.state.in_(_RESERVED_JOB_STATES),
                    )
                )
                or 0
            )
            fleet_cap = settings.batch_jobs_max_active_fleet
            if owner_active >= settings.batch_jobs_max_active_per_owner or (
                fleet_cap > 0 and fleet_active >= fleet_cap
            ):
                job.reason_code = "waiting_capacity"
                job.updated_at = now
                return None

            pool = ResourcePoolService(self.db)
            if not await pool.can_fit_resources(
                current_values["cpu"],
                f"{current_values['memory_mib']}m",
                f"{current_values['disk_mib']}m",
            ):
                job.reason_code = "waiting_capacity"
                job.updated_at = now
                return None

            # The user's GPU quota above is always enforced (recalculate_usage
            # counts reserved job GPUs); include_gpu_pool stays False so
            # physical scarcity waits here as gpu_wait instead of failing as
            # a quota rejection, mirroring server launch queueing.
            quota = await QuotaService(self.db).check_spawn_allowed(
                str(job.user_id),
                str(plan.id),
                commit=False,
                include_gpu_pool=False,
            )
            if not quota["allowed"]:
                await self._fail_job(job, "quota_exceeded", _POLICY_PROOF, now)
                return None

            # Exclusive GPU reservation, still before the volume guard: a
            # gpu_wait return must leave no guard (or device) behind, and a
            # later guard failure releases the devices below.
            gpu_count = int(current_values["gpu_count"] or 0)
            gpu_devices: list[str] = []
            if gpu_count > 0:
                if not settings.gpu_enabled:
                    # Mirror server launch truthfulness: a GPU plan on a
                    # deployment without GPU support fails the job.
                    await self._fail_job(job, "gpu_unavailable", _POLICY_PROOF, now)
                    return None
                allocator = GpuAllocatorService(self.db)
                if allocator.enabled():
                    if len(await allocator.available()) < gpu_count:
                        job.reason_code = "gpu_wait"
                        job.updated_at = now
                        return None
                    allocated = await allocator.allocate_for_job(
                        str(job.id), gpu_count, commit=False
                    )
                    if allocated is None:
                        # A concurrent admission won the device race.
                        job.reason_code = "gpu_wait"
                        job.updated_at = now
                        return None
                    gpu_devices = allocated

            # All mounted volumes (the RW output plus every RO input) take an
            # exclusive job_writer guard in this one transaction. The helper
            # locks volume rows in sorted id order and checks every volume
            # for an active conflict before inserting any guard row, so a
            # busy input leaves the job queued with no guard leaked on the
            # output (or any earlier input) volume.
            all_volume_ids = [volume.id] + [row.id for row in input_volume_rows]
            try:
                guards = await acquire_volume_operations(
                    self.db,
                    volume_ids=all_volume_ids,
                    owner_id=user.id,
                    operation_id=job.id,
                    kind="job_writer",
                )
            except VolumeOperationError as exc:
                if exc.code == "volume_busy":
                    # Still queued: hand the devices back for the next job.
                    await self._release_gpu(job)
                    job.reason_code = "volume_busy"
                    job.updated_at = now
                    return None
                if exc.code == "volume_unavailable":
                    # _fail_job releases the GPU reservation too.
                    await self._fail_job(job, "volume_unavailable", _POLICY_PROOF, now)
                    return None
                raise
            guards_by_volume = {row.volume_id: row for row in guards}
            if set(guards_by_volume) != set(all_volume_ids) or any(
                row.state not in ACTIVE_VOLUME_STATES for row in guards
            ):
                raise JobAdmissionError("operation_conflict")
            guard = guards_by_volume[volume.id]
            if parsed_inputs:
                # Freeze each input guard's fencing token into the snapshot
                # so terminal release fences every guard like the output's.
                enriched: list[dict] = []
                raw_snapshot = getattr(job, "input_volumes", None)
                snapshot_by_id: dict[uuid.UUID, dict] = {}
                if isinstance(raw_snapshot, list):
                    for entry in raw_snapshot:
                        if isinstance(entry, dict) and isinstance(entry.get("volume_id"), str):
                            try:
                                snapshot_by_id[uuid.UUID(entry["volume_id"])] = entry
                            except ValueError:
                                continue
                for entry in parsed_inputs:
                    frozen = dict(snapshot_by_id.get(entry["volume_id"]) or {})
                    frozen["volume_id"] = str(entry["volume_id"])
                    frozen["mount_path"] = entry["mount_path"]
                    frozen["guard_fencing_token"] = str(
                        guards_by_volume[entry["volume_id"]].fencing_token
                    )
                    enriched.append(frozen)
                job.input_volumes = enriched

            identity_payload = _identity_payload(runtime)
            toolchain_payload = _identity_payload(toolchain) if toolchain is not None else None
            configuration = copy.deepcopy(proof.configuration)
            toolchain_mounts = [
                str(path)
                for path in (configuration.get("tool_mounts") or [])
                if isinstance(path, str)
            ]
            if toolchain is not None and not toolchain_mounts:
                toolchain_mounts = ["/opt/nuke"]

            existing_snapshot = (
                copy.deepcopy(job.revision_snapshot)
                if isinstance(job.revision_snapshot, dict)
                else {}
            )
            job.revision_snapshot = {
                **existing_snapshot,
                "toolchain_identity": toolchain_payload,
                "toolchain_mounts": toolchain_mounts,
                "admitted_at": now.isoformat(),
            }

            job.state = "starting"
            job.reason_code = None
            job.reserved_at = now
            job.reservation_active = True
            job.reserved_cpu = current_values["cpu"]
            job.reserved_memory_mib = current_values["memory_mib"]
            job.reserved_disk_mib = current_values["disk_mib"]
            # Persisted in this same transaction, before the create
            # checkpoint can ever be journaled by the runtime lane.
            job.reserved_gpu = gpu_count
            job.reserved_gpu_devices = list(gpu_devices)
            job.volume_operation_id = job.id
            job.volume_fencing_token = guard.fencing_token
            job.runtime_identity = identity_payload
            job.container_name = f"nukelab-job-{job.id}"
            job.executor_id = executor_id
            job.heartbeat_at = now
            job.state_changed_at = now
            job.updated_at = now

            admission = JobAdmission(
                job_id=job.id,
                owner_id=user.id,
                revision_id=revision.id,
                plan_id=plan.id,
                volume_id=volume.id,
                volume_name=volume.name,
                container_name=job.container_name,
                fencing_token=job.fencing_token,
                volume_fencing_token=guard.fencing_token,
                image=runtime.spawn_reference,
                runtime_identity=identity_payload,
                toolchain_identity=toolchain_payload,
                toolchain_mounts=toolchain_mounts,
                configuration=configuration,
                cpu=current_values["cpu"],
                memory_mib=current_values["memory_mib"],
                disk_mib=current_values["disk_mib"],
                max_runtime_seconds=job.max_runtime_seconds,
                gpu_count=gpu_count,
                gpu_devices=tuple(gpu_devices),
                input_volumes=[
                    {
                        "volume_id": row.id,
                        "volume_name": row.name,
                        "display_name": row.display_name or row.name,
                        "mount_path": entry["mount_path"],
                        "target": "/" + entry["mount_path"],
                        "visibility": row.visibility,
                        "fencing_token": guards_by_volume[row.id].fencing_token,
                    }
                    for entry, row in zip(parsed_inputs, input_volume_rows, strict=True)
                ],
            )
            # The caller-visible reservation, guard and starting state commit once,
            # after all policy/accounting checks and before any runtime I/O.
            await self.db.commit()
            return admission

    async def mark_recovery_required(
        self,
        job_id: uuid.UUID,
        *,
        fencing_token: uuid.UUID,
        reason_code: str = "runtime_unverifiable",
    ) -> bool:
        """Retain protections without changing the executor claim or heartbeat."""
        await self._clean_session()
        applied = False
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(job_id)
            if job is None or job.state not in _RESERVED_JOB_STATES:
                return False
            if job.fencing_token != fencing_token:
                raise JobAdmissionError("operation_conflict")
            now = utc_now()
            job.state = "recovery_required"
            job.reason_code = reason_code
            job.state_changed_at = now
            job.updated_at = now
            applied = True
        if applied:
            # Post-commit system webhook, best-effort (see emit helper).
            try:
                import re as _re

                from app.services.system_webhook_service import (
                    EVENT_JOB_RECOVERY_REQUIRED,
                    emit_system_webhook,
                )

                safe_reason = (
                    reason_code
                    if isinstance(reason_code, str)
                    and _re.fullmatch(r"[a-z][a-z0-9_]{0,99}\Z", reason_code)
                    else "recovery_required"
                )
                await emit_system_webhook(
                    self.db,
                    EVENT_JOB_RECOVERY_REQUIRED,
                    {
                        "job_id": str(job_id),
                        "state": "recovery_required",
                        "outcome_code": safe_reason,
                    },
                )
            except Exception:
                pass
        return applied

    async def _release_volume_guard(self, job: BatchJob, *, succeeded: bool) -> None:
        """Release every guard this job holds: output plus all RO inputs.

        Called only with the terminal proof already verified (or the legacy
        never-dispatched release), inside the fenced terminal transaction.
        Guards release in sorted volume-id order, matching acquisition.
        The output guard fences on the job column; each input fences on the
        token frozen into its snapshot at admission, falling back to the
        guard row's own token for legacy rows.
        """
        operation_id = job.volume_operation_id or job.id
        if job.volume_id is None:
            return
        mounted: list[tuple[uuid.UUID, uuid.UUID | None]] = [
            (job.volume_id, job.volume_fencing_token)
        ]
        raw_inputs = getattr(job, "input_volumes", None)
        if isinstance(raw_inputs, list):
            for entry in raw_inputs:
                if not isinstance(entry, dict):
                    continue
                raw_id = entry.get("volume_id")
                if not isinstance(raw_id, str):
                    continue
                try:
                    volume_id = uuid.UUID(raw_id)
                except ValueError:
                    continue
                raw_token = entry.get("guard_fencing_token")
                token: uuid.UUID | None = None
                if isinstance(raw_token, str):
                    try:
                        token = uuid.UUID(raw_token)
                    except ValueError:
                        token = None
                mounted.append((volume_id, token))
        for volume_id, stored_token in sorted(mounted, key=lambda item: str(item[0])):
            guard = await self.db.scalar(
                select(VolumeOperation)
                .where(
                    VolumeOperation.operation_id == operation_id,
                    VolumeOperation.volume_id == volume_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if guard is None or guard.state not in ACTIVE_VOLUME_STATES:
                continue
            await transition_volume_operation(
                self.db,
                operation_id=operation_id,
                volume_id=volume_id,
                fencing_token=stored_token or guard.fencing_token,
                state="succeeded" if succeeded else "failed",
                executor_terminated=True,
            )

    async def _record_output_evidence(self, job: BatchJob) -> None:
        """Stat declared outputs while the job still holds the volume guard.

        Called only on a proof-backed terminal transition, before the guard
        is released, so the evidence describes the frozen volume. Rows that
        stay in recovery or have rejected proof never reach this helper.
        """
        if getattr(job, "output_evidence", None) is not None:
            return
        declared = list(getattr(job, "declared_outputs", None) or [])
        if not declared:
            job.output_evidence = []
            return
        volume_name = None
        if job.volume_id is not None:
            volume_name = await self.db.scalar(
                select(Volume.name).where(Volume.id == job.volume_id)
            )
        job.output_evidence = collect_output_evidence(volume_name, declared)

    async def _write_terminal_log(
        self,
        job: BatchJob,
        *,
        log_state: str | None,
        log_text: str | None,
        log_truncated: bool,
        log_size_bytes: int | None,
        log_expires_at: datetime | None,
        now: datetime,
    ) -> None:
        log_requested = (
            log_state is not None
            or log_text is not None
            or log_size_bytes is not None
            or log_expires_at is not None
            or log_truncated
        )
        if not log_requested:
            return
        existing = await self.db.get(
            BatchJobLog,
            job.id,
            with_for_update=True,
            populate_existing=True,
        )
        effective_truncated = bool(log_truncated)
        effective_size = (
            max(0, int(log_size_bytes))
            if log_size_bytes is not None
            else int(existing.size_bytes)
            if existing is not None
            else 0
        )
        if log_text is not None:
            text, bounded, original_size = _bounded_log_text(log_text)
            effective_truncated = bool(effective_truncated or bounded)
            if log_size_bytes is None:
                effective_size = original_size
            if existing is None:
                existing = BatchJobLog(
                    job_id=job.id,
                    text=text,
                    encoding="utf-8",
                    truncated=effective_truncated,
                    size_bytes=effective_size,
                    captured_at=now,
                    expires_at=log_expires_at or job.log_expires_at,
                )
                self.db.add(existing)
            else:
                existing.text = text
                existing.encoding = "utf-8"
                existing.truncated = effective_truncated
                existing.size_bytes = effective_size
                existing.captured_at = now
                if log_expires_at is not None:
                    existing.expires_at = log_expires_at

        if log_state is not None:
            job.log_state = log_state
        elif log_text is not None:
            job.log_state = "truncated" if effective_truncated else "available"
        if (
            log_state is not None
            or log_text is not None
            or log_size_bytes is not None
            or log_truncated
        ):
            job.log_truncated = effective_truncated
            job.log_size_bytes = effective_size
        if log_expires_at is not None:
            job.log_expires_at = log_expires_at

    async def _settle_billing(
        self, job: BatchJob, *, execution_evidence: JobExecutionEvidence | None
    ) -> None:
        """Settle from evidence supplied by the locked terminal transition.

        Untrusted timestamp evidence raises before any write. The caller's
        fenced transaction rolls back, leaving the reservation, guard and hold
        protected for recovery instead of coercing the charge to zero.
        """
        if job.billing_mode != "paid" and job.billing_state != HELD:
            job.charged_credits = 0
            if job.billing_state != RELEASED:
                job.billing_state = "none"
            return
        if (
            execution_evidence is None
            or execution_evidence.disposition == ExecutionDisposition.UNKNOWN
        ):
            raise CreditHoldError("settlement_evidence_untrusted")
        if execution_evidence.disposition == ExecutionDisposition.PROVED_UNSTARTED and (
            job.start_observed_at is not None or job.started_at is not None
        ):
            raise CreditHoldError("settlement_evidence_untrusted")
        settlement = await CreditHoldService.settle_batch_job(
            self.db,
            job_id=job.id,
            rate_per_hour=int(job.billing_rate_per_hour or 0),
            max_runtime_seconds=int(job.max_runtime_seconds or 0),
            execution_evidence=execution_evidence,
            description=f"Batch job usage: '{job.name}'",
            meta={
                "job_id": str(job.id),
                "authorized_credits": int(job.authorized_credits or 0),
            },
        )
        if settlement.state == "none":
            job.charged_credits = 0
            if job.billing_state != RELEASED:
                job.billing_state = "none"
            return
        job.charged_credits = int(settlement.charged)
        job.billing_transaction_id = settlement.transaction_id
        job.billing_state = settlement.state

    async def release_terminal(
        self,
        job_id: uuid.UUID,
        *,
        fencing_token: uuid.UUID,
        state: str,
        outcome_code: str,
        reason_code: str | None = None,
        proof_class: str | None = None,
        exit_code: int | None = None,
        executor_terminated: bool,
        started_at: datetime | None = None,
        finished_at: datetime | None = None,
        log_state: str | None = None,
        log_text: str | None = None,
        log_truncated: bool = False,
        log_size_bytes: int | None = None,
        log_expires_at: datetime | None = None,
        observed_runtime_identity: dict | None = None,
        execution_evidence: JobExecutionEvidence | None = None,
    ) -> BatchJob | None:
        """Apply a terminal result for a reservation that never dispatched I/O.

        A caller without confirmed executor termination receives
        ``executor_unconfirmed`` and the reservation/guard remain untouched.
        The bounded log payload and observed runtime identity commit atomically
        with the terminal state and guard release. Runtime-backed reservations
        must present a journal-bound proof through the finalizer.
        """
        if state not in _TERMINAL_JOB_STATES or outcome_code not in _OUTCOME_STATES:
            raise JobAdmissionError("invalid_operation")
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(job_id)
            if job is None:
                return None
            if job.fencing_token != fencing_token:
                raise JobAdmissionError("operation_conflict")
            if job.state in _TERMINAL_JOB_STATES and not job.reservation_active:
                return job
            if not executor_terminated:
                raise JobAdmissionError("executor_unconfirmed")
            if any(
                (
                    job.container_id,
                    job.prepare_requested_at,
                    job.prepared_at,
                    job.create_requested_at,
                    job.start_requested_at,
                    job.start_observed_at,
                    job.started_at,
                )
            ):
                raise JobAdmissionError("proof_required")
            if job.state in _TERMINAL_JOB_STATES:
                job.updated_at = utc_now()
                await self._settle_billing(job, execution_evidence=execution_evidence)
                await self._record_output_evidence(job)
                await self._release_volume_guard(job, succeeded=job.outcome_code == "succeeded")
                await self._release_gpu(job)
                job.reservation_active = False
                maybe_stamp_retry_intent(job, job.updated_at)
                return job
            if job.state not in _RESERVED_JOB_STATES:
                raise JobAdmissionError("job_not_active")
            now = utc_now()
            await self._settle_billing(job, execution_evidence=execution_evidence)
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
            await self._record_output_evidence(job)
            await self._release_volume_guard(job, succeeded=state == "succeeded")
            await self._release_gpu(job)
            await self._write_terminal_log(
                job,
                log_state=log_state,
                log_text=log_text,
                log_truncated=log_truncated,
                log_size_bytes=log_size_bytes,
                log_expires_at=log_expires_at,
                now=now,
            )
            maybe_stamp_retry_intent(job, now)
            return job


__all__ = [
    "BatchJobAdmissionService",
    "JobAdmission",
    "JobAdmissionError",
]
