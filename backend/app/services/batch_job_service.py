# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Owner-scoped single-run batch job persistence, queue intent and presentation.

This module owns durable submission, listing, cancellation and bounded log reads.
It deliberately has no dispatch, runtime, admission, volume-guard or billing side
effects: those lanes consume the journal fields written here.
"""

import base64
import copy
import hashlib
import logging
import re
import uuid
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.permissions import Permission
from app.core.security import has_permission
from app.core.time_utils import utc_now
from app.core.workload_secret_encryption import secrets_enabled
from app.models.batch_job import (
    ACTIVE_JOB_STATES,
    TERMINAL_JOB_STATES,
    BatchJob,
    BatchJobGroup,
    BatchJobLog,
)
from app.models.credit_hold import CreditHold
from app.models.environment_revision import EnvironmentRevision
from app.models.environment_template import EnvironmentTemplate
from app.models.server_plan import ServerPlan
from app.models.user import User
from app.models.volume import Volume
from app.models.workload_secret import USE_AUTHORIZED, USE_CLEANED, BatchJobSecretUse
from app.schemas.batch_job import (
    BatchJobBulkCancelItem,
    BatchJobBulkCancelResponse,
    BatchJobCloneRequest,
    BatchJobDetail,
    BatchJobGroupCancelResponse,
    BatchJobGroupDetail,
    BatchJobGroupListResponse,
    BatchJobListResponse,
    BatchJobSubmitRequest,
    BatchJobSummary,
    BatchJobSweepRequest,
    BillingMode,
    EligibleRevision,
    EligibleRevisionsResponse,
    JobAttemptSummary,
    JobBilling,
    JobCapabilitiesResponse,
    JobEnvironmentSummary,
    JobInputVolume,
    JobInputVolumeSummary,
    JobLimits,
    JobLogsResponse,
    JobLogSummary,
    JobOutputEvidence,
    JobPlanSummary,
    JobResult,
    JobRuntimeLimits,
    JobSecretSummary,
    JobVolumeSummary,
    RetryPolicy,
)
from app.schemas.environment_manifest import canonical_json
from app.services.activity_service import ActivityService
from app.services.admission_service import acquire_admission_lock
from app.services.batch_job_retry_service import normalize_retry_policy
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
from app.services.job_input_volumes import MAX_INPUT_VOLUMES, parse_input_volumes
from app.services.job_output_evidence import validate_declared_outputs
from app.services.plan_service import PlanService
from app.services.resource_pool_service import ResourcePoolService
from app.services.storage_capability_service import StorageCapabilityService
from app.services.volume_access_service import VolumeAccessService
from app.services.workload_secret_service import (
    SecretPinUnavailable,
    job_secret_summary,
    load_secret_use,
    resolve_secret_for_submit,
)

logger = logging.getLogger(__name__)

_ELIGIBLE_REVISION_LIMIT = 50
_ELIGIBLE_SCAN_LIMIT = 200
_MAX_NAME_LENGTH = 120
_MIN_RUNTIME_SECONDS = 60
_IDEMPOTENCY_KEY_RE = re.compile(r"[\x21-\x7e]{1,128}\Z")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SAFE_IMAGE_REFERENCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*(?:@sha256:[a-f0-9]{64})?\Z")
_ACTIVE_RESOURCE_STATES = tuple(state for state in ACTIVE_JOB_STATES if state != "queued")
_TERMINAL_STATES = frozenset(TERMINAL_JOB_STATES)
_CANCELLABLE_STATES = frozenset({"queued", "starting", "running"})

CANCEL_CANCELLED = "cancelled"
CANCEL_REQUESTED = "cancellation_requested"
CANCEL_ALREADY_CANCELLING = "already_cancelling"
CANCEL_ALREADY_TERMINAL = "already_terminal"
CANCEL_NOT_CANCELLABLE = "not_cancellable"
CANCEL_NOT_FOUND = "job_not_found"


@dataclass(frozen=True)
class CancelTransition:
    """Locked cancellation classification; the caller owns the transaction."""

    job: BatchJob | None
    previous_state: str | None
    outcome: str


@dataclass(frozen=True)
class SubmitLineage:
    """Internal lineage for server-created rows (retry children, sweep members).

    Public submissions never set this. Retry children carry the chain policy
    snapshot and the parent fingerprint so a re-driven spawn replays the same
    row; sweep members carry only their group id.
    """

    parent_id: uuid.UUID | None = None
    root_id: uuid.UUID | None = None
    attempt_number: int = 1
    retry_policy: dict | None = None
    next_attempt_at: datetime | None = None
    group_id: uuid.UUID | None = None
    fingerprint: str | None = None


_BUSY_VOLUME_STATUSES = frozenset({"restoring", "restore_failed", "deleting"})

_REASON_MESSAGES = {
    "waiting_capacity": "Waiting for capacity.",
    "gpu_wait": "Waiting for an available GPU.",
    "gpu_unavailable": "GPU support is disabled on this deployment.",
    "volume_busy": "The selected volume is busy.",
    "volume_unavailable": "A selected volume is no longer available.",
    "revision_unavailable": "The selected environment revision is unavailable.",
    "plan_unavailable": "The selected plan is unavailable.",
    "plan_changed": "The selected plan changed. Submit a new job.",
    "paid_plan_unsupported": "Paid batch jobs are disabled on this deployment.",
    "cohort_not_allowed": "This account is not in the batch job pilot cohort.",
    "permission_revoked": "This account is no longer permitted to run batch jobs.",
    "quota_exceeded": "The job exceeds the account resource quota.",
    "artifact_missing": "The approved environment artifact is unavailable.",
    "queue_expired": "The queued job expired. Submit a new job.",
    "scheduled": "Scheduled for a future time.",
    "scheduled_for_in_past": "The scheduled time must be in the future.",
    "storage_limits_unenforced": "Writable storage limits are not kernel-enforced on this host.",
    "insufficient_credits": "The account does not have enough credits.",
    "billing_unavailable": "Job credit authorization is unavailable. Submit a new job.",
    "job_deadline_exceeded": "The job exceeded its maximum runtime.",
    "recovery_required": (
        "Job outcome requires operator verification. Contact support before resubmitting."
    ),
    "request_cancelled": "Job cancelled.",
    "cancellation_requested": "Cancellation requested.",
    "runtime_unverifiable": "The runtime outcome could not be verified.",
    "settlement_evidence_untrusted": "Credits remain held until execution can be verified.",
    "secret_unavailable": "The workload secret for this job is unavailable.",
    "invalid_retry_policy": "The retry policy is outside the allowed bounds.",
    "retry_cost_cap_exceeded": (
        "The maximum possible cost across all retry attempts exceeds the per-job limit."
    ),
    "queue_full": "The queued job limit would be exceeded by this sweep.",
    "job_group_not_found": "This job group is unavailable or no longer exists.",
    "max_attempts_exceeded": "The retry chain has used all of its attempts.",
}


class JobError(Exception):
    """Typed owner-facing error carrying a stable code and HTTP status."""

    def __init__(self, code: str, status_code: int, field: str | None = None):
        super().__init__(code)
        self.code = code
        self.status_code = status_code
        self.field = field


def _safe_image_reference(runtime_identity: object) -> str | None:
    """Return only a registry-verified immutable reference, never raw configuration."""
    if not isinstance(runtime_identity, dict):
        return None
    if runtime_identity.get("registry_verified") is not True:
        return None
    verified = runtime_identity.get("verified_reference")
    if (
        isinstance(verified, str)
        and "@sha256:" in verified
        and _SAFE_IMAGE_REFERENCE_RE.fullmatch(verified)
    ):
        return verified
    return None


def _display_label(name: str, approved_at: datetime | None) -> str:
    approved = approved_at.strftime("%Y-%m-%d") if approved_at is not None else "unknown"
    return f"{name} — approved {approved}"


def _safe_memory_mib(value: str | None) -> int:
    try:
        return int(ResourcePoolService._parse_memory(value or "0"))
    except (TypeError, ValueError):
        return 0


def _plan_snapshot(plan: ServerPlan) -> dict[str, Any]:
    return {
        "id": str(plan.id),
        "name": plan.name,
        "cpu": plan.cpu_limit,
        "memory_mib": _safe_memory_mib(plan.memory_limit),
        "disk_mib": _safe_memory_mib(plan.disk_limit),
        "gpu_count": plan.gpu_limit or 0,
        "cost_per_hour": plan.cost_per_hour or 0,
    }


def _revision_snapshot(
    revision: EnvironmentRevision, template: EnvironmentTemplate
) -> dict[str, Any]:
    return {
        "revision_id": str(revision.id),
        "environment_id": str(template.id),
        "environment_name": template.name,
        "display_label": _display_label(template.name, revision.created_at),
        "fingerprint": revision.fingerprint,
        "template_fingerprint": revision.template_fingerprint,
        "portable_fingerprint": revision.portable_fingerprint,
        "image_reference": _safe_image_reference(revision.runtime_identity),
        "configuration": copy.deepcopy(revision.configuration),
        "runtime_identity": copy.deepcopy(revision.runtime_identity),
    }


def _volume_snapshot(volume: Volume) -> dict[str, Any]:
    return {
        "id": str(volume.id),
        "display_name": volume.display_name or volume.name,
        "visibility": volume.visibility,
    }


def _canonical_request_payload(
    *,
    name: str,
    revision_id: uuid.UUID,
    plan_id: uuid.UUID,
    volume_id: uuid.UUID,
    argv: list[str],
    max_runtime_seconds: int,
    scheduled_for: datetime | None = None,
    outputs: list[str] | None = None,
    secret_id: uuid.UUID | None = None,
    retry_policy: dict[str, int] | None = None,
    input_volumes: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": name,
        "revision_id": str(revision_id),
        "plan_id": str(plan_id),
        "volume_id": str(volume_id),
        "argv": list(argv),
        "max_runtime_seconds": max_runtime_seconds,
        "outputs": list(outputs or []),
    }
    # Immediate submissions keep the historical fingerprint byte-for-byte, so
    # replays of pre-scheduling rows still match. Scheduled submissions
    # distinguish their activation instant, and retryable submissions (more
    # than one total attempt) distinguish their frozen retry policy.
    if scheduled_for is not None:
        payload["scheduled_for"] = scheduled_for.isoformat()
    # Only the logical secret id enters the fingerprint (never its value or
    # version); secret-free submissions keep the historical fingerprint.
    if secret_id is not None:
        payload["secret_id"] = str(secret_id)
    if retry_policy is not None and int(retry_policy.get("max_attempts") or 1) > 1:
        payload["retry_policy"] = dict(retry_policy)
    # Input-free submissions keep the historical fingerprint byte-for-byte.
    if input_volumes:
        payload["input_volumes"] = [
            {"volume_id": str(entry["volume_id"]), "mount_path": entry["mount_path"]}
            for entry in input_volumes
        ]
    return payload


def _normalize_scheduled_for(value: datetime | None) -> datetime | None:
    """Naive datetimes are UTC by contract; aware ones convert to UTC naive."""
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _request_fingerprint(payload: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(payload).encode()).hexdigest()


def _ceil_div(numerator: int, denominator: int) -> int:
    return -(-numerator // denominator)


def _authorized_credits(rate_per_hour: int, max_runtime_seconds: int) -> int:
    if rate_per_hour <= 0:
        return 0
    return max(1, _ceil_div(rate_per_hour * max_runtime_seconds, 3600))


def _idempotency_key_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def _encode_cursor(created_at: datetime, job_id: uuid.UUID) -> str:
    raw = f"{created_at.isoformat()}|{job_id}"
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    try:
        padding = "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(f"{cursor}{padding}").decode()
        timestamp, separator, job_id = raw.partition("|")
        if not separator:
            raise ValueError("missing separator")
        created_at = datetime.fromisoformat(timestamp)
        if created_at.tzinfo is not None:
            created_at = created_at.astimezone(UTC).replace(tzinfo=None)
        return created_at, uuid.UUID(job_id)
    except (ValueError, TypeError) as exc:
        raise JobError("invalid_request", 422, field="cursor") from exc


class BatchJobService:
    """Transactional owner-facing job operations; callers own the session lifetime."""

    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def _cohort_allows(user: User) -> bool:
        cohort = settings.batch_jobs_allowed_user_id_set
        return not cohort or user.id in cohort

    # ── Capabilities and eligibility ────────────────────────────────────────

    async def capabilities(self, user: User) -> JobCapabilitiesResponse:
        # Reads remain available to owners while submission is disabled.
        enabled = has_permission(user, Permission.JOBS_READ_OWN)
        submission_enabled = bool(settings.batch_jobs_submission_enabled)
        permitted = has_permission(user, Permission.JOBS_WRITE_OWN)
        cohort_allowed = self._cohort_allows(user)
        storage = StorageCapabilityService.probe()
        can_submit = submission_enabled and permitted and cohort_allowed
        if not submission_enabled:
            reason_code = "feature_disabled"
        elif not permitted:
            reason_code = "permission_denied"
        elif not cohort_allowed:
            reason_code = "cohort_not_allowed"
        elif storage.required and not storage.enforced:
            # Fail closed rather than advertise a writable limit the kernel
            # cannot enforce. Probe failures are sanitized to one reason.
            can_submit = False
            reason_code = "storage_limits_unenforced"
        else:
            reason_code = None
        # Paid plans are advertised only when the operator enables settlement
        # and the credit subsystem itself is enabled.
        billing_mode: BillingMode = (
            "paid"
            if settings.batch_jobs_allow_paid_plans and settings.credits_enabled
            else "zero_cost"
        )
        return JobCapabilitiesResponse(
            enabled=enabled,
            can_submit=can_submit,
            billing_mode=billing_mode,
            secrets_enabled=secrets_enabled(),
            storage_limits_enforced=storage.enforced,
            storage_enforcement_required=storage.required,
            reason_code=reason_code,
            limits=JobLimits(
                max_active_jobs=settings.batch_jobs_max_active_per_owner,
                max_queued_jobs=settings.batch_jobs_max_queued_per_owner,
                default_runtime_seconds=settings.batch_jobs_default_runtime_seconds,
                max_runtime_seconds=settings.batch_jobs_max_runtime_seconds,
                queue_ttl_seconds=settings.batch_jobs_queue_ttl_seconds,
                max_argv_items=settings.batch_jobs_max_argv_items,
                max_input_bytes=settings.batch_jobs_max_input_bytes,
                log_tail_bytes=settings.batch_jobs_log_tail_bytes,
                log_retention_seconds=settings.batch_jobs_log_retention_seconds,
                max_retry_attempts=settings.batch_jobs_retry_max_attempts,
                retry_default_backoff_seconds=(settings.batch_jobs_retry_default_backoff_seconds),
                retry_max_backoff_seconds=settings.batch_jobs_retry_max_backoff_seconds,
                retry_max_total_credits_per_root=(
                    settings.batch_jobs_retry_max_total_credits_per_root
                ),
                sweep_max_children=settings.batch_jobs_sweep_max_children,
                max_input_volumes=MAX_INPUT_VOLUMES,
            ),
        )

    async def eligible_revisions(self, user: User) -> EligibleRevisionsResponse:
        environment_service = EnvironmentService(self.db)
        authorization_cache: dict[uuid.UUID, bool] = {}
        rows = (
            await self.db.execute(
                select(EnvironmentRevision, EnvironmentTemplate)
                .join(
                    EnvironmentTemplate,
                    EnvironmentTemplate.id == EnvironmentRevision.template_id,
                )
                .where(
                    EnvironmentRevision.revoked.is_(False),
                    EnvironmentTemplate.is_active.is_(True),
                )
                .order_by(
                    EnvironmentRevision.created_at.desc(),
                    EnvironmentRevision.id.desc(),
                )
                .limit(_ELIGIBLE_SCAN_LIMIT)
                .execution_options(populate_existing=True)
            )
        ).all()
        items: list[EligibleRevision] = []
        for revision, template in rows:
            authorized = authorization_cache.get(template.id)
            if authorized is None:
                authorized = await environment_service.can_user_use_env(str(template.id), user.role)
                authorization_cache[template.id] = authorized
            if not authorized:
                continue
            items.append(
                EligibleRevision(
                    revision_id=revision.id,
                    environment_id=template.id,
                    environment_name=template.name,
                    display_label=_display_label(template.name, revision.created_at),
                    fingerprint=revision.fingerprint,
                    portable_fingerprint=revision.portable_fingerprint,
                    image_reference=_safe_image_reference(revision.runtime_identity),
                    supports_jobs=True,
                    reason_code=None,
                )
            )
            if len(items) >= _ELIGIBLE_REVISION_LIMIT:
                break
        return EligibleRevisionsResponse(items=items)

    async def _authorize_template(self, template: EnvironmentTemplate, user: User) -> None:
        if not await EnvironmentService(self.db).can_user_use_env(str(template.id), user.role):
            raise RevisionUnavailable("The approved environment is unavailable")

    def _revision_service(self, user: User) -> EnvironmentRevisionService:
        async def authorize_template(template: EnvironmentTemplate) -> None:
            await self._authorize_template(template, user)

        return EnvironmentRevisionService(self.db, authorize_template)

    # ── Submission ──────────────────────────────────────────────────────────

    def _require_submission_gates(self, user: User) -> None:
        if not settings.batch_jobs_submission_enabled:
            raise JobError("feature_disabled", 403)
        if not has_permission(user, Permission.JOBS_WRITE_OWN):
            raise JobError("permission_denied", 403)
        if not self._cohort_allows(user):
            raise JobError("cohort_not_allowed", 403)

    def _normalize_policy(self, raw) -> dict[str, int]:
        try:
            return normalize_retry_policy(raw)
        except ValueError as exc:
            raise JobError("invalid_retry_policy", 422, field="retry_policy") from exc

    async def submit(
        self,
        user: User,
        idempotency_key: str | None,
        request: BatchJobSubmitRequest,
        *,
        lineage: SubmitLineage | None = None,
    ) -> BatchJobDetail:
        job, replayed = await self._create_job(
            user, idempotency_key, request, lineage=lineage, commit=True
        )
        return await self.detail(job, replayed=replayed)

    async def _create_job(
        self,
        user: User,
        idempotency_key: str | None,
        request: BatchJobSubmitRequest,
        *,
        lineage: SubmitLineage | None = None,
        commit: bool = True,
    ) -> tuple[BatchJob, bool]:
        """Create one queued job; with ``commit=False`` the caller owns the txn.

        Returns ``(job, replayed)``. The transactional sweep path uses
        ``commit=False`` so a group and all of its children commit atomically;
        a hold failure rolls the whole caller transaction back.
        """
        self._require_submission_gates(user)
        key = self._validate_idempotency_key(idempotency_key)
        name = self._validate_name(request.name)
        argv = self._validate_argv(request.argv)
        outputs = self._validate_outputs(getattr(request, "outputs", None))
        parsed_inputs = self._parse_input_volumes(
            getattr(request, "input_volumes", None), request.volume_id
        )
        max_runtime_seconds = self._validate_runtime(request.max_runtime_seconds)
        scheduled_for = _normalize_scheduled_for(request.scheduled_for)
        effective_policy = self._normalize_policy(
            lineage.retry_policy if lineage is not None else request.retry_policy
        )
        if lineage is not None and lineage.fingerprint:
            fingerprint = lineage.fingerprint
        else:
            fingerprint = _request_fingerprint(
                _canonical_request_payload(
                    name=name,
                    revision_id=request.revision_id,
                    plan_id=request.plan_id,
                    volume_id=request.volume_id,
                    argv=argv,
                    max_runtime_seconds=max_runtime_seconds,
                    scheduled_for=scheduled_for,
                    outputs=outputs,
                    secret_id=request.secret_id,
                    retry_policy=effective_policy,
                    input_volumes=parsed_inputs,
                )
            )
        key_hash = _idempotency_key_hash(key)

        existing = await self._find_by_idempotency(user.id, key_hash)
        if existing is not None:
            # A replay of an already-accepted scheduled submission stays a
            # replay even if its activation instant has since passed.
            if existing.request_fingerprint != fingerprint:
                raise JobError("idempotency_conflict", 409)
            return existing, True

        now = utc_now()
        self._validate_scheduled_for(scheduled_for, now)
        dormant = scheduled_for is not None

        if settings.batch_jobs_require_storage_enforcement:
            storage = StorageCapabilityService.probe()
            if not storage.enforced:
                raise JobError("storage_limits_unenforced", 503)

        revision = await self._require_revision(user, request.revision_id)
        plan = await self._require_plan(user, request.plan_id)
        volume = await self._require_volume(user, request.volume_id)
        input_snapshot = await self._require_input_volumes(user, parsed_inputs)

        template = await self.db.get(EnvironmentTemplate, revision.template_id)
        if template is None or not template.is_active:
            raise JobError("revision_unavailable", 422, field="revision_id")

        # Secret pre-validation outside the lock; the pinned version is
        # re-resolved under the admission lock below before anything commits.
        # Missing, foreign, revoked and out-of-scope ids are one rejection.
        if request.secret_id is not None:
            if not secrets_enabled():
                raise JobError("secret_unavailable", 503, field="secret_id")
            try:
                await resolve_secret_for_submit(
                    self.db,
                    owner_id=user.id,
                    secret_id=request.secret_id,
                    template_id=revision.template_id,
                )
            except SecretPinUnavailable:
                raise JobError("secret_unavailable", 422, field="secret_id") from None

        now = utc_now()
        rate_per_hour = int(plan.cost_per_hour or 0)
        billing_mode: BillingMode = "paid" if rate_per_hour > 0 else "zero_cost"
        authorized_credits = _authorized_credits(rate_per_hour, max_runtime_seconds)
        # Worst-case chain cost guard: every attempt may hold the full
        # per-attempt authorization, so attempts times the per-attempt hold
        # must fit the configured per-root cap before anything is queued.
        # The balance itself is still proven per attempt at hold creation.
        if billing_mode == "paid" and (
            authorized_credits * effective_policy["max_attempts"]
            > settings.batch_jobs_retry_max_total_credits_per_root
        ):
            raise JobError("retry_cost_cap_exceeded", 422, field="retry_policy")
        queue_expires_at = None
        if not dormant:
            queue_base = (
                lineage.next_attempt_at
                if lineage is not None and lineage.next_attempt_at is not None
                else now
            )
            queue_expires_at = queue_base + timedelta(seconds=settings.batch_jobs_queue_ttl_seconds)
        job = BatchJob(
            user_id=user.id,
            name=name,
            idempotency_key_hash=key_hash,
            request_fingerprint=fingerprint,
            revision_id=revision.id,
            plan_id=plan.id,
            volume_id=volume.id,
            argv=argv,
            declared_outputs=outputs,
            input_volumes=input_snapshot,
            output_evidence=None,
            max_runtime_seconds=max_runtime_seconds,
            state="queued",
            # Dormant scheduled jobs carry no queue deadline and no credit
            # hold until admission activates them at scheduled_for. Admission
            # revalidates every frozen choice (and creates the paid hold)
            # then, so a stale plan/revision or an empty balance fails the
            # job truthfully at activation instead of at submission.
            reason_code="scheduled" if dormant else "waiting_capacity",
            state_changed_at=now,
            scheduled_for=scheduled_for,
            activated_at=None,
            queue_expires_at=queue_expires_at,
            parent_id=lineage.parent_id if lineage is not None else None,
            root_id=lineage.root_id if lineage is not None else None,
            attempt_number=lineage.attempt_number if lineage is not None else 1,
            retry_policy=effective_policy,
            next_attempt_at=lineage.next_attempt_at if lineage is not None else None,
            group_id=lineage.group_id if lineage is not None else None,
            revision_snapshot=_revision_snapshot(revision, template),
            plan_snapshot=_plan_snapshot(plan),
            volume_snapshot=_volume_snapshot(volume),
            reservation_active=False,
            fencing_token=uuid.uuid4(),
            billing_mode=billing_mode,
            charged_credits=0,
            authorized_credits=authorized_credits,
            billing_rate_per_hour=rate_per_hour,
            billing_state=HELD if billing_mode == "paid" and not dormant else "none",
            log_state="pending",
            log_truncated=False,
            log_size_bytes=0,
            created_at=now,
            updated_at=now,
        )
        # The owner queue limits and the same-key replay are authoritative only
        # after the shared admission lock. Keep the storage probe and immutable
        # validation outside the lock, then re-read mutable state here so two
        # submissions cannot both claim the last queue slot. Both paid and
        # zero-cost paths take the same lock.
        if not self.db.in_transaction():
            await self.db.begin()
        await acquire_admission_lock(self.db)
        existing = await self._find_by_idempotency(user.id, key_hash)
        if existing is not None:
            # A replay may arrive while its original submission still holds the
            # lock. Return the accepted job instead of rejecting a full queue.
            if existing.request_fingerprint != fingerprint:
                raise JobError("idempotency_conflict", 409)
            return existing, True
        await self._enforce_owner_limits(user.id)
        self.db.add(job)
        try:
            await self.db.flush()
            if job.root_id is None:
                # Chain root: the root of a first attempt is itself.
                job.root_id = job.id
            if request.secret_id is not None:
                # Re-resolve under the admission lock and pin the exact
                # version in this transaction; a revocation/rotation landing
                # after the pre-check refuses the whole submission.
                try:
                    secret = await resolve_secret_for_submit(
                        self.db,
                        owner_id=user.id,
                        secret_id=request.secret_id,
                        template_id=revision.template_id,
                        lock=True,
                    )
                except SecretPinUnavailable:
                    await self.db.rollback()
                    raise JobError("secret_unavailable", 422, field="secret_id") from None
                pinned_version = int(secret.current_version)
                self.db.add(
                    BatchJobSecretUse(
                        id=uuid.uuid4(),
                        job_id=job.id,
                        secret_id=secret.id,
                        secret_version=pinned_version,
                        state=USE_AUTHORIZED,
                        created_at=now,
                        updated_at=now,
                    )
                )
                try:
                    ActivityService(self.db).record(
                        action="workload_secret.use_authorized",
                        target_type="workload_secret",
                        target_id=str(secret.id),
                        actor_id=str(user.id),
                        details={"job_id": str(job.id), "version": pinned_version},
                    )
                    await self.db.flush()
                except Exception:
                    await self.db.rollback()
                    raise JobError("audit_unavailable", 500) from None
            if billing_mode == "paid" and not dormant:
                try:
                    # Lock order stays admission -> user -> hold; the hold and
                    # job commit together, so a refused submission leaves neither.
                    await CreditHoldService.create_hold(
                        self.db,
                        user_id=user.id,
                        job_id=job.id,
                        amount=authorized_credits,
                    )
                except CreditHoldError as exc:
                    await self.db.rollback()
                    if exc.code == "insufficient_credits":
                        raise JobError("insufficient_credits", 402) from None
                    raise JobError("billing_unavailable", 409) from None
            if commit:
                await self.db.commit()
        except IntegrityError as exc:
            await self.db.rollback()
            if not commit:
                raise JobError("idempotency_conflict", 409) from exc
            existing = await self._find_by_idempotency(user.id, key_hash)
            if existing is None:
                raise JobError("idempotency_conflict", 409) from exc
            if existing.request_fingerprint != fingerprint:
                raise JobError("idempotency_conflict", 409) from exc
            return existing, True
        return job, False

    async def _replay(self, job: BatchJob, fingerprint: str) -> BatchJobDetail:
        if job.request_fingerprint != fingerprint:
            raise JobError("idempotency_conflict", 409)
        return await self.detail(job, replayed=True)

    def _validate_idempotency_key(self, value: str | None) -> str:
        if not isinstance(value, str) or not _IDEMPOTENCY_KEY_RE.fullmatch(value):
            raise JobError("invalid_request", 422, field="Idempotency-Key")
        return value

    def _validate_name(self, value: str) -> str:
        if not isinstance(value, str):
            raise JobError("invalid_request", 422, field="name")
        name = value.strip()
        if not name or len(name) > _MAX_NAME_LENGTH or _CONTROL_CHAR_RE.search(name):
            raise JobError("invalid_request", 422, field="name")
        return name

    def _validate_argv(self, value: list[str]) -> list[str]:
        if not isinstance(value, list) or not value:
            raise JobError("invalid_request", 422, field="argv")
        if len(value) > settings.batch_jobs_max_argv_items:
            raise JobError("argv_too_large", 422, field="argv")
        total_bytes = 0
        for item in value:
            if not isinstance(item, str) or "\x00" in item:
                raise JobError("invalid_request", 422, field="argv")
            try:
                total_bytes += len(item.encode("utf-8"))
            except UnicodeEncodeError as exc:
                raise JobError("invalid_request", 422, field="argv") from exc
        if total_bytes > settings.batch_jobs_max_input_bytes:
            raise JobError("argv_too_large", 422, field="argv")
        return list(value)

    def _validate_scheduled_for(self, value: datetime | None, now: datetime) -> datetime | None:
        if value is None:
            return None
        if value <= now:
            raise JobError("scheduled_for_in_past", 422, field="scheduled_for")
        return value

    def _validate_outputs(self, value) -> list[str]:
        try:
            return validate_declared_outputs(value)
        except ValueError as exc:
            raise JobError("invalid_request", 422, field="outputs") from exc

    def _validate_runtime(self, value: int | None) -> int:
        if value is None:
            return settings.batch_jobs_default_runtime_seconds
        if isinstance(value, bool) or not isinstance(value, int):
            raise JobError("invalid_request", 422, field="max_runtime_seconds")
        if value < _MIN_RUNTIME_SECONDS or value > settings.batch_jobs_max_runtime_seconds:
            raise JobError("runtime_too_long", 422, field="max_runtime_seconds")
        return value

    async def _require_revision(self, user: User, revision_id: uuid.UUID) -> EnvironmentRevision:
        try:
            revision = await self._revision_service(user).require_available(revision_id)
        except RevisionUnavailable as exc:
            raise JobError("revision_unavailable", 422, field="revision_id") from exc
        template = await self.db.get(EnvironmentTemplate, revision.template_id)
        if template is None or not template.is_active:
            raise JobError("revision_unavailable", 422, field="revision_id")
        return revision

    async def _require_plan(self, user: User, plan_id: uuid.UUID) -> ServerPlan:
        plan_service = PlanService(self.db)
        plan = await plan_service.get_by_id(str(plan_id))
        if plan is None or not plan.is_active:
            raise JobError("plan_unavailable", 422, field="plan_id")
        if not await plan_service.can_user_use_plan(str(plan.id), user.role, str(user.id)):
            raise JobError("plan_unavailable", 422, field="plan_id")
        if not plan.allow_batch_jobs:
            raise JobError("plan_unavailable", 422, field="plan_id")
        # GPU plans are eligible: allow_batch_jobs is the sole opt-in. The
        # exclusive devices are reserved at admission under the shared lock.
        if (plan.cost_per_hour or 0) > 0 and not (
            settings.batch_jobs_allow_paid_plans and settings.credits_enabled
        ):
            raise JobError("paid_plan_unsupported", 422, field="plan_id")
        return plan

    async def _require_volume(self, user: User, volume_id: uuid.UUID) -> Volume:
        volume = await self.db.get(Volume, volume_id)
        if volume is None or volume.owner_id != user.id:
            raise JobError("volume_unavailable", 422, field="volume_id")
        if volume.visibility != "private":
            raise JobError("volume_unavailable", 422, field="volume_id")
        if volume.status in _BUSY_VOLUME_STATUSES:
            raise JobError("volume_busy", 409, field="volume_id")
        if volume.status != "active":
            raise JobError("volume_unavailable", 422, field="volume_id")
        return volume

    def _parse_input_volumes(self, raw, output_volume_id: uuid.UUID) -> list[dict[str, Any]]:
        try:
            return parse_input_volumes(raw, output_volume_id=output_volume_id)
        except ValueError as exc:
            raise JobError("invalid_request", 422, field="input_volumes") from exc

    async def _require_input_volumes(
        self, user: User, parsed: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Authorize and freeze every read-only input mount at submission.

        An input is either the user's own active private volume or a volume
        the Model-A workspace ceiling leaves readable by this user; write
        access is never required and public visibility alone never qualifies.
        Missing, foreign and revoked volumes share one rejection, mirroring
        the output-volume contract. Admission revalidates the frozen ids.
        """
        snapshot: list[dict[str, Any]] = []
        access_service = VolumeAccessService(self.db)
        for entry in parsed:
            volume = await self.db.get(Volume, entry["volume_id"])
            if volume is None:
                raise JobError("volume_unavailable", 422, field="input_volumes")
            if volume.status in _BUSY_VOLUME_STATUSES:
                raise JobError("volume_busy", 409, field="input_volumes")
            if volume.status != "active":
                raise JobError("volume_unavailable", 422, field="input_volumes")
            access = await access_service.job_input_access(volume, str(user.id))
            if access is None:
                raise JobError("volume_unavailable", 422, field="input_volumes")
            snapshot.append(
                {
                    "volume_id": str(volume.id),
                    "mount_path": entry["mount_path"],
                    "display_name": volume.display_name or volume.name,
                    "visibility": volume.visibility,
                    "name": volume.name,
                    "access": access,
                }
            )
        return snapshot

    async def _enforce_owner_limits(self, user_id: uuid.UUID) -> None:
        now = utc_now()
        active_count = int(
            await self.db.scalar(
                select(func.count())
                .select_from(BatchJob)
                .where(
                    BatchJob.user_id == user_id,
                    BatchJob.state.in_(_ACTIVE_RESOURCE_STATES),
                )
            )
            or 0
        )
        if active_count >= settings.batch_jobs_max_active_per_owner:
            raise JobError("job_limit_reached", 429)
        queued_count = int(
            await self.db.scalar(
                select(func.count())
                .select_from(BatchJob)
                .where(
                    BatchJob.user_id == user_id,
                    BatchJob.state == "queued",
                    or_(
                        BatchJob.queue_expires_at.is_(None),
                        BatchJob.queue_expires_at > now,
                    ),
                )
            )
            or 0
        )
        if queued_count >= settings.batch_jobs_max_queued_per_owner:
            raise JobError("job_limit_reached", 429)

    async def _find_by_idempotency(self, user_id: uuid.UUID, key_hash: str) -> BatchJob | None:
        return await self.db.scalar(
            select(BatchJob)
            .where(
                BatchJob.user_id == user_id,
                BatchJob.idempotency_key_hash == key_hash,
            )
            .execution_options(populate_existing=True)
        )

    # ── Reads and cancellation ──────────────────────────────────────────────

    async def list(
        self,
        user: User,
        *,
        state_filter: str = "all",
        limit: int = 25,
        cursor: str | None = None,
    ) -> BatchJobListResponse:
        if state_filter not in ("active", "history", "all"):
            raise JobError("invalid_request", 422, field="state")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise JobError("invalid_request", 422, field="limit")
        conditions = [BatchJob.user_id == user.id]
        if state_filter == "active":
            conditions.append(BatchJob.state.in_(ACTIVE_JOB_STATES))
        elif state_filter == "history":
            conditions.append(BatchJob.state.in_(TERMINAL_JOB_STATES))
        if cursor is not None:
            created_at, job_id = _decode_cursor(cursor)
            conditions.append(
                or_(
                    BatchJob.created_at < created_at,
                    and_(
                        BatchJob.created_at == created_at,
                        BatchJob.id < job_id,
                    ),
                )
            )
        rows = (
            await self.db.scalars(
                select(BatchJob)
                .where(*conditions)
                .order_by(BatchJob.created_at.desc(), BatchJob.id.desc())
                .limit(limit + 1)
            )
        ).all()
        has_more = len(rows) > limit
        visible = rows[:limit]
        next_cursor = (
            _encode_cursor(visible[-1].created_at, visible[-1].id) if has_more and visible else None
        )
        return BatchJobListResponse(
            items=[_summary(job) for job in visible],
            next_cursor=next_cursor,
        )

    async def get(self, user: User, job_id: uuid.UUID) -> BatchJobDetail:
        job = await self._get_owned(job_id, user.id)
        return await self.detail(job, replayed=False)

    async def cancel_transition(
        self, job_id: uuid.UUID, *, owner_id: uuid.UUID | None
    ) -> CancelTransition:
        """Lock a job and apply cancellation without committing.

        The caller must own an open transaction. Lock order matches submission
        and admission: shared admission lock, then the job row. A queued job
        releases its full credit hold here; starting/running jobs only record a
        stop request, and every other active state is refused without releasing
        protection.
        """
        if not self.db.in_transaction():
            raise RuntimeError("Cancellation requires a caller-owned transaction")
        await acquire_admission_lock(self.db)
        conditions = [BatchJob.id == job_id]
        if owner_id is not None:
            conditions.append(BatchJob.user_id == owner_id)
        job = await self.db.scalar(
            select(BatchJob)
            .where(*conditions)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if job is None:
            # Foreign and missing ids are deliberately indistinguishable.
            return CancelTransition(job=None, previous_state=None, outcome=CANCEL_NOT_FOUND)

        previous = job.state
        now = utc_now()
        if job.state == "queued":
            job.state = "cancelled"
            job.outcome_code = "cancelled"
            job.reason_code = "request_cancelled"
            job.state_changed_at = now
            job.finished_at = now
            job.result_recorded_at = now
            job.proof_class = "control_plane"
            job.reservation_active = False
            job.updated_at = now
            # A queued job never holds GPU devices (allocation happens in the
            # admission transaction that moves it to starting), but release
            # defensively so a terminal queued row can never strand a device.
            from app.services.gpu_allocator import GpuAllocatorService

            await GpuAllocatorService(self.db).release_for_job(str(job.id), commit=False)
            released = await CreditHoldService.release(self.db, job.id)
            # A dormant scheduled paid job never held credits, so cancelling
            # it keeps billing_state "none" instead of claiming a release.
            if released or job.billing_state == HELD:
                job.billing_state = RELEASED
                job.charged_credits = 0
            # A queued job never received its secret; nothing is staged.
            secret_use = await self.db.scalar(
                select(BatchJobSecretUse)
                .where(BatchJobSecretUse.job_id == job.id)
                .execution_options(populate_existing=True)
            )
            if secret_use is not None and secret_use.state == USE_AUTHORIZED:
                secret_use.state = USE_CLEANED
                secret_use.cleaned_at = now
                secret_use.updated_at = now
            outcome = CANCEL_CANCELLED
        elif job.state in ("starting", "running"):
            job.state = "cancelling"
            job.reason_code = "cancellation_requested"
            job.state_changed_at = now
            job.stop_requested_at = now
            job.updated_at = now
            outcome = CANCEL_REQUESTED
        elif job.state == "cancelling":
            outcome = CANCEL_ALREADY_CANCELLING
        elif job.state in _TERMINAL_STATES:
            outcome = CANCEL_ALREADY_TERMINAL
        else:
            outcome = CANCEL_NOT_CANCELLABLE
        return CancelTransition(job=job, previous_state=previous, outcome=outcome)

    async def cancel(self, user: User, job_id: uuid.UUID) -> BatchJobDetail:
        """Serialize cancellation with admission under the shared lock and row lock."""
        async with AsyncExitStack() as stack:
            if not self.db.in_transaction():
                await stack.enter_async_context(self.db.begin())
            transition = await self.cancel_transition(job_id, owner_id=user.id)
            if transition.outcome == CANCEL_NOT_FOUND:
                raise JobError("job_not_found", 404)
            if transition.outcome == CANCEL_NOT_CANCELLABLE:
                raise JobError("job_not_cancellable", 409)
            await self.db.commit()
        job = transition.job
        if job is None:  # Defensive: the two refusal outcomes above cover all None cases.
            raise JobError("job_not_found", 404)
        return await self.detail(job, replayed=False)

    async def bulk_cancel(
        self, user: User, job_ids: "list[uuid.UUID]"
    ) -> BatchJobBulkCancelResponse:
        """Cancel owned jobs one at a time, each in its own transaction.

        Ids are deduped preserving order. Foreign and missing ids are
        indistinguishable failures; one failure never rolls back siblings.
        """
        # Snapshot before any per-item commit/rollback expires the ORM user.
        owner_id = user.id
        seen: set[uuid.UUID] = set()
        unique_ids: list[uuid.UUID] = []
        for job_id in job_ids:
            if job_id not in seen:
                seen.add(job_id)
                unique_ids.append(job_id)
        results: list[BatchJobBulkCancelItem] = []
        succeeded: list[str] = []
        failed: list[dict[str, str]] = []
        for job_id in unique_ids:
            try:
                async with AsyncExitStack() as stack:
                    if not self.db.in_transaction():
                        await stack.enter_async_context(self.db.begin())
                    transition = await self.cancel_transition(job_id, owner_id=owner_id)
                    if transition.outcome == CANCEL_NOT_FOUND or transition.job is None:
                        raise JobError("job_not_found", 404)
                    if transition.outcome == CANCEL_NOT_CANCELLABLE:
                        raise JobError("job_not_cancellable", 409)
                    await self.db.commit()
            except JobError as exc:
                results.append(
                    BatchJobBulkCancelItem(
                        job_id=job_id,
                        status="failed",
                        error=exc.code,
                        outcome=exc.code if exc.code == "job_not_cancellable" else None,
                    )
                )
                failed.append({"job_id": str(job_id), "error": exc.code})
                continue
            except Exception as exc:
                logger.warning(
                    "Bulk job cancellation failed",
                    extra={"job_id": str(job_id), "error_class": type(exc).__name__},
                )
                try:
                    await self.db.rollback()
                except Exception:
                    pass
                results.append(
                    BatchJobBulkCancelItem(
                        job_id=job_id, status="failed", error="cancellation_failed"
                    )
                )
                failed.append({"job_id": str(job_id), "error": "cancellation_failed"})
                continue
            results.append(
                BatchJobBulkCancelItem(job_id=job_id, status="ok", outcome=transition.outcome)
            )
            succeeded.append(str(job_id))
        return BatchJobBulkCancelResponse(
            results=results,
            succeeded=succeeded,
            failed=failed,
            total=len(unique_ids),
            success_count=len(succeeded),
            failure_count=len(failed),
        )

    async def clone(
        self,
        user: User,
        source_job_id: uuid.UUID,
        request: BatchJobCloneRequest | None = None,
        idempotency_key: str | None = None,
    ) -> BatchJobDetail:
        """Resubmit an owned job, revalidating every choice as a fresh submit.

        Source snapshots supply revision/plan/volume identity, but the new job
        goes through :meth:`submit` so revoked revisions, stale plans, busy
        volumes, cohort/feature gates, owner limits and credit holds are all
        rechecked. ``recovery_required`` sources are refused: resubmitting
        could duplicate a run whose outcome is still unproven.
        """
        overrides = request or BatchJobCloneRequest()
        source = await self._get_owned(source_job_id, user.id)
        if source.state == "recovery_required":
            raise JobError("recovery_required", 409)
        revision_snapshot = (
            source.revision_snapshot if isinstance(source.revision_snapshot, dict) else {}
        )
        plan_snapshot = source.plan_snapshot if isinstance(source.plan_snapshot, dict) else {}
        volume_snapshot = source.volume_snapshot if isinstance(source.volume_snapshot, dict) else {}
        # A clone inherits the source pin's logical secret (re-resolved and
        # re-pinned by submit) unless the caller explicitly overrides it.
        source_secret_use = await load_secret_use(self.db, source.id)
        clone_secret_id = overrides.secret_id or (
            source_secret_use.secret_id if source_secret_use is not None else None
        )
        if overrides.input_volumes is not None:
            inherited_inputs = list(overrides.input_volumes)
        else:
            try:
                inherited_inputs = [
                    JobInputVolume(**entry)
                    for entry in parse_input_volumes(
                        getattr(source, "input_volumes", None),
                        output_volume_id=source.volume_id,
                    )
                ]
            except ValueError as exc:
                raise JobError("invalid_request", 422, field="input_volumes") from exc
        submit_request = BatchJobSubmitRequest(
            name=overrides.name if overrides.name is not None else source.name,
            revision_id=_snapshot_uuid(revision_snapshot, "revision_id", source.revision_id),
            plan_id=_snapshot_uuid(plan_snapshot, "id", source.plan_id),
            volume_id=_snapshot_uuid(volume_snapshot, "id", source.volume_id),
            argv=list(overrides.argv) if overrides.argv is not None else list(source.argv or []),
            max_runtime_seconds=(
                overrides.max_runtime_seconds
                if overrides.max_runtime_seconds is not None
                else source.max_runtime_seconds
            ),
            scheduled_for=overrides.scheduled_for,
            outputs=(
                list(overrides.outputs)
                if overrides.outputs is not None
                else list(getattr(source, "declared_outputs", None) or [])
            ),
            retry_policy=(
                overrides.retry_policy
                if overrides.retry_policy is not None
                else (
                    RetryPolicy(**self._normalize_policy(source.retry_policy))
                    if getattr(source, "retry_policy", None)
                    else None
                )
            ),
            secret_id=clone_secret_id,
            input_volumes=inherited_inputs,
        )
        key = idempotency_key or f"clone-{uuid.uuid4()}"
        return await self.submit(user, key, submit_request)

    # ── Parameter sweeps ────────────────────────────────────────────────────

    async def _find_group_by_idempotency(
        self, user_id: uuid.UUID, key_hash: str
    ) -> BatchJobGroup | None:
        return await self.db.scalar(
            select(BatchJobGroup)
            .where(
                BatchJobGroup.user_id == user_id,
                BatchJobGroup.idempotency_key_hash == key_hash,
            )
            .execution_options(populate_existing=True)
        )

    async def _group_children(self, group_id: uuid.UUID) -> "list[BatchJob]":
        return list(
            (
                await self.db.scalars(
                    select(BatchJob)
                    .where(BatchJob.group_id == group_id)
                    .order_by(BatchJob.created_at.asc(), BatchJob.id.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )

    @staticmethod
    def _group_status(children: "list[BatchJob]") -> str:
        states = [child.state for child in children]
        if not states:
            return "queued"
        if any(state == "recovery_required" for state in states):
            return "recovery_required"
        if any(state in ACTIVE_JOB_STATES for state in states):
            return "active"
        if all(state == "succeeded" for state in states):
            return "succeeded"
        if len(set(states)) == 1:
            return states[0]
        return "mixed"

    def _group_detail(
        self, group: BatchJobGroup, children: "list[BatchJob]", *, replayed: bool
    ) -> BatchJobGroupDetail:
        try:
            policy = RetryPolicy(**normalize_retry_policy(group.retry_policy))
        except ValueError:
            policy = RetryPolicy()
        counts = dict.fromkeys((*ACTIVE_JOB_STATES, *TERMINAL_JOB_STATES), 0)
        for child in children:
            counts[child.state] = counts.get(child.state, 0) + 1
        return BatchJobGroupDetail(
            id=group.id,
            name=group.name,
            status=self._group_status(children),
            total=len(children),
            active=sum(counts.get(state, 0) for state in ACTIVE_JOB_STATES),
            succeeded=counts.get("succeeded", 0),
            failed=counts.get("failed", 0),
            cancelled=counts.get("cancelled", 0),
            timed_out=counts.get("timed_out", 0),
            expired=counts.get("expired", 0),
            recovery_required=counts.get("recovery_required", 0),
            retry_policy=policy,
            created_at=group.created_at,
            replayed=replayed,
            children=[_summary(child) for child in children],
        )

    async def _group_replay(self, group: BatchJobGroup, fingerprint: str) -> BatchJobGroupDetail:
        if group.request_fingerprint != fingerprint:
            raise JobError("idempotency_conflict", 409)
        children = await self._group_children(group.id)
        return self._group_detail(group, children, replayed=True)

    async def submit_sweep(
        self,
        user: User,
        idempotency_key: str | None,
        request: BatchJobSweepRequest,
    ) -> BatchJobGroupDetail:
        """Create a sweep group and all member jobs in one transaction.

        Any invalid member, cap breach, or refused credit hold rolls back
        the whole group: no partial sweeps are ever visible.
        """
        self._require_submission_gates(user)
        key = self._validate_idempotency_key(idempotency_key)
        name = "Parameter sweep" if request.name is None else self._validate_name(request.name)
        parameters = request.parameters
        if not isinstance(parameters, list) or not parameters:
            raise JobError("invalid_request", 422, field="parameters")
        if len(parameters) > settings.batch_jobs_sweep_max_children:
            raise JobError("invalid_request", 422, field="parameters")
        validated_parameters = [self._validate_argv(argv) for argv in parameters]
        outputs = self._validate_outputs(getattr(request, "outputs", None))
        parsed_inputs = self._parse_input_volumes(
            getattr(request, "input_volumes", None), request.volume_id
        )
        max_runtime_seconds = self._validate_runtime(request.max_runtime_seconds)
        policy = self._normalize_policy(request.retry_policy)
        fingerprint_payload: dict[str, Any] = {
            "name": name,
            "revision_id": str(request.revision_id),
            "plan_id": str(request.plan_id),
            "volume_id": str(request.volume_id),
            # Member order is presentation only; identity sorts the vectors.
            "parameters": sorted(list(argv) for argv in validated_parameters),
            "max_runtime_seconds": max_runtime_seconds,
            "outputs": outputs,
        }
        if policy["max_attempts"] > 1:
            fingerprint_payload["retry_policy"] = dict(policy)
        if parsed_inputs:
            fingerprint_payload["input_volumes"] = [
                {"volume_id": str(entry["volume_id"]), "mount_path": entry["mount_path"]}
                for entry in parsed_inputs
            ]
        fingerprint = _request_fingerprint(fingerprint_payload)
        key_hash = _idempotency_key_hash(key)

        existing_group = await self._find_group_by_idempotency(user.id, key_hash)
        if existing_group is not None:
            return await self._group_replay(existing_group, fingerprint)

        if settings.batch_jobs_require_storage_enforcement:
            storage = StorageCapabilityService.probe()
            if not storage.enforced:
                raise JobError("storage_limits_unenforced", 503)

        revision = await self._require_revision(user, request.revision_id)
        plan = await self._require_plan(user, request.plan_id)
        volume = await self._require_volume(user, request.volume_id)
        input_snapshot = await self._require_input_volumes(user, parsed_inputs)
        template = await self.db.get(EnvironmentTemplate, revision.template_id)
        if template is None or not template.is_active:
            raise JobError("revision_unavailable", 422, field="revision_id")

        rate_per_hour = int(plan.cost_per_hour or 0)
        if rate_per_hour > 0:
            per_attempt = _authorized_credits(rate_per_hour, max_runtime_seconds)
            if per_attempt * policy["max_attempts"] > (
                settings.batch_jobs_retry_max_total_credits_per_root
            ):
                raise JobError("retry_cost_cap_exceeded", 422, field="retry_policy")

        began_here = not self.db.in_transaction()
        if began_here:
            await self.db.begin()
        try:
            await acquire_admission_lock(self.db)
            existing_group = await self._find_group_by_idempotency(user.id, key_hash)
            if existing_group is not None:
                return await self._group_replay(existing_group, fingerprint)
            # Conservative cap accounting: every member is queued up front,
            # so the whole sweep must fit the queued cap before any member
            # is created; overflow refuses the entire group.
            now = utc_now()
            active_count = int(
                await self.db.scalar(
                    select(func.count())
                    .select_from(BatchJob)
                    .where(
                        BatchJob.user_id == user.id,
                        BatchJob.state.in_(_ACTIVE_RESOURCE_STATES),
                    )
                )
                or 0
            )
            queued_count = int(
                await self.db.scalar(
                    select(func.count())
                    .select_from(BatchJob)
                    .where(
                        BatchJob.user_id == user.id,
                        BatchJob.state == "queued",
                        or_(
                            BatchJob.queue_expires_at.is_(None),
                            BatchJob.queue_expires_at > now,
                        ),
                    )
                )
                or 0
            )
            if active_count >= settings.batch_jobs_max_active_per_owner or (
                queued_count + len(validated_parameters) > settings.batch_jobs_max_queued_per_owner
            ):
                raise JobError("queue_full", 409)

            group = BatchJobGroup(
                user_id=user.id,
                name=name,
                idempotency_key_hash=key_hash,
                request_fingerprint=fingerprint,
                revision_id=revision.id,
                plan_id=plan.id,
                volume_id=volume.id,
                parameters=[list(argv) for argv in validated_parameters],
                declared_outputs=outputs,
                input_volumes=input_snapshot,
                retry_policy=policy,
                max_runtime_seconds=max_runtime_seconds,
                created_at=now,
                updated_at=now,
            )
            self.db.add(group)
            await self.db.flush()
            total = len(validated_parameters)
            for index, argv in enumerate(validated_parameters):
                child_name = f"{name} ({index + 1}/{total})"[:_MAX_NAME_LENGTH]
                child_request = BatchJobSubmitRequest(
                    name=child_name,
                    revision_id=revision.id,
                    plan_id=plan.id,
                    volume_id=volume.id,
                    argv=argv,
                    max_runtime_seconds=max_runtime_seconds,
                    outputs=list(outputs),
                    input_volumes=[
                        JobInputVolume(volume_id=entry["volume_id"], mount_path=entry["mount_path"])
                        for entry in parsed_inputs
                    ],
                )
                _child, child_replayed = await self._create_job(
                    user,
                    f"sweep-{key_hash[:48]}-{index}",
                    child_request,
                    lineage=SubmitLineage(
                        group_id=group.id,
                        retry_policy=policy,
                    ),
                    commit=False,
                )
                if child_replayed:
                    raise JobError("idempotency_conflict", 409)
            await self.db.commit()
        except JobError:
            await self.db.rollback()
            raise
        except IntegrityError as exc:
            await self.db.rollback()
            raced = await self._find_group_by_idempotency(user.id, key_hash)
            if raced is None:
                raise JobError("idempotency_conflict", 409) from exc
            return await self._group_replay(raced, fingerprint)
        children = await self._group_children(group.id)
        return self._group_detail(group, children, replayed=False)

    async def _get_owned_group(self, group_id: uuid.UUID, owner_id: uuid.UUID) -> BatchJobGroup:
        group = await self.db.scalar(
            select(BatchJobGroup)
            .where(BatchJobGroup.id == group_id, BatchJobGroup.user_id == owner_id)
            .execution_options(populate_existing=True)
        )
        if group is None:
            raise JobError("job_group_not_found", 404)
        return group

    async def list_groups(self, user: User) -> BatchJobGroupListResponse:
        groups = list(
            (
                await self.db.scalars(
                    select(BatchJobGroup)
                    .where(BatchJobGroup.user_id == user.id)
                    .order_by(BatchJobGroup.created_at.desc(), BatchJobGroup.id.desc())
                    .limit(50)
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        if not groups:
            return BatchJobGroupListResponse(items=[])
        children = list(
            (
                await self.db.scalars(
                    select(BatchJob)
                    .where(BatchJob.group_id.in_([group.id for group in groups]))
                    .order_by(BatchJob.created_at.asc(), BatchJob.id.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        by_group: dict[uuid.UUID, list[BatchJob]] = {}
        for child in children:
            by_group.setdefault(child.group_id, []).append(child)
        return BatchJobGroupListResponse(
            items=[
                self._group_detail(group, by_group.get(group.id, []), replayed=False)
                for group in groups
            ]
        )

    async def get_group(self, user: User, group_id: uuid.UUID) -> BatchJobGroupDetail:
        group = await self._get_owned_group(group_id, user.id)
        children = await self._group_children(group.id)
        return self._group_detail(group, children, replayed=False)

    async def cancel_group(self, user: User, group_id: uuid.UUID) -> BatchJobGroupCancelResponse:
        """Cancel every member with per-item results, like bulk-cancel."""
        group = await self._get_owned_group(group_id, user.id)
        children = await self._group_children(group.id)
        bulk = await self.bulk_cancel(user, [child.id for child in children])
        refreshed = await self.get_group(user, group.id)
        return BatchJobGroupCancelResponse(
            group=refreshed,
            results=bulk.results,
            succeeded=bulk.succeeded,
            failed=bulk.failed,
            total=bulk.total,
            success_count=bulk.success_count,
            failure_count=bulk.failure_count,
        )

    async def logs(self, user: User, job_id: uuid.UUID) -> JobLogsResponse:
        job = await self._get_owned(job_id, user.id)
        payload = await self.db.get(BatchJobLog, job.id, populate_existing=True)
        return self._logs_response(job, payload)

    async def _get_owned(self, job_id: uuid.UUID, owner_id: uuid.UUID) -> BatchJob:
        job = await self.db.scalar(
            select(BatchJob)
            .where(BatchJob.id == job_id, BatchJob.user_id == owner_id)
            .execution_options(populate_existing=True)
        )
        if job is None:
            # Foreign and missing ids are deliberately indistinguishable.
            raise JobError("job_not_found", 404)
        return job

    # ── Serialization ───────────────────────────────────────────────────────

    async def detail(self, job: BatchJob, *, replayed: bool) -> BatchJobDetail:
        payload = await self.db.get(BatchJobLog, job.id, populate_existing=True)
        volume = await self.db.get(Volume, job.volume_id) if job.volume_id else None
        hold = await self.db.scalar(select(CreditHold).where(CreditHold.job_id == job.id))
        secret_summary = await job_secret_summary(self.db, job.id)
        available = bool(
            volume is not None
            and volume.owner_id == job.user_id
            and volume.status == "active"
            and volume.visibility == "private"
        )
        input_summaries = await self._input_summaries(job)
        detail = _detail(
            job,
            payload,
            volume=volume,
            available=available,
            replayed=replayed,
            unpaid=int(hold.unpaid_credits or 0) if hold is not None else 0,
            secret=secret_summary,
            input_volumes=input_summaries,
        )
        root_id = detail.root_id or detail.id
        chain = list(
            (
                await self.db.scalars(
                    select(BatchJob)
                    .where(
                        BatchJob.user_id == job.user_id,
                        or_(BatchJob.root_id == root_id, BatchJob.id == root_id),
                    )
                    .order_by(BatchJob.attempt_number.asc(), BatchJob.created_at.asc())
                    .execution_options(populate_existing=True)
                )
            ).all()
        )
        if len(chain) > 1:
            detail.attempts = [
                JobAttemptSummary(
                    id=attempt.id,
                    attempt_number=int(attempt.attempt_number or 1),
                    parent_id=getattr(attempt, "parent_id", None),
                    state=attempt.state,
                    reason_code=attempt.reason_code,
                    exit_code=attempt.exit_code,
                    outcome_code=attempt.outcome_code,
                    created_at=attempt.created_at,
                    finished_at=attempt.finished_at,
                    can_cancel=attempt.state in _CANCELLABLE_STATES,
                )
                for attempt in chain
            ]
        return detail

    async def _input_summaries(self, job: BatchJob) -> "list[JobInputVolumeSummary]":
        """Frozen input mounts with current availability (revocation-aware)."""
        raw = getattr(job, "input_volumes", None)
        if not isinstance(raw, list) or not raw:
            return []
        frozen_by_id: dict[uuid.UUID, dict[str, Any]] = {}
        for entry in raw:
            if isinstance(entry, dict) and isinstance(entry.get("volume_id"), str):
                try:
                    frozen_by_id[uuid.UUID(entry["volume_id"])] = entry
                except ValueError:
                    continue
        summaries: list[JobInputVolumeSummary] = []
        access_service = VolumeAccessService(self.db)
        for volume_id, entry in frozen_by_id.items():
            mount_path = entry.get("mount_path")
            if not isinstance(mount_path, str):
                continue
            volume = await self.db.get(Volume, volume_id)
            available = bool(
                volume is not None
                and volume.status == "active"
                and await access_service.job_input_access(volume, str(job.user_id)) is not None
            )
            summaries.append(
                JobInputVolumeSummary(
                    volume_id=volume_id,
                    mount_path=mount_path,
                    display_name=(
                        (volume.display_name or volume.name)
                        if volume is not None
                        else str(entry.get("display_name") or "")
                    ),
                    visibility=str(
                        volume.visibility if volume is not None else entry.get("visibility") or ""
                    ),
                    available=available,
                )
            )
        return summaries

    def _logs_response(self, job: BatchJob, payload: BatchJobLog | None) -> JobLogsResponse:
        state = _effective_log_state(job, payload)
        expires_at = (payload.expires_at if payload is not None else None) or job.log_expires_at
        if payload is None:
            return JobLogsResponse(
                state=state,
                text=None,
                truncated=bool(job.log_truncated),
                size_bytes=job.log_size_bytes or 0,
                expires_at=expires_at,
                encoding=None,
            )
        if state == "expired":
            return JobLogsResponse(
                state="expired",
                text=None,
                truncated=bool(payload.truncated or job.log_truncated),
                size_bytes=payload.size_bytes or 0,
                expires_at=expires_at,
                encoding=None,
            )
        text = payload.text or ""
        encoded = text.encode("utf-8")
        limit = settings.batch_jobs_log_tail_bytes
        truncated = bool(payload.truncated or job.log_truncated)
        if len(encoded) > limit:
            text = encoded[-limit:].decode("utf-8", errors="ignore")
            truncated = True
        return JobLogsResponse(
            state="truncated" if truncated else "available",
            text=text,
            truncated=truncated,
            size_bytes=payload.size_bytes or len(encoded),
            expires_at=expires_at,
            encoding=payload.encoding or "utf-8",
        )


def _summary(job: BatchJob) -> BatchJobSummary:
    snapshot = job.revision_snapshot if isinstance(job.revision_snapshot, dict) else {}
    environment_name = str(snapshot.get("environment_name") or "")
    return BatchJobSummary(
        id=job.id,
        name=job.name,
        state=job.state,
        reason_code=job.reason_code,
        environment_name=environment_name,
        created_at=job.created_at,
        scheduled_for=getattr(job, "scheduled_for", None),
        started_at=job.started_at,
        finished_at=job.finished_at,
        can_cancel=job.state in _CANCELLABLE_STATES,
        attempt_number=int(getattr(job, "attempt_number", 1) or 1),
        parent_id=getattr(job, "parent_id", None),
        root_id=getattr(job, "root_id", None),
        group_id=getattr(job, "group_id", None),
        next_attempt_at=getattr(job, "next_attempt_at", None),
    )


def _snapshot_uuid(snapshot: dict, key: str, fallback: uuid.UUID | None) -> uuid.UUID:
    value = snapshot.get(key)
    if isinstance(value, str):
        try:
            return uuid.UUID(value)
        except ValueError:
            pass
    return fallback or uuid.UUID(int=0)


def _effective_log_state(job: BatchJob, payload: BatchJobLog | None) -> str:
    now = utc_now()
    expires_at = (payload.expires_at if payload is not None else None) or job.log_expires_at
    if job.log_state == "expired" or (expires_at is not None and expires_at <= now):
        return "expired"
    if payload is not None:
        return "truncated" if (payload.truncated or job.log_truncated) else "available"
    if job.state in _TERMINAL_STATES or job.log_state in (
        "available",
        "truncated",
        "unavailable",
    ):
        return "unavailable"
    return "pending"


def _detail_retry_policy(job: BatchJob) -> RetryPolicy:
    try:
        return RetryPolicy(**normalize_retry_policy(getattr(job, "retry_policy", None)))
    except ValueError:
        return RetryPolicy()


def _declared_outputs(job: BatchJob) -> list[str]:
    raw = getattr(job, "declared_outputs", None)
    if not isinstance(raw, list):
        return []
    return [entry for entry in raw if isinstance(entry, str)][:50]


def _output_evidence(job: BatchJob) -> list[JobOutputEvidence]:
    raw = getattr(job, "output_evidence", None)
    if not isinstance(raw, list):
        return []
    evidence: list[JobOutputEvidence] = []
    for entry in raw[:50]:
        if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
            continue
        size = entry.get("size_bytes")
        evidence.append(
            JobOutputEvidence(
                path=entry["path"],
                exists=entry.get("exists") is True,
                size_bytes=int(size) if isinstance(size, int) and size >= 0 else None,
            )
        )
    return evidence


def _result(job: BatchJob) -> JobResult | None:
    if job.state not in _TERMINAL_STATES or not job.outcome_code:
        return None
    duration_seconds = None
    if job.started_at is not None and job.finished_at is not None:
        duration_seconds = max(0, int((job.finished_at - job.started_at).total_seconds()))
    return JobResult(
        exit_code=job.exit_code,
        outcome_code=job.outcome_code,
        started_at=job.started_at,
        finished_at=job.finished_at,
        duration_seconds=duration_seconds,
        proof=job.proof_class,
    )


def _detail(
    job: BatchJob,
    payload: BatchJobLog | None,
    *,
    volume: Volume | None,
    available: bool,
    replayed: bool,
    unpaid: int = 0,
    secret: JobSecretSummary | None = None,
    input_volumes: list[JobInputVolumeSummary] | None = None,
) -> BatchJobDetail:
    revision_snapshot = job.revision_snapshot if isinstance(job.revision_snapshot, dict) else {}
    plan_snapshot = job.plan_snapshot if isinstance(job.plan_snapshot, dict) else {}
    volume_snapshot = job.volume_snapshot if isinstance(job.volume_snapshot, dict) else {}
    environment = JobEnvironmentSummary(
        revision_id=_snapshot_uuid(revision_snapshot, "revision_id", job.revision_id),
        environment_id=_snapshot_uuid(revision_snapshot, "environment_id", None),
        name=str(revision_snapshot.get("environment_name") or ""),
        display_label=str(revision_snapshot.get("display_label") or ""),
        fingerprint=str(revision_snapshot.get("fingerprint") or ""),
        image_reference=revision_snapshot.get("image_reference"),
    )
    plan = JobPlanSummary(
        id=_snapshot_uuid(plan_snapshot, "id", job.plan_id),
        name=str(plan_snapshot.get("name") or ""),
        cpu=float(plan_snapshot.get("cpu") or 0),
        memory_mib=int(plan_snapshot.get("memory_mib") or 0),
        disk_mib=int(plan_snapshot.get("disk_mib") or 0),
        gpu_count=int(plan_snapshot.get("gpu_count") or 0),
        cost_per_hour=int(plan_snapshot.get("cost_per_hour") or 0),
    )
    volume_summary = JobVolumeSummary(
        id=_snapshot_uuid(volume_snapshot, "id", job.volume_id),
        display_name=(
            (volume.display_name or volume.name)
            if volume is not None
            else str(volume_snapshot.get("display_name") or "")
        ),
        available=available,
    )
    billing_mode: BillingMode = job.billing_mode or "zero_cost"
    return BatchJobDetail(
        id=job.id,
        name=job.name,
        state=job.state,
        reason_code=job.reason_code,
        reason_message=_REASON_MESSAGES.get(job.reason_code or ""),
        created_at=job.created_at,
        updated_at=job.updated_at,
        scheduled_for=getattr(job, "scheduled_for", None),
        activated_at=getattr(job, "activated_at", None),
        queue_expires_at=job.queue_expires_at,
        started_at=job.started_at,
        finished_at=job.finished_at,
        deadline_at=job.deadline_at,
        can_cancel=job.state in _CANCELLABLE_STATES,
        replayed=replayed,
        environment=environment,
        plan=plan,
        volume=volume_summary,
        input_volumes=list(input_volumes or []),
        argv=list(job.argv or []),
        limits=JobRuntimeLimits(max_runtime_seconds=job.max_runtime_seconds),
        result=_result(job),
        logs=JobLogSummary(
            state=_effective_log_state(job, payload),
            truncated=bool(payload.truncated if payload is not None else job.log_truncated),
            size_bytes=int(
                (payload.size_bytes if payload is not None else job.log_size_bytes) or 0
            ),
            expires_at=(
                (payload.expires_at if payload is not None else None) or job.log_expires_at
            ),
        ),
        billing=JobBilling(
            mode=billing_mode,
            charged=int(job.charged_credits or 0),
            authorized=int(job.authorized_credits or 0),
            rate_per_hour=int(job.billing_rate_per_hour or 0),
            state=job.billing_state or "none",
            unpaid=max(0, int(unpaid)),
        ),
        declared_outputs=_declared_outputs(job),
        output_evidence=_output_evidence(job),
        secret=secret,
        reserved_gpu=int(getattr(job, "reserved_gpu", None) or 0),
        reserved_gpu_devices=[
            entry
            for entry in (getattr(job, "reserved_gpu_devices", None) or [])
            if isinstance(entry, str)
        ]
        if isinstance(getattr(job, "reserved_gpu_devices", None), list)
        else [],
        parent_id=getattr(job, "parent_id", None),
        root_id=getattr(job, "root_id", None),
        attempt_number=int(getattr(job, "attempt_number", 1) or 1),
        retry_policy=_detail_retry_policy(job),
        next_attempt_at=getattr(job, "next_attempt_at", None),
        retry_spawned_child_id=getattr(job, "retry_spawned_child_id", None),
        retry_exhausted_reason=getattr(job, "retry_exhausted_reason", None),
        group_id=getattr(job, "group_id", None),
    )


__all__ = [
    "ACTIVE_JOB_STATES",
    "BatchJobService",
    "JobError",
    "SubmitLineage",
    "TERMINAL_JOB_STATES",
]
