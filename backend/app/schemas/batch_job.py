# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Public batch job DTOs. Snapshots never expose raw configuration or environment values."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.services.job_input_volumes import MAX_INPUT_VOLUMES
from app.services.job_output_evidence import MAX_DECLARED_OUTPUTS, validate_declared_outputs

JobState = Literal[
    "queued",
    "starting",
    "running",
    "cancelling",
    "recovery_required",
    "succeeded",
    "failed",
    "cancelled",
    "timed_out",
    "expired",
]
JobListState = Literal["active", "history", "all"]
JobOutcome = Literal[
    "succeeded", "failed", "cancelled", "timed_out", "expired", "runtime_unverifiable"
]
BillingMode = Literal["zero_cost", "paid"]
JobLogState = Literal["pending", "available", "truncated", "unavailable", "expired"]


class JobLimits(BaseModel):
    max_active_jobs: int
    max_queued_jobs: int
    default_runtime_seconds: int
    max_runtime_seconds: int
    queue_ttl_seconds: int
    max_argv_items: int
    max_input_bytes: int
    log_tail_bytes: int
    log_retention_seconds: int
    # Retry/sweep bounds are always reported so clients can explain the
    # server-side caps instead of guessing them.
    max_retry_attempts: int = 5
    retry_default_backoff_seconds: int = 60
    retry_max_backoff_seconds: int = 3600
    retry_max_total_credits_per_root: int = 100000
    sweep_max_children: int = 20
    max_input_volumes: int = MAX_INPUT_VOLUMES


class JobInputVolume(BaseModel):
    """One extra read-only volume mounted at ``/{mount_path}`` in the job."""

    volume_id: UUID
    mount_path: str = Field(pattern=r"^inputs/[a-z0-9][a-z0-9_-]*$")


class RetryPolicy(BaseModel):
    """Frozen retry snapshot: total attempts (first included) plus backoff.

    ``max_attempts=1`` (the default) means no retry. Backoff is the capped
    exponential ``min(cap, base * 2 ** (attempt - 1))``; omitted values fall
    back to the deployment defaults at submission normalization.
    """

    max_attempts: int = Field(default=1, ge=1, le=5)
    backoff_base_seconds: int | None = Field(default=None, ge=0, le=86400)
    backoff_cap_seconds: int | None = Field(default=None, ge=0, le=86400)


class JobCapabilitiesResponse(BaseModel):
    enabled: bool
    can_submit: bool
    billing_mode: BillingMode
    secrets_enabled: bool = False
    storage_limits_enforced: bool
    storage_enforcement_required: bool
    reason_code: str | None = None
    limits: JobLimits


class EligibleRevision(BaseModel):
    revision_id: UUID
    environment_id: UUID
    environment_name: str
    display_label: str
    fingerprint: str
    portable_fingerprint: str | None = None
    image_reference: str | None = None
    supports_jobs: bool = True
    reason_code: str | None = None


class EligibleRevisionsResponse(BaseModel):
    items: list[EligibleRevision]


MAX_BULK_CANCEL_IDS = 50


class BatchJobBulkCancelRequest(BaseModel):
    job_ids: list[UUID] = Field(min_length=1, max_length=MAX_BULK_CANCEL_IDS)


class BatchJobBulkCancelItem(BaseModel):
    job_id: UUID
    status: Literal["ok", "failed"]
    error: str | None = None
    outcome: str | None = None


class BatchJobBulkCancelResponse(BaseModel):
    results: list[BatchJobBulkCancelItem]
    succeeded: list[str] = Field(default_factory=list)
    failed: list[dict[str, str]] = Field(default_factory=list)
    total: int
    success_count: int
    failure_count: int


class BatchJobCloneRequest(BaseModel):
    name: str | None = None
    argv: list[str] | None = None
    max_runtime_seconds: int | None = None
    scheduled_for: datetime | None = None
    outputs: list[str] | None = None
    # Omit to inherit the source job's frozen input-volume mounts.
    input_volumes: list[JobInputVolume] | None = Field(default=None, max_length=MAX_INPUT_VOLUMES)
    # When set, the clone pins this secret instead of the source job's pin.
    secret_id: UUID | None = None
    # Omit to inherit the source job's frozen retry policy.
    retry_policy: RetryPolicy | None = None

    @field_validator("outputs", mode="before")
    @classmethod
    def _validate_clone_outputs(cls, value):
        if value is None:
            return None
        return validate_declared_outputs(value)


