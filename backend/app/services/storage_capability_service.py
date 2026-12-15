# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Read-only storage enforcement capability for the batch-job pilot.

The configured per-volume size limit is only a real enforcement boundary when
the host filesystem applies it in the kernel (XFS project quota for the volume
storage path). This module answers that question without mutating storage and
without exposing host paths to API clients.
"""

from __future__ import annotations

import asyncio
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import datetime

from app.config import settings
from app.container.driver import ContainerDriverError
from app.core.logging import get_logger
from app.services.xfs_quota_service import xfs_quota_service

logger = get_logger(__name__)
_PROBE_LIMIT = 4
_probe_slots = threading.BoundedSemaphore(_PROBE_LIMIT)
_probe_executor = ThreadPoolExecutor(max_workers=_PROBE_LIMIT, thread_name_prefix="xfs-quota")


@dataclass(frozen=True, slots=True)
class StorageLimitCapability:
    """One probe result plus the operator's enforcement policy."""

    enforced: bool
    required: bool
    reason_code: str | None = None


@dataclass(frozen=True, slots=True)
class SelectedVolumeStorageInput:
    """Detached admission inputs that can be used after the DB read transaction."""

    id: uuid.UUID
    name: str
    max_size_bytes: int | None
    size_bytes: int
    updated_at: datetime | None


@dataclass(frozen=True, slots=True)
class SelectedVolumeStorageProof:
    """Capacity accounting and exact-volume kernel proof for one volume.

    The snapshot fields (identity, declared cap, known usage, plan limit) are
    compared again under the admission lock before taking the ``job_writer``
    guard. Native quota checks run before the lock; a volume or policy change
    invalidates this proof instead of being accepted against stale evidence.

    Optional enforcement (the default) keeps the pilot's legacy behavior: a
    volume with no declared cap is accounted at its known usage, matching the
    interactive launch byte semantics, and is allowed without a project quota.
    Required enforcement refuses that case because no positive hard limit can
    be proven for the exact volume mounted at ``/work``.
    """

    volume_id: uuid.UUID
    volume_name: str
    plan_limit_bytes: int
    declared_limit_bytes: int | None
    known_usage_bytes: int
    capacity_bytes: int
    capacity_ok: bool
    required: bool
    enforced: bool
    reason_code: str | None
    volume_updated_at: datetime | None = None
    project_id: int | None = None
    hard_limit_bytes: int | None = None
    mountpoint: str | None = None
    backing_device: str | None = None

    @property
    def ready(self) -> bool:
        """Whether capacity fits and required kernel proof has been obtained."""
        return self.capacity_ok and (self.enforced or not self.required)

    def matches(self, volume, *, plan_limit_bytes: int) -> bool:
        """Return whether the selected volume and policy still match the proof."""
        return (
            self.volume_id == volume.id
            and self.volume_name == volume.name
            and self.declared_limit_bytes == volume.max_size_bytes
            and self.known_usage_bytes == int(volume.size_bytes or 0)
            and self.plan_limit_bytes == int(plan_limit_bytes)
            and self.required == bool(settings.batch_jobs_require_storage_enforcement)
            and (
                not self.enforced
                or (
                    settings.xfs_quota_enabled
                    and self.volume_updated_at == getattr(volume, "updated_at", None)
                )
            )
        )


