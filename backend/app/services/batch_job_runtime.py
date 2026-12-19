# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Headless batch-job create/start checkpoints and observed launch state.

The runtime rehydrates only the admitted job journal: the frozen revision
snapshot supplies the command environment and toolchain layout, while the
runtime identity supplies the exact image. It never re-resolves a mutable image
tag or re-authorizes a revoked revision. Every external call is preceded by a
durable checkpoint, and an ambiguous response never authorizes another create
or start.
"""

from __future__ import annotations

import asyncio
import copy
import io
import re
import tarfile
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.container.driver import (
    ContainerDriver,
    ContainerDriverError,
    ImmutableToolchainCacheError,
)
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.batch_job import TERMINAL_JOB_STATES, BatchJob
from app.models.volume import Volume
from app.models.worker_heartbeat import WorkerHeartbeat
from app.models.workload_secret import (
    USE_AUTHORIZED,
    USE_DELIVERED,
    USE_STAGED,
    BatchJobSecretUse,
)
from app.services.activity_service import ActivityService
from app.services.admission_service import acquire_admission_lock
from app.services.batch_job_admission_service import (
    BatchJobAdmissionService,
)
from app.services.batch_job_evidence import ExecutionDisposition, JobExecutionEvidence
from app.services.batch_job_finalizer import BatchJobFinalizer, JobReleaseProof, journal_matches
from app.services.job_input_volumes import parse_input_volumes
from app.services.operation_heartbeat import operation_heartbeat
from app.services.worker_heartbeat import current_executor_id
from app.services.workload_secret_service import (
    SecretPinUnavailable,
    decrypt_pinned_secret,
    load_secret_use,
    validate_pinned_secret,
)

logger = get_logger(__name__)

ACTIVE_RUNTIME_STATES = ("starting", "running", "cancelling")
_ACTIVE_STATES = frozenset(ACTIVE_RUNTIME_STATES)
_TERMINAL_STATES = frozenset(TERMINAL_JOB_STATES)
_FIXED_ENV_KEYS = frozenset({"HOME", "TMPDIR", "PYTHONDONTWRITEBYTECODE", "PYTHONUNBUFFERED"})
_PLATFORM_ENV_PREFIXES = (
    "NUKELAB_AUTH_",
    "NUKELAB_SERVER_",
    "JWT_",
    "DATABASE_",
    "REDIS_",
    "CELERY_",
    "SMTP_",
)
_ENV_KEY_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_ENV_REFERENCE_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LOG_TAIL_LINES = 5000
_PROOF_RUNTIME = "runtime"
_PROOF_CONTROL = "control_plane"
_PROOF_ARTIFACT = "artifact"


@dataclass(frozen=True, slots=True)
class JobStateSnapshot:
    """Plain fields rehydrated from the admitted job row."""

    job_id: uuid.UUID
    owner_id: uuid.UUID
    name: str
    state: str
    reason_code: str | None
    argv: tuple[str, ...]
    max_runtime_seconds: int
    revision_snapshot: dict
    plan_snapshot: dict
    volume_snapshot: dict
    volume_name: str | None
    runtime_identity: dict
    reserved_cpu: float | None
    reserved_memory_mib: int | None
    reserved_disk_mib: int | None
    container_id: str | None
    container_name: str | None
    fencing_token: uuid.UUID
    volume_fencing_token: uuid.UUID | None
    volume_operation_id: uuid.UUID | None
    volume_id: uuid.UUID | None
    reservation_active: bool
    create_requested_at: datetime | None
    start_requested_at: datetime | None
    start_observed_at: datetime | None
    started_at: datetime | None
    deadline_at: datetime | None
    stop_requested_at: datetime | None
    heartbeat_at: datetime | None
    executor_id: uuid.UUID | None
    finished_at: datetime | None
    exit_code: int | None
    cleanup_state: str
    cleanup_attempts: int
    log_expires_at: datetime | None
    prepare_requested_at: datetime | None = None
    prepared_at: datetime | None = None
    state_changed_at: datetime | None = None
    billing_mode: str = "free"
    # Exclusive GPU reservation journaled at admission (None/empty for CPU
    # jobs and for rows admitted before GPU jobs existed).
    reserved_gpu: int | None = None
    reserved_gpu_devices: tuple[str, ...] = ()
    # Frozen read-only input mounts ({volume_id, mount_path, name, ...}).
    input_volumes: tuple[dict, ...] = ()


@dataclass(frozen=True, slots=True)
class RuntimeStartResult:
    job_id: uuid.UUID
    action: str
    container_id: str | None = None
    detail: str | None = None
    snapshot: JobStateSnapshot | None = None


@dataclass(frozen=True, slots=True)
class ContainerLookup:
    status: str
    container_id: str | None = None
    info: dict | None = None


@dataclass(frozen=True, slots=True)
class RuntimeEvidence:
    """Daemon evidence for one job's main container and prep helper.

    ``state`` is ``present``, ``absent``, ``conflict`` or ``unavailable``.
    ``conflict`` means the deterministic name or labels resolve to an object
    that is not the exact fenced job runtime; it is never released.
    """

    state: str
    container_id: str | None = None
    info: dict | None = None
    helper: str = "unknown"
    removed_unstarted: bool = False
    observed_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class LogCapture:
    state: str
    text: str | None
    truncated: bool
    size_bytes: int
    expires_at: datetime | None


@dataclass(frozen=True, slots=True)
class _Prepared:
    mounts: list[dict]
    env: dict[str, str]
    limits: dict
    # Decrypted pinned secret held only in worker memory between prepare and
    # delivery; never persisted, logged, or placed in env/argv/labels.
    secret_value: bytes | None = None
    # Read-only /inputs/<slug> mounts, passed to the driver separately.
    input_mounts: list[dict] = field(default_factory=list)


def _secret_tar(plaintext: bytes) -> bytes:
    """Build the one-file ``secret`` archive delivered to /tmp/.nukelab-secret."""
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        info = tarfile.TarInfo(name="secret")
        info.size = len(plaintext)
        info.mode = 0o400
        info.mtime = 0
        archive.addfile(info, io.BytesIO(plaintext))
    return buffer.getvalue()


def _snapshot_template_id(snapshot: JobStateSnapshot) -> uuid.UUID | None:
    raw = snapshot.revision_snapshot.get("environment_id")
    if not isinstance(raw, str):
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return None


@dataclass(frozen=True, slots=True)
class _Checkpoint:
    action: str
    snapshot: JobStateSnapshot | None = None


def _status(error: BaseException) -> int | None:
    value = getattr(error, "status", None)
    return value if isinstance(value, int) else None


def _error_code(error: BaseException) -> str:
    code = getattr(error, "code", None)
    if isinstance(code, str) and code:
        return code
    message = str(error)
    return message if message else type(error).__name__


def _is_validation_error(error: BaseException) -> bool:
    return isinstance(error, ContainerDriverError) and str(error).startswith(
        "Invalid batch job request:"
    )


def _runtime_time(value: object) -> datetime | None:
    """Parse Docker's RFC3339 timestamps, rejecting its zero value."""
    if not isinstance(value, str) or not value:
        return None
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
    if parsed.year <= 1:
        return None
    return parsed


def _labels(info: dict) -> dict:
    config = info.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    return labels if isinstance(labels, dict) else {}


def _fresh(value: datetime | None, *, now: datetime, stale_seconds: int) -> bool:
    if not isinstance(value, datetime):
        return False
    if value.tzinfo is not None:
        value = value.astimezone(UTC).replace(tzinfo=None)
    return now - value < timedelta(seconds=stale_seconds)


@dataclass(frozen=True, slots=True)
class _WorkerRegistration:
    executor_id: uuid.UUID
    state: str
    heartbeat_at: datetime
    container_id: str | None
    container_started_at: str | None
    single_process_container: bool


async def _fresh_replacement_executor(
    db: AsyncSession,
    heartbeat: _WorkerRegistration,
    *,
    now: datetime,
) -> uuid.UUID | None:
    """Find a live successor on the same worker-container incarnation."""
    cutoff = now - timedelta(seconds=settings.worker_heartbeat_stale_seconds)
    async with db.begin():
        return await db.scalar(
            select(WorkerHeartbeat.executor_id)
            .where(
                WorkerHeartbeat.container_id == heartbeat.container_id,
                WorkerHeartbeat.container_started_at == heartbeat.container_started_at,
                WorkerHeartbeat.executor_id != heartbeat.executor_id,
                WorkerHeartbeat.state == "running",
                WorkerHeartbeat.heartbeat_at >= cutoff,
            )
            .limit(1)
        )


async def _incarnation_liveness(
    db: AsyncSession,
    heartbeat: _WorkerRegistration,
    *,
    now: datetime,
    driver: ContainerDriver,
) -> str:
    """Resolve a stale worker row from its process-container incarnation.

    Mirrors operation recovery: only a stopped/restarted/replaced worker
    container proves the executor is gone. A merely stale row with a live,
    unchanged worker container stays ambiguous.
    """
    if not heartbeat.container_id or not heartbeat.container_started_at:
        return "ambiguous"
    try:
        info = await driver.get_container_info(heartbeat.container_id)
    except ContainerDriverError as exc:
        if _status(exc) == 404:
            return "stopped"
        return "ambiguous"
    except Exception:
        return "ambiguous"
    if not isinstance(info, dict) or not info:
        return "ambiguous"
    container_id = info.get("Id")
    if not isinstance(container_id, str):
        return "ambiguous"
    if container_id != heartbeat.container_id:
        return "ambiguous"
    state = _state(info)
    running = state.get("Running")
    if type(running) is not bool:
        return "ambiguous"
    if running is False:
        return "stopped"
    started_at = state.get("StartedAt")
    if not isinstance(started_at, str) or not started_at:
        return "ambiguous"
    if started_at != heartbeat.container_started_at:
        return "stopped"
    if not heartbeat.single_process_container:
        return "ambiguous"
    if await _fresh_replacement_executor(db, heartbeat, now=now) is not None:
        return "stopped"
    return "ambiguous"