class BatchJobSubmitRequest(BaseModel):
    name: str
    revision_id: UUID
    plan_id: UUID
    volume_id: UUID
    argv: list[str]
    max_runtime_seconds: int | None = None
    # Naive values are read as UTC (the storage contract); aware values are
    # converted to UTC. A future value creates a dormant queued job that
    # activates at that instant.
    scheduled_for: datetime | None = None
    # Optional volume-relative paths (under /work) the job is expected to
    # produce. Frozen at submission; the finalizer records exists/size
    # evidence for each at the terminal transition.
    outputs: list[str] = Field(default_factory=list, max_length=MAX_DECLARED_OUTPUTS)
    # Optional owner-scoped workload secret. Only the logical id enters the
    # request fingerprint; the resolved version is pinned server-side.
    secret_id: UUID | None = None
    # Optional retry policy frozen on the root; retries are new child jobs
    # created after a retryable terminal result (see BATCH-JOBS.md).
    retry_policy: RetryPolicy | None = None
    # Optional extra read-only input mounts beside the single RW /work volume.
    input_volumes: list[JobInputVolume] = Field(default_factory=list, max_length=MAX_INPUT_VOLUMES)

    @field_validator("outputs", mode="before")
    @classmethod
    def _validate_outputs(cls, value):
        return validate_declared_outputs(value)


class BatchJobSweepRequest(BaseModel):
    """Atomic parameter sweep: one frozen choice set, many argv vectors.

    Every parameter vector becomes one child job in a single transaction;
    the deployment cap on member count is enforced by the service.
    """

    name: str | None = None
    revision_id: UUID
    plan_id: UUID
    volume_id: UUID
    parameters: list[list[str]] = Field(min_length=1, max_length=100)
    max_runtime_seconds: int | None = None
    outputs: list[str] = Field(default_factory=list, max_length=MAX_DECLARED_OUTPUTS)
    retry_policy: RetryPolicy | None = None
    # Every member mounts the same read-only inputs beside its shared /work.
    input_volumes: list[JobInputVolume] = Field(default_factory=list, max_length=MAX_INPUT_VOLUMES)

    @field_validator("outputs", mode="before")
    @classmethod
    def _validate_outputs(cls, value):
        return validate_declared_outputs(value)


class JobScheduleCreateRequest(BaseModel):
    name: str
    cron_expression: str
    timezone: str = "UTC"
    is_active: bool = True
    revision_id: UUID
    plan_id: UUID
    volume_id: UUID
    argv: list[str]
    max_runtime_seconds: int | None = None
    input_volumes: list[JobInputVolume] = Field(default_factory=list, max_length=MAX_INPUT_VOLUMES)


class JobScheduleUpdateRequest(BaseModel):
    name: str | None = None
    cron_expression: str | None = None
    timezone: str | None = None
    is_active: bool | None = None
    revision_id: UUID | None = None
    plan_id: UUID | None = None
    volume_id: UUID | None = None
    argv: list[str] | None = None
    max_runtime_seconds: int | None = None
    # Omit to keep the frozen mounts; an explicit list replaces them.
    input_volumes: list[JobInputVolume] | None = Field(default=None, max_length=MAX_INPUT_VOLUMES)


class JobScheduleDetail(BaseModel):
    id: UUID
    user_id: UUID
    name: str
    cron_expression: str
    timezone: str | None = None
    is_active: bool
    revision_id: UUID | None = None
    plan_id: UUID | None = None
    volume_id: UUID | None = None
    argv: list[str]
    max_runtime_seconds: int
    input_volumes: list[JobInputVolume] = Field(default_factory=list)
    last_run_at: datetime | None = None
    next_run_at: datetime | None = None
    run_count: int = 0
    missed_count: int = 0
    consecutive_failures: int = 0
    last_error: str | None = None
    last_outcome: str | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class JobScheduleListResponse(BaseModel):
    items: list[JobScheduleDetail]


