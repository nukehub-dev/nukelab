# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Durable single-run batch job intent, journal and bounded log payload."""

import uuid

from sqlalchemy import (
    Boolean,
    Column,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy import (
    text as sql_text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.time_utils import utc_now
from app.db.base import Base

ACTIVE_JOB_STATES = ("queued", "starting", "running", "cancelling", "recovery_required")
TERMINAL_JOB_STATES = ("succeeded", "failed", "cancelled", "timed_out", "expired")


class BatchJob(Base):
    """One owner-scoped noninteractive request and its execution journal."""

    __tablename__ = "batch_jobs"
    __table_args__ = (
        Index(
            "uq_batch_jobs_owner_idempotency",
            "user_id",
            "idempotency_key_hash",
            unique=True,
        ),
        Index("ix_batch_jobs_owner_history", "user_id", "created_at", "id"),
        Index(
            "ix_batch_jobs_pending_dispatch",
            "created_at",
            "id",
            postgresql_where=sql_text("state = 'queued'"),
        ),
        Index(
            "ix_batch_jobs_queued_expiry",
            "queue_expires_at",
            "id",
            postgresql_where=sql_text("state = 'queued'"),
        ),
        Index(
            "ix_batch_jobs_scheduled_due",
            "scheduled_for",
            "id",
            postgresql_where=sql_text("state = 'queued' AND scheduled_for IS NOT NULL"),
        ),
        Index(
            "ix_batch_jobs_active_recovery",
            "state",
            "heartbeat_at",
            "id",
            postgresql_where=sql_text(
                "state IN ('starting', 'running', 'cancelling', 'recovery_required')"
            ),
        ),
        Index(
            "ix_batch_jobs_unreleased_reservations",
            "reserved_at",
            "id",
            postgresql_where=sql_text("reservation_active = true"),
        ),
        Index("ix_batch_jobs_root_chain", "root_id", "attempt_number", "id"),
        Index("ix_batch_jobs_group", "group_id", "created_at", "id"),
        Index(
            "ix_batch_jobs_retry_spawn_pending",
            "next_attempt_at",
            "id",
            postgresql_where=sql_text("retry_spawn_pending = true"),
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(120), nullable=False)
    idempotency_key_hash = Column(String(64), nullable=False)
    request_fingerprint = Column(String(64), nullable=False)

    revision_id = Column(
        UUID(as_uuid=True),
        ForeignKey("environment_revisions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    plan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("server_plans.id", ondelete="SET NULL"),
        nullable=True,
    )
    volume_id = Column(
        UUID(as_uuid=True),
        ForeignKey("volumes.id", ondelete="SET NULL"),
        nullable=True,
    )

    argv = Column(JSONB, nullable=False)
    # Frozen volume-relative output paths declared at submission, plus the
    # terminal evidence recorded by the finalizer (null until a terminal
    # result is proven; recovery-required rows never gain evidence).
    declared_outputs = Column(JSONB, nullable=False, default=list, server_default="[]")
    # Frozen read-only input mounts [{volume_id, mount_path, display_name,
    # visibility, name, access}] beside the single RW /work output volume.
    input_volumes = Column(JSONB, nullable=False, default=list, server_default="[]")
    output_evidence = Column(JSONB, nullable=True)
    max_runtime_seconds = Column(Integer, nullable=False)

    # Public state plus the sanitized wait/proof reason.
    state = Column(String(30), nullable=False, default="queued")
    reason_code = Column(String(64), nullable=True)
    state_changed_at = Column(DateTime, nullable=False, default=utc_now)

    # Queue and execution checkpoints. Naive UTC. A dormant scheduled job
    # (scheduled_for set, activated_at null) has no queue deadline until
    # admission activates it at or after scheduled_for.
    scheduled_for = Column(DateTime, nullable=True)
    activated_at = Column(DateTime, nullable=True)
    queue_expires_at = Column(DateTime, nullable=True)
    reserved_at = Column(DateTime, nullable=True)
    prepare_requested_at = Column(DateTime, nullable=True)
    prepared_at = Column(DateTime, nullable=True)
    create_requested_at = Column(DateTime, nullable=True)
    start_requested_at = Column(DateTime, nullable=True)
    start_observed_at = Column(DateTime, nullable=True)
    deadline_at = Column(DateTime, nullable=True)
    started_at = Column(DateTime, nullable=True)
    finished_at = Column(DateTime, nullable=True)
    stop_requested_at = Column(DateTime, nullable=True)

    # Immutable submission snapshots. Never expose configuration/environment values.
    revision_snapshot = Column(JSONB, nullable=False)
    plan_snapshot = Column(JSONB, nullable=False)
    volume_snapshot = Column(JSONB, nullable=False)

    # Reservation/volume exclusion retained until runtime termination is proven.
    reservation_active = Column(Boolean, nullable=False, default=False, server_default="false")
    volume_operation_id = Column(UUID(as_uuid=True), nullable=True)
    reserved_cpu = Column(Float, nullable=True)
    reserved_memory_mib = Column(Integer, nullable=True)
    reserved_disk_mib = Column(Integer, nullable=True)
    # Journaled at admission in the same transaction as the exclusive GPU
    # allocation rows, before any runtime create checkpoint. Devices are the
    # allocator pool names (empty in shared/legacy mode); the count is the
    # plan's gpu_limit. Retained until the fenced terminal release.
    reserved_gpu = Column(Integer, nullable=True, default=0, server_default="0")
    reserved_gpu_devices = Column(JSONB, nullable=True, default=list, server_default="[]")
    volume_fencing_token = Column(UUID(as_uuid=True), nullable=True)

    # Separately idempotent container cleanup after the terminal result is durable.
    cleanup_state = Column(String(20), nullable=False, default="pending", server_default="pending")
    cleanup_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    last_cleanup_at = Column(DateTime, nullable=True)

    # Observed runtime identity and fenced executor liveness.
    container_id = Column(String(255), nullable=True)
    container_name = Column(String(255), nullable=True)
    runtime_identity = Column(JSONB, nullable=True)
    executor_id = Column(UUID(as_uuid=True), nullable=True)
    heartbeat_at = Column(DateTime, nullable=True)
    fencing_token = Column(UUID(as_uuid=True), nullable=False, default=uuid.uuid4)

    # Immutable terminal result written with the first terminal transition.
    exit_code = Column(Integer, nullable=True)
    outcome_code = Column(String(30), nullable=True)
    proof_class = Column(String(30), nullable=True)
    result_recorded_at = Column(DateTime, nullable=True)

    # Bounded log metadata; payload lives in batch_job_logs.
    log_state = Column(String(20), nullable=False, default="pending", server_default="pending")
    log_truncated = Column(Boolean, nullable=False, default=False, server_default="false")
    log_size_bytes = Column(Integer, nullable=False, default=0, server_default="0")
    log_expires_at = Column(DateTime, nullable=True)

    billing_mode = Column(
        String(20), nullable=False, default="zero_cost", server_default="zero_cost"
    )
    charged_credits = Column(Integer, nullable=False, default=0, server_default="0")
    authorized_credits = Column(Integer, nullable=False, default=0, server_default="0")
    billing_rate_per_hour = Column(Integer, nullable=False, default=0, server_default="0")
    billing_state = Column(String(20), nullable=False, default="none", server_default="none")
    billing_transaction_id = Column(UUID(as_uuid=True), nullable=True)

    # Retry lineage. Terminal rows are immutable: a retry is always a new
    # child row (parent_id -> the terminal attempt that spawned it, root_id ->
    # the chain root, attempt_number 1-based). retry_policy is the frozen
    # snapshot submitted on the root and copied to every attempt. When a
    # terminal result is retryable, the finalization transaction stamps
    # retry_spawn_pending plus next_attempt_at (the backoff instant); the
    # spawner then creates the child, clears the flag, links it in
    # retry_spawned_child_id, or records retry_exhausted_reason when the
    # chain can never spawn again (for example billing_unavailable).
    parent_id = Column(
        UUID(as_uuid=True),
        ForeignKey("batch_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    root_id = Column(
        UUID(as_uuid=True),
        ForeignKey("batch_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    attempt_number = Column(Integer, nullable=False, default=1, server_default="1")
    retry_policy = Column(JSONB, nullable=True)
    next_attempt_at = Column(DateTime, nullable=True)
    retry_spawn_pending = Column(Boolean, nullable=False, default=False, server_default="false")
    retry_spawned_child_id = Column(
        UUID(as_uuid=True),
        ForeignKey("batch_jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    retry_exhausted_reason = Column(String(64), nullable=True)

    # Owning parameter-sweep group, when this job was submitted as one member
    # of an atomic group submission. Group children are chain roots.
    group_id = Column(
        UUID(as_uuid=True),
        ForeignKey("batch_job_groups.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)


class BatchJobGroup(Base):
    """One atomic parameter-sweep submission and its frozen member choices.

    Children are ordinary batch_jobs rows carrying group_id, created in the
    same transaction as this row; group status is derived from the children
    at read time and never stored.
    """

    __tablename__ = "batch_job_groups"
    __table_args__ = (
        Index(
            "uq_batch_job_groups_owner_idempotency",
            "user_id",
            "idempotency_key_hash",
            unique=True,
        ),
        Index("ix_batch_job_groups_owner_history", "user_id", "created_at", "id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(120), nullable=False)
    idempotency_key_hash = Column(String(64), nullable=False)
    request_fingerprint = Column(String(64), nullable=False)

    revision_id = Column(
        UUID(as_uuid=True),
        ForeignKey("environment_revisions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    plan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("server_plans.id", ondelete="SET NULL"),
        nullable=True,
    )
    volume_id = Column(
        UUID(as_uuid=True),
        ForeignKey("volumes.id", ondelete="SET NULL"),
        nullable=True,
    )

    # Frozen member argv vectors in submission order.
    parameters = Column(JSONB, nullable=False)
    declared_outputs = Column(JSONB, nullable=False, default=list, server_default="[]")
    input_volumes = Column(JSONB, nullable=False, default=list, server_default="[]")
    retry_policy = Column(JSONB, nullable=True)
    max_runtime_seconds = Column(Integer, nullable=False)

    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)


class BatchJobLog(Base):
    """One byte-bounded retained log tail per job; payload-free row when purged."""

    __tablename__ = "batch_job_logs"
    __table_args__ = (Index("ix_batch_job_logs_expires_at", "expires_at"),)

    job_id = Column(
        UUID(as_uuid=True),
        ForeignKey("batch_jobs.id", ondelete="CASCADE"),
        primary_key=True,
    )
    text = Column(Text, nullable=False)
    encoding = Column(String(20), nullable=False, default="utf-8", server_default="utf-8")
    truncated = Column(Boolean, nullable=False, default=False, server_default="false")
    size_bytes = Column(Integer, nullable=False, default=0, server_default="0")
    captured_at = Column(DateTime, nullable=False, default=utc_now)
    expires_at = Column(DateTime, nullable=True)