async def executor_liveness(
    db: AsyncSession,
    snapshot: JobStateSnapshot,
    *,
    now: datetime | None = None,
    driver: ContainerDriver | None = None,
) -> str:
    """Judge the fenced executor claim from process and incarnation evidence.

    A stale per-job heartbeat is only an inspection trigger. The process
    registry and its container incarnation decide whether the executor is
    alive; a missing worker row stays ambiguous. A fresh worker row is alive.
    A stopped worker row is a graceful stop marker. When a driver is supplied,
    a stale row is resolved by the worker container's absence, stop, restart or
    a fresh successor executor; an unchanged live worker remains ambiguous.
    """
    observed_at = now or utc_now()
    if snapshot.executor_id is None:
        return "ambiguous"
    async with db.begin():
        row = await db.get(WorkerHeartbeat, snapshot.executor_id, populate_existing=True)
        heartbeat = (
            _WorkerRegistration(
                row.executor_id,
                row.state,
                row.heartbeat_at,
                row.container_id,
                row.container_started_at,
                row.single_process_container,
            )
            if row is not None
            else None
        )
    if heartbeat is not None:
        if heartbeat.state == "stopped":
            return "stopped"
        if _fresh(
            heartbeat.heartbeat_at,
            now=observed_at,
            stale_seconds=settings.worker_heartbeat_stale_seconds,
        ):
            return "alive"
        if driver is not None:
            return await _incarnation_liveness(
                db,
                heartbeat,
                now=observed_at,
                driver=driver,
            )
        return "ambiguous"
    if _fresh(
        snapshot.heartbeat_at,
        now=observed_at,
        stale_seconds=settings.batch_jobs_heartbeat_stale_seconds,
    ):
        return "alive"
    return "ambiguous"


def _state(info: dict) -> dict:
    value = info.get("State")
    return value if isinstance(value, dict) else {}


def container_status(info: dict) -> str:
    """Return created, running, exited/dead, or an unexpected state name."""
    state = _state(info)
    raw = str(state.get("Status") or "").lower()
    if state.get("Running") is True or raw == "running":
        return "running"
    if bool(state.get("FinishedAt")) and _runtime_time(state.get("FinishedAt")) is not None:
        return "exited"
    if raw in ("exited", "dead"):
        return "exited"
    if raw == "created":
        return "created"
    if raw:
        return raw
    return "unknown"


def validate_job_container(job: JobStateSnapshot, info: dict) -> str | None:
    """Validate the deterministic ownership labels and admitted image identity."""
    labels = _labels(info)
    if labels.get("nukelab.job.id") != str(job.job_id):
        return "identity_mismatch"
    if labels.get("nukelab.job.fence") != str(job.fencing_token):
        return "identity_mismatch"
    if labels.get("nukelab.workload") != "job":
        return "identity_mismatch"
    expected_image = job.runtime_identity.get("local_id")
    if isinstance(expected_image, str) and info.get("Image") != expected_image:
        return "identity_mismatch"
    expected_name = job.container_name
    actual_name = info.get("Name")
    if (
        isinstance(expected_name, str)
        and isinstance(actual_name, str)
        and actual_name.lstrip("/") != expected_name
    ):
        return "identity_mismatch"
    return None


def sanitize_environment(configuration: dict) -> dict[str, str]:
    """Keep approved template variables but never platform auth/server secrets."""
    raw = configuration.get("environment_variables")
    if not isinstance(raw, dict):
        return {}
    environment: dict[str, str] = {}
    for key, value in raw.items():
        if (
            not isinstance(key, str)
            or not isinstance(value, str)
            or not _ENV_KEY_RE.fullmatch(key)
            or key in _FIXED_ENV_KEYS
            or key.startswith(_PLATFORM_ENV_PREFIXES)
            or len(value) > 8192
            or "\x00" in value
        ):
            continue
        environment[key] = value
    return environment


def _expand_env_vars(value: str, environment: dict[str, str]) -> str:
    def replace_reference(match: re.Match[str]) -> str:
        return environment.get(match.group(1), "")

    return _ENV_REFERENCE_RE.sub(replace_reference, value)


def _cpu_count(cpu: float | None) -> int:
    try:
        value = int(cpu or 1)
    except (TypeError, ValueError):
        value = 1
    return max(1, value)


def _bounded_limits(snapshot: JobStateSnapshot) -> dict:
    memory_mib = int(snapshot.reserved_memory_mib or 0)
    if memory_mib <= 0:
        memory_mib = 512
    limits = {
        "cpu": max(0.1, float(snapshot.reserved_cpu or 1.0)),
        "memory_bytes": memory_mib * 1024**2,
        "pids_limit": settings.batch_jobs_pids_limit,
        "tmpfs_bytes": settings.batch_jobs_tmpfs_bytes,
    }
    # GPU keys are threaded only for GPU jobs so CPU job limits (and every
    # driver fake keyed on them) stay byte-identical to before.
    gpu_count = int(snapshot.reserved_gpu or 0)
    if gpu_count > 0:
        limits["gpu_limit"] = gpu_count
        limits["gpu_devices"] = list(snapshot.reserved_gpu_devices)
    return limits


def capture_tail(logs: str, *, now: datetime | None = None) -> LogCapture:
    """Encode before truncation so malformed output cannot raise or overrun."""
    raw = logs if isinstance(logs, str) else str(logs)
    encoded = raw.encode("utf-8", errors="replace")
    size_bytes = len(encoded)
    limit = settings.batch_jobs_log_tail_bytes
    truncated = size_bytes > limit
    if truncated:
        text = encoded[-limit:].decode("utf-8", errors="ignore")
    else:
        text = raw.encode("utf-8", errors="replace").decode("utf-8", errors="replace")
    expires_at = (now or utc_now()) + timedelta(seconds=settings.batch_jobs_log_retention_seconds)
    return LogCapture(
        state="truncated" if truncated else "available",
        text=text,
        truncated=truncated,
        size_bytes=size_bytes,
        expires_at=expires_at,
    )