class BatchJobTemplateCreateRequest(BaseModel):
    """Reusable submit payload.

    Deliberately has no ``scheduled_for``: templates are timeless and the
    start time is a per-submission choice. ``secret_id`` is a logical
    reference only; submission re-pins the secret's current version.
    """

    name: str
    revision_id: UUID
    plan_id: UUID
    volume_id: UUID
    argv: list[str]
    max_runtime_seconds: int | None = None
    outputs: list[str] = Field(default_factory=list, max_length=MAX_DECLARED_OUTPUTS)
    retry_policy: RetryPolicy | None = None
    secret_id: UUID | None = None
    input_volumes: list[JobInputVolume] = Field(default_factory=list, max_length=MAX_INPUT_VOLUMES)

    @field_validator("outputs", mode="before")
    @classmethod
    def _validate_template_outputs(cls, value):
        return validate_declared_outputs(value)


class BatchJobTemplateUpdateRequest(BaseModel):
    """Partial template update; omitted fields keep their stored values.

    An explicit ``null`` for ``secret_id``/``retry_policy`` clears that
    reference; other fields must carry real values when present.
    """

    name: str | None = None
    revision_id: UUID | None = None
    plan_id: UUID | None = None
    volume_id: UUID | None = None
    argv: list[str] | None = None
    max_runtime_seconds: int | None = None
    outputs: list[str] | None = None
    retry_policy: RetryPolicy | None = None
    secret_id: UUID | None = None
    input_volumes: list[JobInputVolume] | None = Field(default=None, max_length=MAX_INPUT_VOLUMES)

    @field_validator("outputs", mode="before")
    @classmethod
    def _validate_template_outputs(cls, value):
        if value is None:
            return None
        return validate_declared_outputs(value)


class BatchJobTemplateDetail(BaseModel):
    id: UUID
    owner_id: UUID
    name: str
    revision_id: UUID | None = None
    plan_id: UUID | None = None
    volume_id: UUID | None = None
    argv: list[str]
    max_runtime_seconds: int
    outputs: list[str] = Field(default_factory=list)
    input_volumes: list[JobInputVolume] = Field(default_factory=list)
    retry_policy: RetryPolicy | None = None
    secret_id: UUID | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class BatchJobTemplateListResponse(BaseModel):
    items: list[BatchJobTemplateDetail]


class ScheduleRunHistoryItem(BaseModel):
    id: UUID
    schedule_kind: str
    schedule_id: UUID
    outcome: str
    reason_code: str | None = None
    detail: str | None = None
    occurrence_at: datetime | None = None
    evaluated_at: datetime | None = None
    missed_count: int = 0
    result_id: UUID | None = None
    created_at: datetime | None = None


class ScheduleRunHistoryResponse(BaseModel):
    items: list[ScheduleRunHistoryItem]


class JobEnvironmentSummary(BaseModel):
    revision_id: UUID
    environment_id: UUID
    name: str
    display_label: str
    fingerprint: str
    image_reference: str | None = None


class JobPlanSummary(BaseModel):
    id: UUID
    name: str
    cpu: float
    memory_mib: int
    disk_mib: int
    gpu_count: int
    cost_per_hour: int


class JobVolumeSummary(BaseModel):
    id: UUID
    display_name: str
    available: bool


class JobInputVolumeSummary(BaseModel):
    """One frozen read-only input mount on a job detail response."""

    volume_id: UUID
    mount_path: str
    display_name: str = ""
    visibility: str = ""
    available: bool = False


class JobRuntimeLimits(BaseModel):
    max_runtime_seconds: int


class JobResult(BaseModel):
    exit_code: int | None = None
    outcome_code: JobOutcome
    started_at: datetime | None = None
    finished_at: datetime | None = None
    duration_seconds: int | None = None
    proof: str | None = None