class StorageCapabilityService:
    """Probe kernel enforcement truthfully; never advertise an unenforced limit."""

    @staticmethod
    def plan_storage_bytes(plan) -> int:
        """Parse a plan disk limit with interactive-launch byte semantics."""
        from app.services.volume_service import parse_size_bytes

        return parse_size_bytes(str(plan.disk_limit))

    @staticmethod
    def selected_volume_input(volume) -> SelectedVolumeStorageInput:
        return SelectedVolumeStorageInput(
            id=volume.id,
            name=volume.name,
            max_size_bytes=volume.max_size_bytes,
            size_bytes=int(volume.size_bytes or 0),
            updated_at=getattr(volume, "updated_at", None),
        )

    @classmethod
    async def probe_selected_volume_async(
        cls, volume: SelectedVolumeStorageInput, *, plan_limit_bytes: int, driver
    ) -> SelectedVolumeStorageProof:
        """Run only required native checks, with bounded work across task loops."""
        snapshot = cls.probe_selected_volume(
            volume, plan_limit_bytes=plan_limit_bytes, probe_native=False
        )
        if not snapshot.required or snapshot.reason_code is not None:
            return snapshot
        slots = _probe_slots
        if not slots.acquire(blocking=False):
            return replace(snapshot, reason_code="storage_probe_busy")

        # Release the slot on early I/O failure or cancellation. Once submitted,
        # the future owns the slot until all native commands have returned.
        submitted = False
        try:
            try:
                async with asyncio.timeout(5):
                    daemon_volume = await driver.get_volume(volume.name)
            except (ContainerDriverError, TimeoutError):
                return replace(snapshot, reason_code="volume_mount_unverified")
            future = _probe_executor.submit(cls._probe_selected_native, snapshot, daemon_volume)
            submitted = True
            future.add_done_callback(lambda _future: slots.release())
            return await asyncio.shield(asyncio.wrap_future(future))
        finally:
            if not submitted:
                slots.release()

    @staticmethod
    def probe() -> StorageLimitCapability:
        """Read-only capability check for the configured volume storage path."""
        required = bool(settings.batch_jobs_require_storage_enforcement)
        try:
            result = xfs_quota_service.probe_configured_storage()
        except Exception as exc:
            # A broken probe is not evidence of enforcement. Fail closed with a
            # stable reason instead of turning a capabilities read into a 500.
            logger.warning(
                "Storage enforcement probe failed",
                extra={"error_class": type(exc).__name__},
            )
            return StorageLimitCapability(
                enforced=False,
                required=required,
                reason_code="storage_probe_failed",
            )
        return StorageLimitCapability(
            enforced=result.available,
            required=required,
            reason_code=None if result.available else result.reason,
        )

    @staticmethod
    def probe_selected_volume(
        volume,
        *,
        plan_limit_bytes: int,
        probe_native: bool = True,
        daemon_volume: dict | None = None,
    ) -> SelectedVolumeStorageProof:
        """Validate a selected volume's cap/usage and prove its exact quota.

        This performs native quota queries, so callers must invoke it outside
        the admission lock. Under the lock, re-read the volume and use
        :meth:`SelectedVolumeStorageProof.matches` before taking the writer
        guard. Derived capacity follows interactive launch semantics: a missing
        declared cap falls back to known usage, and persisted usage above the
        plan is rejected even when the declared cap fits.
        """
        required = bool(settings.batch_jobs_require_storage_enforcement)
        declared = volume.max_size_bytes
        usage = int(volume.size_bytes or 0)
        plan = int(plan_limit_bytes)

        def proof(
            *,
            capacity_bytes: int = 0,
            capacity_ok: bool,
            enforced: bool = False,
            reason_code: str | None = None,
            project_id: int | None = None,
            hard_limit_bytes: int | None = None,
            mountpoint: str | None = None,
            backing_device: str | None = None,
        ) -> SelectedVolumeStorageProof:
            return SelectedVolumeStorageProof(
                volume_id=volume.id,
                volume_name=volume.name,
                volume_updated_at=getattr(volume, "updated_at", None),
                plan_limit_bytes=plan,
                declared_limit_bytes=declared,
                known_usage_bytes=usage,
                capacity_bytes=capacity_bytes,
                capacity_ok=capacity_ok,
                required=required,
                enforced=enforced,
                reason_code=reason_code,
                project_id=project_id,
                hard_limit_bytes=hard_limit_bytes,
                mountpoint=mountpoint,
                backing_device=backing_device,
            )

        if plan <= 0 or usage < 0 or (declared is not None and declared < 0):
            return proof(capacity_ok=False, reason_code="volume_capacity_exceeded")

        if declared is None:
            if usage > plan:
                return proof(capacity_ok=False, reason_code="volume_capacity_exceeded")
            if required:
                return proof(capacity_ok=True, reason_code="volume_cap_missing")
            # Legacy optional-mode volume: count known usage once, no proof.
            return proof(capacity_bytes=usage, capacity_ok=True)

        if usage > plan or declared > plan:
            return proof(capacity_ok=False, reason_code="volume_capacity_exceeded")
        capacity = max(usage, declared)

        snapshot = proof(capacity_bytes=capacity, capacity_ok=True)
        if required and probe_native:
            return StorageCapabilityService._probe_selected_native(snapshot, daemon_volume)
        return snapshot

    @staticmethod
    def _probe_selected_native(
        snapshot: SelectedVolumeStorageProof, daemon_volume: dict | None
    ) -> SelectedVolumeStorageProof:
        try:
            quota = xfs_quota_service.probe_volume_quota(
                snapshot.volume_name,
                volume_id=snapshot.volume_id,
                daemon_volume=daemon_volume,
                expected_limit_bytes=snapshot.declared_limit_bytes,
            )
        except Exception as exc:
            logger.warning(
                "Selected volume storage probe failed",
                extra={"error_class": type(exc).__name__},
            )
            return replace(snapshot, reason_code="storage_probe_failed")

        return replace(
            snapshot,
            enforced=quota.enforced,
            reason_code=None if quota.enforced else quota.reason,
            project_id=quota.project_id,
            hard_limit_bytes=quota.hard_limit_bytes,
            mountpoint=quota.mountpoint,
            backing_device=quota.device,
        )


__all__ = [
    "SelectedVolumeStorageInput",
    "SelectedVolumeStorageProof",
    "StorageCapabilityService",
    "StorageLimitCapability",
]