class BatchJobRuntimeService:
    """Create and start exactly one admitted headless job container."""

    def __init__(
        self,
        db: AsyncSession,
        driver: ContainerDriver,
        *,
        admission: BatchJobAdmissionService | None = None,
        finalizer: BatchJobFinalizer | None = None,
    ):
        self.db = db
        self.driver = driver
        self.admission = admission or BatchJobAdmissionService(db, driver)
        self.finalizer = finalizer or BatchJobFinalizer(db, driver, admission=self.admission)

    async def _clean_session(self) -> None:
        if self.db.new or self.db.dirty or self.db.deleted:
            raise RuntimeError("Batch job runtime requires a clean session")
        if self.db.in_transaction():
            await self.db.rollback()

    @asynccontextmanager
    async def _heartbeat(self, snapshot: JobStateSnapshot):
        """Refresh only active fenced job rows during long runtime I/O."""
        async with operation_heartbeat(
            kind="job",
            operation_id=snapshot.job_id,
            fencing_token=snapshot.fencing_token,
            executor_id=current_executor_id(),
        ):
            yield

    async def load(self, job_id: uuid.UUID) -> JobStateSnapshot | None:
        """Read the journal and the immutable volume identity in one snapshot."""
        await self._clean_session()
        async with self.db.begin():
            job = await self.db.scalar(
                select(BatchJob)
                .where(BatchJob.id == job_id)
                .execution_options(populate_existing=True)
            )
            if job is None:
                return None
            volume_name = (
                await self.db.scalar(select(Volume.name).where(Volume.id == job.volume_id))
                if job.volume_id is not None
                else None
            )
            return _snapshot(job, volume_name=volume_name)

    async def start(self, job_id: uuid.UUID) -> RuntimeStartResult:
        """Resume the admitted job without ever re-creating or re-starting it."""
        snapshot = await self.load(job_id)
        if snapshot is None:
            return RuntimeStartResult(job_id=job_id, action="noop", detail="job_not_found")
        if snapshot.state not in _ACTIVE_STATES or not snapshot.reservation_active:
            return RuntimeStartResult(job_id=job_id, action="noop", detail="not_active")
        if snapshot.state == "cancelling" or snapshot.stop_requested_at is not None:
            return await self.cancel_before_start(snapshot)
        if snapshot.state != "starting":
            return RuntimeStartResult(job_id=job_id, action="noop", detail="not_starting")
        if (
            snapshot.container_id is not None
            or snapshot.prepare_requested_at is not None
            or snapshot.create_requested_at is not None
        ):
            # A prior executor may have claimed preparation or created a
            # runtime. Never prepare or create again; inspect the deterministic
            # identity and let the monitor start only a container with no start
            # checkpoint.
            return await self._observe_existing(snapshot)

        # Claim the preparation itself before any toolchain/volume helper I/O.
        # A duplicate task or monitor that sees this claim must only inspect.
        checkpoint = await self._checkpoint_prepare(snapshot)
        if checkpoint.action == "cancelled":
            return await self.cancel_before_start(checkpoint.snapshot or snapshot)
        if checkpoint.action == "existing":
            return await self._observe_existing(checkpoint.snapshot or snapshot)
        if checkpoint.action != "prepare" or checkpoint.snapshot is None:
            return RuntimeStartResult(job_id=job_id, action="noop", detail=checkpoint.action)

        claimed = checkpoint.snapshot
        prepared = None
        async with self._heartbeat(claimed):
            prepared = await self._prepare(claimed)
        if isinstance(prepared, RuntimeStartResult):
            return prepared
        if prepared is None:
            return RuntimeStartResult(job_id=job_id, action="noop", detail="preparation_deferred")

        # Re-read before the actual create. Cancellation that landed during
        # preparation is safe to settle because this executor owns the claim
        # and no create has been issued yet.
        completed = await self._acknowledge_preparation(claimed, owned=True)
        if completed is None:
            return RuntimeStartResult(job_id=job_id, action="noop", detail="fenced_out")
        before_create = await self._checkpoint_pre_create(completed)
        if before_create.action == "cancelled":
            return await self._cancel_claimed_before_create(before_create.snapshot or claimed)
        if before_create.action == "existing":
            return await self._observe_existing(before_create.snapshot or claimed)
        if before_create.action != "create" or before_create.snapshot is None:
            return RuntimeStartResult(job_id=job_id, action="noop", detail=before_create.action)
        return await self._create_and_start(before_create.snapshot, prepared)

    async def start_created(self, job_id: uuid.UUID, container_id: str) -> RuntimeStartResult:
        """Start a container that was created before its start checkpoint."""
        snapshot = await self.load(job_id)
        if snapshot is None:
            return RuntimeStartResult(job_id=job_id, action="noop", detail="job_not_found")
        if (
            snapshot.state != "starting"
            or not snapshot.reservation_active
            or snapshot.start_requested_at is not None
        ):
            return RuntimeStartResult(job_id=job_id, action="noop", detail="not_startable")
        if snapshot.state == "cancelling" or snapshot.stop_requested_at is not None:
            return await self.cancel_before_start(snapshot)
        lookup = await self.lookup_container(snapshot)
        if (
            lookup.status != "found"
            or lookup.container_id != container_id
            or lookup.info is None
            or container_status(lookup.info) != "created"
        ):
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        liveness = await executor_liveness(self.db, snapshot, driver=self.driver)
        if liveness != "stopped":
            return RuntimeStartResult(job_id=job_id, action="noop", detail="executor_unconfirmed")
        # Adopt path: a previously staged secret is never re-staged; only a
        # never-staged pin (crash between create and delivery) is delivered.
        delivery = await self._deliver_secret(snapshot, container_id, None)
        if isinstance(delivery, RuntimeStartResult):
            return delivery
        checkpoint = await self._checkpoint_start(snapshot)
        if checkpoint.action == "cancelled":
            return await self.cancel_before_start(checkpoint.snapshot or snapshot)
        if checkpoint.action == "existing":
            return await self._observe_after_start(checkpoint.snapshot or snapshot)
        if checkpoint.action != "start" or checkpoint.snapshot is None:
            return RuntimeStartResult(job_id=job_id, action="noop", detail=checkpoint.action)
        return await self._start_container(checkpoint.snapshot, container_id)

    async def _validate_secret_pin(self, snapshot: JobStateSnapshot) -> bytes | None:
        """Decrypt the pinned secret if this job has one (pre-create gate)."""
        return await decrypt_pinned_secret(
            self.db,
            job_id=snapshot.job_id,
            owner_id=snapshot.owner_id,
            template_id=_snapshot_template_id(snapshot),
        )

    async def _prepare(self, snapshot: JobStateSnapshot) -> _Prepared | RuntimeStartResult | None:
        image = _runtime_image(snapshot)
        if image is None:
            return await self._fail_terminal(snapshot, "runtime_unverifiable", _PROOF_CONTROL)
        # Final start authorization for the secret pin, before any helper or
        # container I/O: revoked/rotated/re-scoped secrets fail the job here
        # with no runtime created, mirroring the artifact-missing path.
        try:
            secret_value = await self._validate_secret_pin(snapshot)
        except SecretPinUnavailable:
            await self._clean_session()
            return await self._fail_terminal(snapshot, "secret_unavailable", _PROOF_CONTROL)
        await self._clean_session()
        volume_name = snapshot.volume_name
        if not isinstance(volume_name, str) or not volume_name:
            return await self._fail_terminal(snapshot, "volume_unavailable", _PROOF_CONTROL)
        try:
            volume = await self.driver.get_volume(volume_name)
        except Exception as exc:
            logger.warning(
                "Batch job volume inspection deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        if volume is None:
            return await self._fail_terminal(snapshot, "volume_unavailable", _PROOF_CONTROL)

        # Every frozen read-only input must still exist in the daemon before
        # any helper I/O runs against the work volume. Admission already
        # revalidated access and holds every guard; a vanished input volume
        # fails this job truthfully instead of starting without its inputs.
        input_mounts: list[dict] = []
        for entry in snapshot.input_volumes:
            input_name = entry.get("name") if isinstance(entry, dict) else None
            mount_path = entry.get("mount_path") if isinstance(entry, dict) else None
            if not isinstance(input_name, str) or not input_name or not isinstance(mount_path, str):
                return await self._fail_terminal(snapshot, "volume_unavailable", _PROOF_CONTROL)
            try:
                input_volume = await self.driver.get_volume(input_name)
            except Exception as exc:
                logger.warning(
                    "Batch job input volume inspection deferred",
                    extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
                )
                return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
            if input_volume is None:
                return await self._fail_terminal(snapshot, "volume_unavailable", _PROOF_CONTROL)
            input_mounts.append(
                {
                    "Type": "volume",
                    "Source": input_name,
                    "Target": "/" + mount_path,
                    "ReadOnly": True,
                }
            )

        mounts = [
            {
                "Type": "volume",
                "Source": volume_name,
                "Target": "/work",
                "ReadOnly": False,
            }
        ]
        configuration = (
            copy.deepcopy(snapshot.revision_snapshot.get("configuration"))
            if isinstance(snapshot.revision_snapshot.get("configuration"), dict)
            else {}
        )
        environment = sanitize_environment(configuration)
        cpu_count = _cpu_count(snapshot.reserved_cpu)
        environment["NUKELAB_JOB_ID"] = str(snapshot.job_id)
        environment["NUKELAB_JOB_NAME"] = snapshot.name
        environment["NUKELAB_USER_ID"] = str(snapshot.owner_id)
        environment["NUKELAB_CPU_COUNT"] = str(cpu_count)
        environment["OMP_NUM_THREADS"] = str(cpu_count)

        toolchain_identity = snapshot.revision_snapshot.get("toolchain_identity")
        if toolchain_identity is not None:
            prepared = await self._prepare_toolchain(
                snapshot, toolchain_identity, configuration, environment
            )
            if isinstance(prepared, RuntimeStartResult):
                return prepared
            if prepared is None:
                return None
            mount, manifest, toolchain_image = prepared
            mounts.append(mount)
            await self._apply_toolchain_environment(
                snapshot, toolchain_image, manifest, environment
            )
            target = mount.get("Target")
            if isinstance(target, str) and target:
                environment.setdefault("NUKE_DIR", target)

        try:
            await self.driver.prepare_batch_volume(
                name=f"nukelab-job-prep-{snapshot.job_id}",
                image=image,
                volume=volume_name,
                labels={
                    "nukelab.managed": "true",
                    "nukelab.batch.prep": str(snapshot.job_id),
                    "nukelab.job.fence": str(snapshot.fencing_token),
                },
                timeout_seconds=settings.batch_jobs_stop_timeout_seconds,
            )
        except ContainerDriverError as exc:
            code = _error_code(exc)
            if code == "batch_volume_prepare_unknown":
                return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
            if code == "batch_volume_prepare_failed":
                return await self._fail_terminal(snapshot, "volume_unavailable", _PROOF_CONTROL)
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        except Exception as exc:
            logger.warning(
                "Batch job volume preparation deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")

        return _Prepared(
            mounts=mounts,
            env=environment,
            limits=_bounded_limits(snapshot),
            secret_value=secret_value,
            input_mounts=input_mounts,
        )

    async def _prepare_toolchain(
        self,
        snapshot: JobStateSnapshot,
        identity: object,
        configuration: dict,
        environment: dict[str, str],
    ) -> tuple[dict, dict, str] | RuntimeStartResult | None:
        if not isinstance(identity, dict):
            return await self._fail_terminal(snapshot, "artifact_missing", _PROOF_ARTIFACT)
        image = identity.get("image") or identity.get("spawn_reference")
        if not isinstance(image, str):
            return await self._fail_terminal(snapshot, "artifact_missing", _PROOF_ARTIFACT)
        mounts = snapshot.revision_snapshot.get("toolchain_mounts")
        if not isinstance(mounts, list) or not mounts:
            configured = configuration.get("tool_mounts")
            mounts = configured if isinstance(configured, list) and configured else ["/opt/nuke"]
        if any(not isinstance(path, str) for path in mounts):
            return await self._fail_terminal(snapshot, "artifact_missing", _PROOF_ARTIFACT)
        try:
            cache_name = self.driver.immutable_toolchain_cache_name(identity, mounts)
        except ImmutableToolchainCacheError:
            return await self._fail_terminal(snapshot, "artifact_missing", _PROOF_ARTIFACT)
        try:
            manifest = await self.driver.prepare_immutable_toolchain_volume(
                image, cache_name, mounts
            )
        except ImmutableToolchainCacheError as exc:
            if exc.outcome_unknown:
                return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
            return await self._fail_terminal(snapshot, "artifact_missing", _PROOF_ARTIFACT)
        except Exception as exc:
            logger.warning(
                "Batch job toolchain preparation deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        manifest_mounts = manifest.get("mounts") if isinstance(manifest, dict) else None
        if isinstance(manifest_mounts, list) and manifest_mounts != mounts:
            return await self._fail_terminal(snapshot, "artifact_missing", _PROOF_ARTIFACT)
        target = mounts[0]
        return (
            {
                "Type": "volume",
                "Source": cache_name,
                "Target": target,
                "ReadOnly": True,
            },
            manifest if isinstance(manifest, dict) else {},
            image,
        )

    async def _apply_toolchain_environment(
        self,
        snapshot: JobStateSnapshot,
        toolchain_image: str,
        manifest: dict,
        environment: dict[str, str],
    ) -> None:
        try:
            image_env = await self.driver.get_image_env(toolchain_image)
            if not isinstance(image_env, dict):
                image_env = {}
        except Exception:
            image_env = {}
        prepend = manifest.get("env_prepend")
        if isinstance(prepend, dict):
            for key, value in prepend.items():
                if (
                    not isinstance(key, str)
                    or not _ENV_KEY_RE.fullmatch(key)
                    or key in _FIXED_ENV_KEYS
                    or key.startswith(_PLATFORM_ENV_PREFIXES)
                ):
                    continue
                if not isinstance(value, str):
                    continue
                existing = environment.get(key) or image_env.get(key)
                environment[key] = f"{value}:{existing}" if existing else value
        values = manifest.get("env")
        if isinstance(values, dict):
            for key, value in values.items():
                if (
                    not isinstance(key, str)
                    or not _ENV_KEY_RE.fullmatch(key)
                    or key in _FIXED_ENV_KEYS
                    or key.startswith(_PLATFORM_ENV_PREFIXES)
                ):
                    continue
                if not isinstance(value, str):
                    continue
                expanded = _expand_env_vars(value, {**image_env, **environment})
                environment.setdefault(key, expanded)

    async def _checkpoint_prepare(self, snapshot: JobStateSnapshot) -> _Checkpoint:
        now = utc_now()
        executor_id = current_executor_id()
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(snapshot.job_id)
            if job is None or job.fencing_token != snapshot.fencing_token:
                return _Checkpoint("noop")
            if job.state not in _ACTIVE_STATES or not job.reservation_active:
                return _Checkpoint("noop")
            if job.state == "cancelling" or job.stop_requested_at is not None:
                return _Checkpoint("cancelled", _snapshot(job, volume_name=snapshot.volume_name))
            if job.container_id or job.prepare_requested_at or job.create_requested_at:
                return _Checkpoint("existing", _snapshot(job, volume_name=snapshot.volume_name))
            job.prepare_requested_at = now
            job.executor_id = executor_id
            job.heartbeat_at = now
            job.updated_at = now
            return _Checkpoint("prepare", _snapshot(job, volume_name=snapshot.volume_name))

    async def _acknowledge_preparation(
        self, snapshot: JobStateSnapshot, *, owned: bool
    ) -> JobStateSnapshot | None:
        """Record that the helper create completed, independently of main create."""
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(snapshot.job_id)
            if (
                job is None
                or job.fencing_token != snapshot.fencing_token
                or job.executor_id != snapshot.executor_id
                or job.prepare_requested_at != snapshot.prepare_requested_at
                or job.create_requested_at is not None
                or job.prepare_requested_at is None
            ):
                return None
            if not job.reservation_active:
                return (
                    snapshot
                    if job.state in _TERMINAL_STATES and journal_matches(job, snapshot)
                    else None
                )
            if owned:
                if job.executor_id != current_executor_id():
                    return None
            elif not journal_matches(job, snapshot):
                return None
            job.prepared_at = job.prepared_at or utc_now()
            job.updated_at = utc_now()
            return _snapshot(job, volume_name=snapshot.volume_name)

    async def _checkpoint_pre_create(self, snapshot: JobStateSnapshot) -> _Checkpoint:
        """Journal the main create intent immediately before the daemon request."""
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(snapshot.job_id)
            if (
                job is None
                or job.fencing_token != snapshot.fencing_token
                or job.executor_id != current_executor_id()
                or not job.reservation_active
            ):
                return _Checkpoint("noop")
            if job.state == "cancelling" or job.stop_requested_at is not None:
                return _Checkpoint("cancelled", _snapshot(job, volume_name=snapshot.volume_name))
            if job.container_id is not None or job.create_requested_at is not None:
                return _Checkpoint("existing", _snapshot(job, volume_name=snapshot.volume_name))
            if job.prepared_at is None or job.state != "starting":
                return _Checkpoint("noop")
            job.create_requested_at = utc_now()
            job.updated_at = job.create_requested_at
            return _Checkpoint("create", _snapshot(job, volume_name=snapshot.volume_name))

    async def _cancel_claimed_before_create(self, snapshot: JobStateSnapshot) -> RuntimeStartResult:
        return await self._cancel_before_start(snapshot, witness=True)

    async def _checkpoint_start(self, snapshot: JobStateSnapshot) -> _Checkpoint:
        now = utc_now()
        executor_id = current_executor_id()
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(snapshot.job_id)
            if job is None or job.fencing_token != snapshot.fencing_token:
                return _Checkpoint("noop")
            if job.state not in _ACTIVE_STATES or not job.reservation_active:
                return _Checkpoint("noop")
            if job.state == "cancelling" or job.stop_requested_at is not None:
                return _Checkpoint("cancelled", _snapshot(job, volume_name=snapshot.volume_name))
            if job.start_requested_at is not None:
                return _Checkpoint("existing", _snapshot(job, volume_name=snapshot.volume_name))
            if not journal_matches(job, snapshot):
                return _Checkpoint("noop")
            job.start_requested_at = now
            job.executor_id = executor_id
            job.heartbeat_at = now
            job.updated_at = now
            return _Checkpoint("start", _snapshot(job, volume_name=snapshot.volume_name))

    async def _fail_secret_before_start(self, snapshot: JobStateSnapshot) -> RuntimeStartResult:
        """Remove the exact unstarted object, then journal secret_unavailable."""
        evidence = await self._resolve_created_object(snapshot, witness=True)
        if isinstance(evidence, RuntimeStartResult):
            return evidence
        if evidence.state != "absent":
            return await self.mark_recovery(snapshot, reason="secret_unavailable")
        proof = await self.build_release_proof(snapshot, evidence=evidence, witness=True)
        if proof is None:
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        result = await self.finalizer.finalize(
            snapshot.job_id,
            fencing_token=snapshot.fencing_token,
            state="failed",
            outcome_code="failed",
            reason_code="secret_unavailable",
            proof_class=_PROOF_CONTROL,
            executor_terminated=True,
            started_at=None,
            finished_at=utc_now(),
            log_state="unavailable",
            proof=proof,
        )
        return _finalized_result(snapshot, "failed", result)

    async def _deliver_secret(
        self,
        snapshot: JobStateSnapshot,
        container_id: str,
        plaintext: bytes | None,
    ) -> RuntimeStartResult | None:
        """Stage the pinned secret into a created container, once.

        Returns None when delivery is complete or no secret is pinned. A
        use row already staged/delivered is never re-staged (worker-crash
        adoption), so delivery is idempotent across executors.
        """
        await self._clean_session()
        use = await load_secret_use(self.db, snapshot.job_id)
        if use is None:
            await self._clean_session()
            return None
        if use.state in (USE_STAGED, USE_DELIVERED, "cleaned"):
            await self._clean_session()
            return None
        if use.state != USE_AUTHORIZED:
            await self._clean_session()
            return await self._fail_secret_before_start(snapshot)
        # Revalidate the pin at the delivery point in every path: prepare may
        # have finished long before (toolchain prep), and a revocation landing
        # in between must still fail before start.
        try:
            await validate_pinned_secret(
                self.db,
                job_id=snapshot.job_id,
                owner_id=snapshot.owner_id,
                template_id=_snapshot_template_id(snapshot),
            )
        except SecretPinUnavailable:
            await self._clean_session()
            return await self._fail_secret_before_start(snapshot)
        await self._clean_session()
        if plaintext is None:
            # Adopt/uncertain-create paths arrive without prepared plaintext:
            # decrypt the (just revalidated) pin at the delivery point.
            try:
                plaintext = await self._validate_secret_pin(snapshot)
            except SecretPinUnavailable:
                await self._clean_session()
                return await self._fail_secret_before_start(snapshot)
            await self._clean_session()
            if plaintext is None:
                return None
        try:
            async with self._heartbeat(snapshot):
                await self.driver.put_batch_secret(container_id, _secret_tar(plaintext))
        except Exception as exc:
            logger.warning(
                "Batch job secret delivery deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        # Mark staged (with the use-authorization audit) in one transaction.
        # put_archive already happened, so a marking failure retains the
        # reservation for recovery instead of starting an unmarked job; the
        # audit is transactional with the staged marking, not with the
        # external archive write itself.
        try:
            await self._clean_session()
            async with self.db.begin():
                await acquire_admission_lock(self.db)
                row = await self.db.scalar(
                    select(BatchJobSecretUse)
                    .where(BatchJobSecretUse.job_id == snapshot.job_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
                if row is None or row.state != USE_AUTHORIZED:
                    return None
                now = utc_now()
                row.state = USE_STAGED
                row.staged_at = now
                row.updated_at = now
                ActivityService(self.db).record(
                    action="workload_secret.delivered",
                    target_type="workload_secret",
                    target_id=str(row.secret_id),
                    actor_id=str(snapshot.owner_id),
                    details={"job_id": str(snapshot.job_id), "version": int(row.secret_version)},
                )
                await self.db.flush()
        except Exception as exc:
            logger.warning(
                "Batch job secret staging mark deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        return None

    async def _create_and_start(
        self, snapshot: JobStateSnapshot, prepared: _Prepared
    ) -> RuntimeStartResult:
        image = _runtime_image(snapshot)
        if image is None:
            return await self._fail_terminal(snapshot, "runtime_unverifiable", _PROOF_CONTROL)
        try:
            async with self._heartbeat(snapshot):
                container_id = await self.driver.create_batch_container(
                    name=snapshot.container_name or f"nukelab-job-{snapshot.job_id}",
                    image=image,
                    argv=list(snapshot.argv),
                    mounts=prepared.mounts,
                    labels={
                        "nukelab.managed": "true",
                        "nukelab.workload": "job",
                        "nukelab.job.id": str(snapshot.job_id),
                        "nukelab.job.fence": str(snapshot.fencing_token),
                    },
                    limits=prepared.limits,
                    env=prepared.env,
                    workdir="/work",
                    timeout_seconds=snapshot.max_runtime_seconds,
                    input_mounts=prepared.input_mounts,
                )
        except TimeoutError:
            return await self._resolve_uncertain_create(snapshot)
        except ContainerDriverError as exc:
            return await self._handle_create_error(snapshot, exc)
        except Exception as exc:
            logger.warning(
                "Batch job create outcome deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self._resolve_uncertain_create(snapshot)

        if not isinstance(container_id, str) or not container_id:
            return await self._resolve_uncertain_create(snapshot)
        try:
            persisted = await self.persist_container_id(snapshot, container_id)
        except Exception as exc:
            logger.warning(
                "Batch job container identity was not recorded",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        if persisted is None:
            return RuntimeStartResult(job_id=snapshot.job_id, action="noop", detail="fenced_out")
        if persisted.state == "cancelling" or persisted.stop_requested_at is not None:
            return await self.cancel_before_start(persisted)
        # Deliver after create, before the start checkpoint: put_archive
        # works on the created-not-started container.
        delivery = await self._deliver_secret(persisted, container_id, prepared.secret_value)
        if isinstance(delivery, RuntimeStartResult):
            return delivery
        checkpoint = await self._checkpoint_start(persisted)
        if checkpoint.action == "cancelled":
            return await self.cancel_before_start(checkpoint.snapshot or persisted)
        if checkpoint.action == "existing":
            return await self._observe_after_start(checkpoint.snapshot or persisted)
        if checkpoint.action != "start" or checkpoint.snapshot is None:
            return RuntimeStartResult(
                job_id=snapshot.job_id, action="noop", detail=checkpoint.action
            )
        return await self._start_container(checkpoint.snapshot, container_id)

    async def _handle_create_error(
        self, snapshot: JobStateSnapshot, error: ContainerDriverError
    ) -> RuntimeStartResult:
        status = _status(error)
        if status == 409:
            return await self._resolve_uncertain_create(snapshot)
        if _is_validation_error(error) or (status is not None and 400 <= status < 500):
            return await self._fail_terminal(
                snapshot,
                "runtime_unverifiable",
                _PROOF_CONTROL,
            )
        return await self._resolve_uncertain_create(snapshot)

    async def _resolve_uncertain_create(self, snapshot: JobStateSnapshot) -> RuntimeStartResult:
        lookup = await self.lookup_container(snapshot)
        if lookup.status == "found" and lookup.container_id is not None:
            persisted = await self.persist_container_id(snapshot, lookup.container_id)
            if persisted is None:
                return RuntimeStartResult(
                    job_id=snapshot.job_id, action="noop", detail="fenced_out"
                )
            if persisted.state == "cancelling" or persisted.stop_requested_at is not None:
                return await self.cancel_before_start(persisted)
            delivery = await self._deliver_secret(persisted, lookup.container_id, None)
            if isinstance(delivery, RuntimeStartResult):
                return delivery
            checkpoint = await self._checkpoint_start(persisted)
            if checkpoint.action == "cancelled":
                return await self.cancel_before_start(checkpoint.snapshot or persisted)
            if checkpoint.action == "existing":
                return await self._observe_after_start(checkpoint.snapshot or persisted)
            if checkpoint.action == "start" and checkpoint.snapshot is not None:
                return await self._start_container(checkpoint.snapshot, lookup.container_id)
        return await self.mark_recovery(snapshot, reason="runtime_unverifiable")

    async def persist_container_id(
        self,
        snapshot: JobStateSnapshot,
        container_id: str,
        *,
        touch_heartbeat: bool = True,
    ) -> JobStateSnapshot | None:
        now = utc_now()
        executor_id = current_executor_id()
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(snapshot.job_id)
            if job is None or job.fencing_token != snapshot.fencing_token:
                return None
            if job.state in _TERMINAL_STATES:
                return None
            if (
                not job.reservation_active
                or job.executor_id != snapshot.executor_id
                or job.create_requested_at != snapshot.create_requested_at
                or job.start_requested_at != snapshot.start_requested_at
                or (job.container_id is not None and job.container_id != container_id)
            ):
                return None
            job.container_id = container_id
            if touch_heartbeat and job.executor_id == executor_id:
                job.heartbeat_at = now
            job.updated_at = now
            return _snapshot(job, volume_name=snapshot.volume_name)

    async def _start_container(
        self, snapshot: JobStateSnapshot, container_id: str
    ) -> RuntimeStartResult:
        try:
            async with self._heartbeat(snapshot):
                await self.driver.start_container(container_id)
        except TimeoutError:
            return await self._resolve_uncertain_start(snapshot)
        except ContainerDriverError as exc:
            status = _status(exc)
            if status in (304, 409):
                return await self._resolve_uncertain_start(snapshot)
            if (
                status == 404
                or _is_validation_error(exc)
                or (status is not None and 400 <= status < 500)
            ):
                return await self._resolve_start_failure(snapshot, witness=True)
            return await self._resolve_uncertain_start(snapshot)
        except Exception as exc:
            logger.warning(
                "Batch job start outcome deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self._resolve_uncertain_start(snapshot)
        return await self._observe_after_start(snapshot)

    async def _resolve_start_failure(
        self, snapshot: JobStateSnapshot, *, witness: bool = False
    ) -> RuntimeStartResult:
        """Resolve a definitive start failure without ever starting twice.

        A created-but-unstarted exact object is removed first. If the daemon
        instead proves running/exited state, that same container is observed
        through the normal path. A confirmed absence journals a zero-usage
        start failure; ambiguity retains the reservation.
        """
        evidence = await self._resolve_created_object(snapshot, witness=witness)
        if isinstance(evidence, RuntimeStartResult):
            return evidence
        if evidence.state == "absent":
            return await self._finalize_failed_start(snapshot, evidence=evidence, witness=witness)
        if evidence.state == "present" and evidence.info is not None:
            status = container_status(evidence.info)
            if status == "running":
                return await self.persist_running(snapshot, evidence.info)
            if status == "exited":
                return await self.finalize_exit(snapshot, evidence.info)
        return await self.mark_recovery(snapshot, reason="runtime_unverifiable")

    async def _resolve_created_object(
        self, snapshot: JobStateSnapshot, *, witness: bool = False
    ) -> RuntimeEvidence | RuntimeStartResult:
        """Remove the exact unstarted object when the daemon proves it exists."""
        async with self._heartbeat(snapshot):
            evidence = await self.inspect_evidence(snapshot)
        if evidence.state != "present" or evidence.info is None:
            return evidence
        if container_status(evidence.info) != "created":
            return evidence
        if (
            evidence.helper != "absent"
            or _state(evidence.info).get("StartedAt") != "0001-01-01T00:00:00Z"
            or snapshot.started_at is not None
            or snapshot.start_observed_at is not None
            or (
                snapshot.start_requested_at is not None
                and not (witness and self._owns_claim(snapshot))
            )
            or (snapshot.state not in ("cancelling", "recovery_required") and not witness)
        ):
            return await self.mark_recovery(snapshot, reason=self.absence_reason(snapshot))
        container_id = evidence.container_id
        if container_id is None:
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        if snapshot.container_id != container_id:
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        try:
            await self.driver.delete_container(container_id, force=False)
        except Exception as exc:
            logger.warning(
                "Batch job created-container removal retained",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        async with self._heartbeat(snapshot):
            return replace(await self.inspect_evidence(snapshot), removed_unstarted=True)

    async def _resolve_uncertain_start(self, snapshot: JobStateSnapshot) -> RuntimeStartResult:
        lookup = await self.lookup_container(snapshot)
        if lookup.status == "missing":
            return await self._finalize_failed_start(snapshot)
        if lookup.status != "found" or lookup.info is None:
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        status = container_status(lookup.info)
        if status == "running":
            return await self.persist_running(snapshot, lookup.info)
        if status == "exited":
            return await self.finalize_exit(snapshot, lookup.info)
        return await self.mark_recovery(snapshot, reason="runtime_unverifiable")

    async def _observe_after_start(self, snapshot: JobStateSnapshot) -> RuntimeStartResult:
        lookup = await self.lookup_container(snapshot)
        if lookup.status == "missing":
            return await self._finalize_failed_start(snapshot)
        if lookup.status != "found" or lookup.info is None:
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        status = container_status(lookup.info)
        if status == "running":
            return await self.persist_running(snapshot, lookup.info)
        if status == "exited":
            return await self.finalize_exit(snapshot, lookup.info)
        return await self.mark_recovery(snapshot, reason="runtime_unverifiable")

    async def _observe_existing(self, snapshot: JobStateSnapshot) -> RuntimeStartResult:
        from app.services.batch_job_monitor import BatchJobMonitorService

        monitor = BatchJobMonitorService(
            self.db,
            self.driver,
            admission=self.admission,
            finalizer=self.finalizer,
        )
        observation = await monitor.observe_job(snapshot.job_id)
        return RuntimeStartResult(
            job_id=snapshot.job_id,
            action=observation.action,
            container_id=observation.container_id,
            detail=observation.detail,
        )

    async def cancel_before_start(self, snapshot: JobStateSnapshot) -> RuntimeStartResult:
        """Settle a cancellation without issuing a create or start."""
        async with self._heartbeat(snapshot):
            return await self._cancel_before_start(snapshot)

    async def resolve_unstarted(
        self, snapshot: JobStateSnapshot, *, cancelled: bool = False
    ) -> RuntimeStartResult:
        """Resolve a created-or-absent job that provably never ran.

        A cancellation disposition removes the exact created object and
        journals a zero-usage cancel. Otherwise the same evidence journals a
        zero-usage start failure. Running/exited state is observed through the
        same container path and ambiguity retains the reservation.
        """
        if cancelled or snapshot.state == "cancelling" or snapshot.stop_requested_at is not None:
            async with self._heartbeat(snapshot):
                return await self._cancel_before_start(snapshot)
        return await self._resolve_start_failure(snapshot)

    async def _cancel_before_start(
        self, snapshot: JobStateSnapshot, *, witness: bool = False
    ) -> RuntimeStartResult:
        evidence = await self.inspect_evidence(snapshot)
        if evidence.state == "absent":
            return await self._finalize_cancelled(snapshot, evidence=evidence, witness=witness)
        if evidence.state != "present" or evidence.info is None or evidence.container_id is None:
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        status = container_status(evidence.info)
        if status == "running":
            return await self.stop_and_finalize(snapshot, evidence.container_id, forced="cancel")
        if status == "exited":
            return await self.finalize_exit(snapshot, evidence.info, forced="cancel")
        if status != "created":
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        if snapshot.container_id is None:
            adopted = await self.persist_container_id(
                snapshot, evidence.container_id, touch_heartbeat=False
            )
            if adopted is None:
                return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
            snapshot = adopted
        removal = await self._resolve_created_object(snapshot)
        if isinstance(removal, RuntimeStartResult):
            return removal
        if not removal.removed_unstarted:
            return await self.mark_recovery(snapshot, reason=self.absence_reason(snapshot))
        return await self._finalize_cancelled(snapshot, evidence=removal)

    async def stop_and_finalize(
        self, snapshot: JobStateSnapshot, container_id: str, *, forced: str
    ) -> RuntimeStartResult:
        stop_applied = False
        try:
            async with self._heartbeat(snapshot):
                await self.driver.stop_container(
                    container_id, timeout=settings.batch_jobs_stop_timeout_seconds
                )
        except ContainerDriverError as exc:
            status = _status(exc)
            if status == 404:
                return await self.mark_recovery(snapshot, reason=self.absence_reason(snapshot))
            if status != 304:
                return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        except Exception as exc:
            logger.warning(
                "Batch job stop deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        else:
            stop_applied = True
        async with self._heartbeat(snapshot):
            evidence = await self.inspect_evidence(snapshot)
        if evidence.state == "absent":
            return await self.mark_recovery(snapshot, reason=self.absence_reason(snapshot))
        if evidence.state != "present" or evidence.info is None:
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        if container_status(evidence.info) == "running":
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        return await self.finalize_exit(
            snapshot, evidence.info, forced=forced, stop_applied=stop_applied
        )

    async def _finalize_cancelled(
        self,
        snapshot: JobStateSnapshot,
        *,
        evidence: RuntimeEvidence | None = None,
        witness: bool = False,
    ) -> RuntimeStartResult:
        now = utc_now()
        if evidence is None:
            evidence = await self.inspect_evidence(snapshot)
        proof = await self.build_release_proof(snapshot, evidence=evidence, witness=witness)
        if proof is None:
            return await self.mark_recovery(snapshot, reason=self.absence_reason(snapshot))
        result = await self.finalizer.finalize(
            snapshot.job_id,
            fencing_token=snapshot.fencing_token,
            state="cancelled",
            outcome_code="cancelled",
            reason_code="request_cancelled",
            proof_class=_PROOF_CONTROL,
            executor_terminated=True,
            started_at=snapshot.started_at,
            finished_at=now,
            log_state="unavailable",
            proof=proof,
        )
        return _finalized_result(snapshot, "cancelled", result)

    async def _finalize_failed_start(
        self,
        snapshot: JobStateSnapshot,
        *,
        evidence: RuntimeEvidence | None = None,
        witness: bool = False,
    ) -> RuntimeStartResult:
        """Journal a zero-usage start failure after absence is proved."""
        now = utc_now()
        if evidence is None:
            evidence = await self.inspect_evidence(snapshot)
        proof = await self.build_release_proof(snapshot, evidence=evidence, witness=witness)
        if proof is None:
            return await self.mark_recovery(snapshot, reason=self.absence_reason(snapshot))
        result = await self.finalizer.finalize(
            snapshot.job_id,
            fencing_token=snapshot.fencing_token,
            state="failed",
            outcome_code="failed",
            reason_code="runtime_unverifiable",
            proof_class=_PROOF_CONTROL,
            executor_terminated=True,
            started_at=None,
            finished_at=now,
            log_state="unavailable",
            proof=proof,
        )
        return _finalized_result(snapshot, "failed", result)

    async def finalize_exit(
        self,
        snapshot: JobStateSnapshot,
        info: dict,
        *,
        forced: str | None = None,
        stop_applied: bool = False,
    ) -> RuntimeStartResult:
        container_id = snapshot.container_id
        if container_id is None:
            container_id = await self._container_id_from_info(snapshot, info)
        if container_id is not None and snapshot.container_id is None:
            persisted = await self.persist_container_id(
                snapshot, container_id, touch_heartbeat=False
            )
            if persisted is None:
                return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
            snapshot = persisted
        evidence = await self.inspect_evidence(snapshot)
        proof = await self.build_release_proof(
            snapshot, kind="exited", evidence=evidence, stop_applied=stop_applied
        )
        if proof is None or evidence.info is None:
            return await self.mark_recovery(snapshot, reason=self.absence_reason(snapshot))
        logs = await self._capture_logs(container_id)
        state, outcome, reason, exit_code, started_at, finished_at = classify_exit(
            snapshot, evidence.info, forced=forced, stop_applied=stop_applied
        )
        result = await self.finalizer.finalize(
            snapshot.job_id,
            fencing_token=snapshot.fencing_token,
            state=state,
            outcome_code=outcome,
            reason_code=reason,
            proof_class=_PROOF_RUNTIME,
            exit_code=exit_code,
            executor_terminated=True,
            started_at=started_at,
            finished_at=finished_at,
            log_state=logs.state,
            log_text=logs.text,
            log_truncated=logs.truncated,
            log_size_bytes=logs.size_bytes,
            log_expires_at=logs.expires_at,
            proof=proof,
        )
        return _finalized_result(snapshot, outcome, result)

    async def _container_id_from_info(self, snapshot: JobStateSnapshot, info: dict) -> str | None:
        identifier = info.get("Id")
        if isinstance(identifier, str) and identifier:
            return identifier
        return snapshot.container_id

    async def _capture_logs(self, container_id: str | None) -> LogCapture:
        if not container_id:
            return LogCapture("unavailable", None, False, 0, None)
        try:
            logs = await self.driver.get_container_logs(container_id, tail=_LOG_TAIL_LINES)
        except Exception as exc:
            logger.warning(
                "Batch job log capture unavailable",
                extra={"error_class": type(exc).__name__},
            )
            return LogCapture("unavailable", None, False, 0, None)
        return capture_tail(logs)

    async def persist_running(self, snapshot: JobStateSnapshot, info: dict) -> RuntimeStartResult:
        observed_at = utc_now()
        fresh_window = max(1, int(settings.batch_jobs_heartbeat_stale_seconds) // 2)
        if (
            snapshot.state == "running"
            and snapshot.started_at is not None
            and snapshot.deadline_at is not None
            and snapshot.start_observed_at is not None
            and _fresh(
                snapshot.heartbeat_at,
                now=observed_at,
                stale_seconds=fresh_window,
            )
        ):
            # Avoid a global-lock write and a second load for a healthy row that
            # the monitor has already observed within the heartbeat window.
            return RuntimeStartResult(
                job_id=snapshot.job_id,
                action="running",
                container_id=snapshot.container_id,
                snapshot=snapshot,
            )
        state = _state(info)
        observed_started = _runtime_time(state.get("StartedAt")) or snapshot.started_at
        started_at = snapshot.started_at or observed_started or observed_at
        deadline_at = snapshot.deadline_at or (
            started_at + timedelta(seconds=int(snapshot.max_runtime_seconds))
        )
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            job = await self._locked_job(snapshot.job_id)
            if job is None or not journal_matches(job, snapshot):
                return RuntimeStartResult(job_id=snapshot.job_id, action="noop")
            if job.state not in _ACTIVE_STATES:
                return RuntimeStartResult(job_id=snapshot.job_id, action="noop")
            if job.state == "starting":
                job.state = "running"
            job.start_observed_at = job.start_observed_at or observed_at
            job.started_at = job.started_at or started_at
            job.deadline_at = job.deadline_at or deadline_at
            job.heartbeat_at = observed_at
            job.updated_at = observed_at
            secret_use = await self.db.scalar(
                select(BatchJobSecretUse)
                .where(BatchJobSecretUse.job_id == job.id)
                .execution_options(populate_existing=True)
            )
            if secret_use is not None and secret_use.state == USE_STAGED:
                secret_use.state = USE_DELIVERED
                secret_use.updated_at = observed_at
            updated = _snapshot(job, volume_name=snapshot.volume_name)
        if updated.stop_requested_at is not None or updated.state == "cancelling":
            if updated.container_id:
                return await self.stop_and_finalize(updated, updated.container_id, forced="cancel")
            return await self.mark_recovery(updated, reason="runtime_unverifiable")
        return RuntimeStartResult(
            job_id=snapshot.job_id,
            action="running",
            container_id=updated.container_id,
            snapshot=updated,
        )

    async def _container_info(self, identifier: str) -> tuple[dict | None, str]:
        """Return (info, found|absent|unavailable) with strict 404 semantics."""
        try:
            info = await self.driver.get_container_info(identifier)
        except ContainerDriverError as exc:
            return None, "absent" if _status(exc) == 404 else "unavailable"
        except Exception:
            return None, "unavailable"
        return info, "found"

    async def lookup_container(
        self, snapshot: JobStateSnapshot, *, healthy_poll: bool = False
    ) -> ContainerLookup:
        """Resolve the exact recorded identity without treating errors as absence."""
        recorded_id = snapshot.container_id
        if recorded_id is not None:
            info, status = await self._container_info(recorded_id)
            if status == "unavailable":
                return ContainerLookup("unavailable")
            if status == "found" and info is not None:
                if validate_job_container(snapshot, info) is not None or info.get("Id") not in (
                    None,
                    recorded_id,
                ):
                    return ContainerLookup("mismatch", container_id=recorded_id, info=info)
                if (
                    healthy_poll
                    and snapshot.state == "running"
                    and snapshot.stop_requested_at is None
                    and snapshot.start_observed_at is not None
                    and container_status(info) == "running"
                    and info.get("Id") == recorded_id
                    and info.get("Name") in (snapshot.container_name, f"/{snapshot.container_name}")
                    and snapshot.container_name
                    and snapshot.runtime_identity.get("local_id")
                ):
                    return ContainerLookup("found", container_id=recorded_id, info=info)
                if snapshot.container_name:
                    named_id, named_status = await self._named_container_id(snapshot.container_name)
                    if named_status == "unavailable":
                        return ContainerLookup("unavailable")
                    if named_id is not None and named_id != recorded_id:
                        return ContainerLookup("mismatch", container_id=recorded_id, info=info)
                return ContainerLookup("found", container_id=recorded_id, info=info)

        if snapshot.container_name:
            info, status = await self._container_info(snapshot.container_name)
            if status == "unavailable":
                return ContainerLookup("unavailable")
            if status == "found" and info is not None:
                identifier = info.get("Id")
                if (
                    validate_job_container(snapshot, info) is not None
                    or not isinstance(identifier, str)
                    or not identifier
                    or (recorded_id is not None and identifier != recorded_id)
                ):
                    return ContainerLookup("mismatch", container_id=identifier, info=info)
                return ContainerLookup("found", container_id=identifier, info=info)
        return ContainerLookup("missing")

    async def _named_container_id(self, name: str) -> tuple[str | None, str]:
        try:
            found = await self.driver.get_container_by_name(name)
        except Exception:
            return None, "unavailable"
        if found is not None:
            return found, "found"
        # ``get_container_by_name`` is best-effort and swallows daemon errors.
        # A strict inspect of the deterministic name distinguishes true absence
        # from an unavailable daemon, which must never authorize a release.
        info, status = await self._container_info(name)
        if status == "unavailable":
            return None, "unavailable"
        if status == "found" and info is not None:
            identifier = info.get("Id")
            return (identifier if isinstance(identifier, str) and identifier else name), "found"
        return None, "absent"

    def _owns_claim(self, snapshot: JobStateSnapshot) -> bool:
        return snapshot.executor_id is not None and snapshot.executor_id == current_executor_id()

    @staticmethod
    def absence_reason(snapshot: JobStateSnapshot) -> str:
        if snapshot.billing_mode == "paid" and (snapshot.start_requested_at or snapshot.started_at):
            return "settlement_evidence_untrusted"
        return "runtime_unverifiable"

    async def _lookup_helper(self, snapshot: JobStateSnapshot) -> ContainerLookup:
        name = f"nukelab-job-prep-{snapshot.job_id}"
        info, lookup = await self._container_info(name)
        if lookup == "unavailable":
            return ContainerLookup("unavailable")
        try:
            labelled = await self.driver.list_containers(
                filters={"label": [f"nukelab.batch.prep={snapshot.job_id}"]}, all=True
            )
        except Exception:
            return ContainerLookup("unavailable")
        if lookup == "absent":
            return ContainerLookup("mismatch" if labelled else "missing")
        if not isinstance(info, dict):
            return ContainerLookup("unavailable")
        helper_id = info.get("Id")
        if any(entry.get("Id") != helper_id for entry in labelled):
            return ContainerLookup("mismatch")
        mounts = info.get("Mounts")
        mounts_work = (
            isinstance(mounts, list)
            and len(mounts) == 1
            and isinstance(mounts[0], dict)
            and mounts[0].get("Type") == "volume"
            and mounts[0].get("Name") == snapshot.volume_name
            and mounts[0].get("Destination") == "/work"
            and mounts[0].get("RW") is True
        )
        labels = _labels(info)
        if (
            not isinstance(helper_id, str)
            or not helper_id
            or info.get("Name") not in (name, f"/{name}")
            or labels.get("nukelab.managed") != "true"
            or labels.get("nukelab.batch.prep") != str(snapshot.job_id)
            or labels.get("nukelab.job.fence") != str(snapshot.fencing_token)
            or not snapshot.volume_name
            or not snapshot.runtime_identity.get("local_id")
            or info.get("Image") != snapshot.runtime_identity["local_id"]
            or not mounts_work
        ):
            return ContainerLookup("mismatch")
        return ContainerLookup("found", container_id=helper_id, info=info)

    async def helper_state(self, snapshot: JobStateSnapshot) -> str:
        helper = await self._lookup_helper(snapshot)
        return {"missing": "absent", "found": "present"}.get(helper.status, "unknown")

    async def recover_preparation_helper(self, snapshot: JobStateSnapshot) -> JobStateSnapshot:
        """Resolve an exact helper once its original executor is proved stopped."""
        if (
            snapshot.prepare_requested_at is None
            or snapshot.create_requested_at is not None
            or await executor_liveness(self.db, snapshot, driver=self.driver) != "stopped"
        ):
            return snapshot
        helper = await self._lookup_helper(snapshot)
        if helper.status != "found" or helper.info is None or helper.container_id is None:
            return snapshot
        status = container_status(helper.info)
        if status not in ("created", "running", "exited"):
            return snapshot
        # An exact helper proves the only create request for that phase resolved.
        # Record that fact before removal so a second recovery can retry safely.
        acknowledged = await self._acknowledge_preparation(snapshot, owned=False)
        if acknowledged is None:
            return snapshot
        try:
            async with asyncio.timeout(2 * settings.batch_jobs_stop_timeout_seconds + 5):
                if status == "running":
                    try:
                        await self.driver.stop_container(
                            helper.container_id, timeout=settings.batch_jobs_stop_timeout_seconds
                        )
                    except ContainerDriverError as exc:
                        if _status(exc) != 304:
                            raise
                await self.driver.delete_container(helper.container_id, force=False)
        except Exception as exc:
            logger.warning(
                "Batch job preparation helper retained",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
        return acknowledged

    async def inspect_evidence(self, snapshot: JobStateSnapshot) -> RuntimeEvidence:
        """Gather read-only daemon evidence for one exact job runtime."""
        observed_at = utc_now()
        lookup = await self.lookup_container(snapshot)
        helper = await self.helper_state(snapshot)
        if lookup.status == "unavailable" or helper == "unknown":
            return RuntimeEvidence("unavailable", helper=helper, observed_at=observed_at)
        if lookup.status == "mismatch":
            return RuntimeEvidence(
                "conflict", container_id=lookup.container_id, helper=helper, observed_at=observed_at
            )
        if lookup.status == "found":
            return RuntimeEvidence(
                "present", lookup.container_id, lookup.info, helper, observed_at=observed_at
            )
        try:
            labelled = await self.driver.list_containers(
                filters={"label": [f"nukelab.job.id={snapshot.job_id}"]}, all=True
            )
        except Exception:
            return RuntimeEvidence("unavailable", helper=helper, observed_at=observed_at)
        state = "conflict" if labelled else "absent"
        return RuntimeEvidence(state, helper=helper, observed_at=observed_at)

    async def build_release_proof(
        self,
        snapshot: JobStateSnapshot,
        *,
        kind: str | None = None,
        evidence: RuntimeEvidence | None = None,
        exit_code: int | None = None,
        finished_at: datetime | None = None,
        stop_applied: bool = False,
        witness: bool = False,
        liveness: str | None = None,
    ) -> JobReleaseProof | None:
        """Apply the same proof rules to monitor, executor, and admin evidence."""
        observed_at = utc_now()
        if evidence is None:
            evidence = await self.inspect_evidence(snapshot)
        if evidence.helper != "absent":
            return None
        container_id = snapshot.container_id
        expected_finished_at = finished_at
        expected_kind = kind
        disposition = JobExecutionEvidence(ExecutionDisposition.PROVED_UNSTARTED)
        claim_owned = witness and self._owns_claim(snapshot)
        if kind == "exited":
            if evidence.state != "present" or evidence.info is None:
                return None
            if evidence.container_id != container_id or container_id is None:
                return None
            if container_status(evidence.info) != "exited":
                return None
            state = _state(evidence.info)
            actual_exit = state.get("ExitCode")
            finished_at = _runtime_time(state.get("FinishedAt"))
            started_at = _runtime_time(state.get("StartedAt"))
            if type(actual_exit) is not int or finished_at is None:
                return None
            if exit_code is not None and actual_exit != exit_code:
                return None
            if expected_finished_at is not None and finished_at != expected_finished_at:
                return None
            exit_code = actual_exit
            if started_at is None or finished_at < started_at:
                disposition = JobExecutionEvidence(ExecutionDisposition.UNKNOWN)
            else:
                disposition = JobExecutionEvidence(
                    ExecutionDisposition.OBSERVED_START, started_at, finished_at
                )
        elif evidence.state != "absent":
            return None
        elif evidence.removed_unstarted and container_id is not None:
            kind = "removed"
            stop_applied = True
        elif snapshot.started_at or snapshot.start_requested_at or container_id:
            # A disappeared object after any possible start has no trustworthy
            # execution bounds. Even a dead executor cannot resolve that gap.
            return None
        elif snapshot.create_requested_at is not None:
            if not claim_owned:
                return None
            # The exact executor can attest to the definitive synchronous
            # rejection of its own create, and checked the helper is gone.
            kind = "absent"
        elif snapshot.prepare_requested_at is not None:
            # An acknowledged preparation and dead process prove no pending
            # create. A local witness has not yet issued a main create.
            if not claim_owned:
                if snapshot.prepared_at is None:
                    return None
                if not snapshot.stop_requested_at and snapshot.state != "cancelling":
                    if liveness is None:
                        liveness = await executor_liveness(self.db, snapshot, driver=self.driver)
                    if liveness != "stopped":
                        return None
            kind = "absent"
        else:
            kind = "no_runtime"
        if expected_kind is not None and expected_kind != kind:
            return None
        return JobReleaseProof(
            kind=kind,
            observed_at=evidence.observed_at or observed_at,
            container_id=container_id,
            create_requested_at=snapshot.create_requested_at,
            start_requested_at=snapshot.start_requested_at,
            executor_id=snapshot.executor_id,
            heartbeat_at=snapshot.heartbeat_at,
            stop_requested_at=snapshot.stop_requested_at,
            helper_absent=True,
            liveness="stopped",
            exit_code=exit_code,
            finished_at=finished_at,
            stop_applied=stop_applied,
            claim_owned=claim_owned,
            state=snapshot.state,
            fencing_token=snapshot.fencing_token,
            prepare_requested_at=snapshot.prepare_requested_at,
            prepared_at=snapshot.prepared_at,
            started_at=snapshot.started_at,
            start_observed_at=snapshot.start_observed_at,
            state_changed_at=snapshot.state_changed_at,
            container_name=snapshot.container_name,
            volume_id=snapshot.volume_id,
            volume_fencing_token=snapshot.volume_fencing_token,
            volume_operation_id=snapshot.volume_operation_id,
            deadline_at=snapshot.deadline_at,
            execution_evidence=disposition,
        )

    async def mark_recovery(self, snapshot: JobStateSnapshot, *, reason: str) -> RuntimeStartResult:
        changed = False
        try:
            await self._clean_session()
            async with self.db.begin():
                await acquire_admission_lock(self.db)
                job = await self._locked_job(snapshot.job_id)
                if job is not None and job.reservation_active and journal_matches(job, snapshot):
                    if job.state != "recovery_required" or job.reason_code != reason:
                        now = utc_now()
                        job.state = "recovery_required"
                        job.reason_code = reason
                        job.state_changed_at = now
                        job.updated_at = now
                        changed = True
        except Exception as exc:
            logger.warning(
                "Batch job recovery handoff deferred",
                extra={"job_id": str(snapshot.job_id), "error_class": type(exc).__name__},
            )
        if changed:
            # Post-commit system webhook, best-effort (see emit helper).
            try:
                from app.services.system_webhook_service import (
                    EVENT_JOB_RECOVERY_REQUIRED,
                    emit_system_webhook,
                )

                safe_reason = (
                    reason
                    if isinstance(reason, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,99}\Z", reason)
                    else "recovery_required"
                )
                await emit_system_webhook(
                    self.db,
                    EVENT_JOB_RECOVERY_REQUIRED,
                    {
                        "job_id": str(snapshot.job_id),
                        "state": "recovery_required",
                        "outcome_code": safe_reason,
                    },
                )
            except Exception as exc:
                logger.warning(
                    "Batch job recovery webhook deferred",
                    extra={
                        "job_id": str(snapshot.job_id),
                        "error_class": type(exc).__name__,
                    },
                )
        return RuntimeStartResult(
            job_id=snapshot.job_id,
            action="recovery_required",
            container_id=snapshot.container_id,
            detail=reason,
        )

    async def _fail_terminal(
        self,
        snapshot: JobStateSnapshot,
        reason: str,
        proof_class: str,
    ) -> RuntimeStartResult:
        """Journal a control-plane failure only after proving no runtime exists."""
        now = utc_now()
        evidence = await self.inspect_evidence(snapshot)
        proof = await self.build_release_proof(snapshot, evidence=evidence, witness=True)
        if proof is None:
            return await self.mark_recovery(snapshot, reason="runtime_unverifiable")
        result = await self.finalizer.finalize(
            snapshot.job_id,
            fencing_token=snapshot.fencing_token,
            state="failed",
            outcome_code="failed",
            reason_code=reason,
            proof_class=proof_class,
            executor_terminated=True,
            started_at=snapshot.started_at,
            finished_at=now,
            log_state="unavailable",
            proof=proof,
        )
        return _finalized_result(snapshot, "failed", result)

    async def _locked_job(self, job_id: uuid.UUID) -> BatchJob | None:
        return await self.db.scalar(
            select(BatchJob)
            .where(BatchJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )


def _runtime_image(snapshot: JobStateSnapshot) -> str | None:
    for key in ("image", "spawn_reference"):
        value = snapshot.runtime_identity.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _snapshot_input_volumes(job: BatchJob) -> tuple[dict, ...]:
    """Frozen input entries (with daemon names) for the runtime snapshot."""
    raw = getattr(job, "input_volumes", None)
    if not isinstance(raw, list) or not raw:
        return ()
    try:
        parsed = parse_input_volumes(raw, output_volume_id=job.volume_id)
    except ValueError:
        return ()
    frozen_by_id: dict[uuid.UUID, dict] = {}
    for entry in raw:
        if isinstance(entry, dict) and isinstance(entry.get("volume_id"), str):
            try:
                frozen_by_id[uuid.UUID(entry["volume_id"])] = entry
            except ValueError:
                continue
    resolved: list[dict] = []
    for entry in parsed:
        frozen = frozen_by_id.get(entry["volume_id"]) or {}
        resolved.append(
            {
                "volume_id": entry["volume_id"],
                "mount_path": entry["mount_path"],
                "name": frozen.get("name"),
                "display_name": frozen.get("display_name"),
                "visibility": frozen.get("visibility"),
            }
        )
    return tuple(resolved)


def _snapshot(job: BatchJob, *, volume_name: str | None) -> JobStateSnapshot:
    return JobStateSnapshot(
        job_id=job.id,
        owner_id=job.user_id,
        name=job.name,
        state=job.state,
        reason_code=job.reason_code,
        argv=tuple(str(value) for value in (job.argv or [])),
        max_runtime_seconds=int(job.max_runtime_seconds),
        revision_snapshot=copy.deepcopy(job.revision_snapshot)
        if isinstance(job.revision_snapshot, dict)
        else {},
        plan_snapshot=copy.deepcopy(job.plan_snapshot)
        if isinstance(job.plan_snapshot, dict)
        else {},
        volume_snapshot=copy.deepcopy(job.volume_snapshot)
        if isinstance(job.volume_snapshot, dict)
        else {},
        volume_name=volume_name,
        runtime_identity=copy.deepcopy(job.runtime_identity)
        if isinstance(job.runtime_identity, dict)
        else {},
        reserved_cpu=job.reserved_cpu,
        reserved_memory_mib=job.reserved_memory_mib,
        reserved_disk_mib=job.reserved_disk_mib,
        container_id=job.container_id,
        container_name=job.container_name,
        fencing_token=job.fencing_token,
        volume_fencing_token=job.volume_fencing_token,
        volume_operation_id=job.volume_operation_id,
        volume_id=job.volume_id,
        reservation_active=bool(job.reservation_active),
        create_requested_at=job.create_requested_at,
        start_requested_at=job.start_requested_at,
        start_observed_at=job.start_observed_at,
        started_at=job.started_at,
        deadline_at=job.deadline_at,
        stop_requested_at=job.stop_requested_at,
        heartbeat_at=job.heartbeat_at,
        executor_id=job.executor_id,
        finished_at=job.finished_at,
        exit_code=job.exit_code,
        cleanup_state=job.cleanup_state,
        cleanup_attempts=int(job.cleanup_attempts or 0),
        log_expires_at=job.log_expires_at,
        prepare_requested_at=job.prepare_requested_at,
        prepared_at=job.prepared_at,
        state_changed_at=job.state_changed_at,
        billing_mode=job.billing_mode,
        reserved_gpu=getattr(job, "reserved_gpu", None),
        reserved_gpu_devices=tuple(
            entry
            for entry in (getattr(job, "reserved_gpu_devices", None) or [])
            if isinstance(entry, str)
        )
        if isinstance(getattr(job, "reserved_gpu_devices", None), list)
        else (),
        input_volumes=_snapshot_input_volumes(job),
    )


def classify_exit(
    snapshot: JobStateSnapshot,
    info: dict,
    *,
    forced: str | None,
    stop_applied: bool = False,
) -> tuple[str, str, str | None, int | None, datetime | None, datetime]:
    """Classify one observed container exit from daemon evidence.

    Expiry requires the actual daemon finish timestamp plus a positively
    applied deadline stop. Exit codes 124/137 and the observation time alone
    never establish expiry. A natural exit that finished before a deadline or
    cancellation action retains its own result. OOM always takes precedence.
    """
    state = _state(info)
    now = utc_now()
    exit_code = state.get("ExitCode")
    if type(exit_code) is not int:
        exit_code = None
    oom_killed = bool(state.get("OOMKilled"))
    started_at = _runtime_time(state.get("StartedAt")) or snapshot.started_at
    actual_finished = _runtime_time(state.get("FinishedAt"))
    finished_at = actual_finished or now

    if oom_killed:
        return "failed", "failed", "oom_killed", exit_code, started_at, finished_at

    if forced is not None and stop_applied:
        cutoff = snapshot.deadline_at if forced == "deadline" else snapshot.stop_requested_at
        if cutoff is None:
            if forced == "deadline":
                return (
                    "timed_out",
                    "timed_out",
                    "job_deadline_exceeded",
                    exit_code,
                    started_at,
                    finished_at,
                )
            return (
                "cancelled",
                "cancelled",
                "request_cancelled",
                exit_code,
                started_at,
                finished_at,
            )
        if actual_finished is None or actual_finished > cutoff:
            if forced == "deadline":
                return (
                    "timed_out",
                    "timed_out",
                    "job_deadline_exceeded",
                    exit_code,
                    started_at,
                    finished_at,
                )
            return (
                "cancelled",
                "cancelled",
                "request_cancelled",
                exit_code,
                started_at,
                finished_at,
            )

    if exit_code == 0:
        return "succeeded", "succeeded", None, exit_code, started_at, finished_at
    if exit_code is not None:
        deadline = snapshot.deadline_at
        if deadline is None and started_at is not None:
            deadline = started_at + timedelta(seconds=snapshot.max_runtime_seconds)
        if exit_code in (124, 137) and (
            actual_finished is None or deadline is None or actual_finished >= deadline
        ):
            return "failed", "failed", "runtime_unverifiable", exit_code, started_at, finished_at
        return "failed", "failed", "nonzero_exit", exit_code, started_at, finished_at
    return "failed", "runtime_unverifiable", "runtime_unverifiable", None, started_at, finished_at


def _finalized_result(snapshot: JobStateSnapshot, outcome: str, result) -> RuntimeStartResult:
    if result.executor_unconfirmed:
        return RuntimeStartResult(
            job_id=snapshot.job_id,
            action="recovery_required",
            container_id=snapshot.container_id,
            detail="executor_unconfirmed",
        )
    if result.error is not None:
        return RuntimeStartResult(
            job_id=snapshot.job_id,
            action="recovery_required"
            if result.error in ("proof_rejected", "proof_stale", "settlement_evidence_untrusted")
            else "noop",
            container_id=snapshot.container_id,
            detail=result.error,
        )
    return RuntimeStartResult(
        job_id=snapshot.job_id,
        action=outcome,
        container_id=snapshot.container_id,
    )


__all__ = [
    "BatchJobRuntimeService",
    "ContainerLookup",
    "JobStateSnapshot",
    "LogCapture",
    "RuntimeEvidence",
    "RuntimeStartResult",
    "capture_tail",
    "classify_exit",
    "container_status",
    "executor_liveness",
    "sanitize_environment",
    "validate_job_container",
]