class JobLogSummary(BaseModel):
    state: JobLogState
    truncated: bool
    size_bytes: int
    expires_at: datetime | None = None


class JobBilling(BaseModel):
    mode: BillingMode
    charged: int = 0
    authorized: int = 0
    rate_per_hour: int = 0
    state: str = "none"
    unpaid: int = 0


class JobOutputEvidence(BaseModel):
    path: str
    exists: bool
    size_bytes: int | None = None


class BatchJobSummary(BaseModel):
    id: UUID
    name: str
    state: JobState
    reason_code: str | None = None
    environment_name: str
    created_at: datetime
    scheduled_for: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    can_cancel: bool
    attempt_number: int = 1
    parent_id: UUID | None = None
    root_id: UUID | None = None
    group_id: UUID | None = None
    next_attempt_at: datetime | None = None


class JobAttemptSummary(BaseModel):
    """One attempt in a retry chain, ordered by attempt_number."""

    id: UUID
    attempt_number: int
    parent_id: UUID | None = None
    state: JobState
    reason_code: str | None = None
    exit_code: int | None = None
    outcome_code: str | None = None
    created_at: datetime
    finished_at: datetime | None = None
    can_cancel: bool = False


class BatchJobListResponse(BaseModel):
    items: list[BatchJobSummary]
    next_cursor: str | None = None


class JobSecretSummary(BaseModel):
    """Metadata-only reference to the secret pinned for one job."""

    id: UUID
    name: str
    version: int
    state: str


class BatchJobDetail(BaseModel):
    id: UUID
    name: str
    state: JobState
    reason_code: str | None = None
    reason_message: str | None = None
    created_at: datetime
    updated_at: datetime
    scheduled_for: datetime | None = None
    activated_at: datetime | None = None
    queue_expires_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    deadline_at: datetime | None = None
    can_cancel: bool
    replayed: bool = False
    environment: JobEnvironmentSummary
    plan: JobPlanSummary
    volume: JobVolumeSummary
    input_volumes: list[JobInputVolumeSummary] = Field(default_factory=list)
    argv: list[str]
    limits: JobRuntimeLimits
    result: JobResult | None = None
    logs: JobLogSummary
    billing: JobBilling
    declared_outputs: list[str] = Field(default_factory=list)
    output_evidence: list[JobOutputEvidence] = Field(default_factory=list)
    secret: JobSecretSummary | None = None
    # Exclusive GPU reservation journaled at admission (0/empty until then,
    # and in shared/legacy pool mode the count is set but devices are empty).
    reserved_gpu: int = 0
    reserved_gpu_devices: list[str] = Field(default_factory=list)
    # Retry lineage and the full attempt chain for this job's root.
    parent_id: UUID | None = None
    root_id: UUID | None = None
    attempt_number: int = 1
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    next_attempt_at: datetime | None = None
    retry_spawned_child_id: UUID | None = None
    retry_exhausted_reason: str | None = None
    group_id: UUID | None = None
    attempts: list[JobAttemptSummary] = Field(default_factory=list)


class BatchJobGroupDetail(BaseModel):
    """One sweep group; status counts are derived from member rows."""

    id: UUID
    name: str
    status: str
    total: int
    active: int = 0
    succeeded: int = 0
    failed: int = 0
    cancelled: int = 0
    timed_out: int = 0
    expired: int = 0
    recovery_required: int = 0
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    created_at: datetime
    replayed: bool = False
    children: list[BatchJobSummary] = Field(default_factory=list)


class BatchJobGroupListResponse(BaseModel):
    items: list[BatchJobGroupDetail]


class BatchJobGroupCancelResponse(BaseModel):
    group: BatchJobGroupDetail
    results: list[BatchJobBulkCancelItem] = Field(default_factory=list)
    succeeded: list[str] = Field(default_factory=list)
    failed: list[dict[str, str]] = Field(default_factory=list)
    total: int
    success_count: int
    failure_count: int


class JobLogsResponse(BaseModel):
    state: JobLogState
    text: str | None = None
    truncated: bool = False
    size_bytes: int = 0
    expires_at: datetime | None = None
    encoding: str | None = None
