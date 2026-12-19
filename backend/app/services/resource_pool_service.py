# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Global resource pool service for tracking platform-wide resource availability.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import Integer, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import ACTIVE_JOB_STATES, BatchJob
from app.models.server import RESERVED_SERVER_STATES, Server
from app.models.server_plan import ServerPlan
from app.models.server_queue import ServerQueue

_RESERVED_JOB_STATES = tuple(state for state in ACTIVE_JOB_STATES if state != "queued")

# Upper bound on pending rows replayed by one ETA simulation. Enqueue already
# caps pending rows (``queue_max_pending_total``, default 500); this bound only
# guards legacy/unbounded tables pathologically.
QUEUE_SIMULATION_LIMIT = 1000


@dataclass(frozen=True)
class QueueFitEstimate:
    """One pending entry's simulated fit outcome (see ``simulate_queue``)."""

    eta_seconds: int | None
    blocking_reason: str
    ahead_count: int | None
    position: int | None = None


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def queue_aging_bonus(requested_at: datetime | None, *, now: datetime | None = None) -> int:
    """Bounded aging bonus for one entry at ``now``; zero when aging is off."""
    if not settings.queue_aging_enabled or requested_at is None:
        return 0
    wait_seconds = (_naive_utc(now or utc_now()) - _naive_utc(requested_at)).total_seconds()
    if wait_seconds <= 0:
        return 0
    intervals = int(wait_seconds // (60 * settings.queue_aging_interval_minutes))
    return min(settings.queue_aging_max_bonus, intervals * settings.queue_aging_bonus_per_interval)


def queue_effective_priority(
    priority: int | None, requested_at: datetime | None, *, now: datetime | None = None
) -> int:
    """Stored priority plus the capped aging bonus computed at read/scan time."""
    return (priority or 0) + queue_aging_bonus(requested_at, now=now)


def queue_effective_priority_expression(scan_now: datetime | None = None):
    """SQL form of :func:`queue_effective_priority` for dispatch/position scans.

    With aging disabled this is exactly ``coalesce(priority, 0)``, preserving
    the historical FIFO-within-priority ordering.
    """
    priority = func.coalesce(ServerQueue.priority, 0)
    if not settings.queue_aging_enabled:
        return priority
    now = _naive_utc(scan_now or utc_now())
    wait_intervals = func.floor(
        func.extract("epoch", now - ServerQueue.requested_at)
        / (60.0 * settings.queue_aging_interval_minutes)
    )
    bonus = func.least(
        settings.queue_aging_max_bonus,
        func.greatest(0, wait_intervals) * settings.queue_aging_bonus_per_interval,
    ).cast(Integer)
    return priority + case((ServerQueue.requested_at.is_(None), 0), else_=bonus)


class ResourcePoolService:
    """Track configured allocatable budgets, including starting reservations."""

    # Platform-wide resource limits
    TOTAL_CPU = 34.0
    TOTAL_MEMORY_MB = 68 * 1024  # 68GB in MB
    TOTAL_DISK_MB = 2000 * 1024  # 2TB in MB (generous)

    def __init__(self, db: AsyncSession):
        self.db = db
        self.TOTAL_CPU = settings.resource_pool_cpu
        self.TOTAL_MEMORY_MB = settings.resource_pool_memory_mib
        self.TOTAL_DISK_MB = settings.resource_pool_disk_mib

    async def get_available_resources(self) -> dict[str, Any]:
        """Get currently available resources"""
        allocated = await self._get_allocated_resources()

        return {
            "cpu": {
                "total": self.TOTAL_CPU,
                "allocated": allocated["cpu"],
                "available": max(0, self.TOTAL_CPU - allocated["cpu"]),
            },
            "memory_mb": {
                "total": self.TOTAL_MEMORY_MB,
                "allocated": allocated["memory_mb"],
                "available": max(0, self.TOTAL_MEMORY_MB - allocated["memory_mb"]),
            },
            "disk_mb": {
                "total": self.TOTAL_DISK_MB,
                "allocated": allocated["disk_mb"],
                "available": max(0, self.TOTAL_DISK_MB - allocated["disk_mb"]),
            },
        }

    async def _get_allocated_resources(self) -> dict[str, float]:
        """Get resources allocated by reserved servers.

        Paused servers still reserve host CPU/memory/disk: pausing freezes
        billing, not the reservation, so they must keep counting here.
        """
        result = await self.db.execute(
            select(Server).where(Server.status.in_(RESERVED_SERVER_STATES))
        )
        servers = result.scalars().all()

        total_cpu = sum(s.allocated_cpu for s in servers)
        total_memory_mb = sum(self._parse_memory(s.allocated_memory) for s in servers)
        total_disk_mb = sum(self._parse_memory(s.allocated_disk) for s in servers)

        # Active job reservations share the same host budget. Queued jobs hold
        # no capacity, and each reserved row contributes exactly once.
        jobs = (
            await self.db.execute(
                select(
                    BatchJob.reserved_cpu,
                    BatchJob.reserved_memory_mib,
                    BatchJob.reserved_disk_mib,
                ).where(
                    BatchJob.reservation_active.is_(True),
                    BatchJob.state.in_(_RESERVED_JOB_STATES),
                )
            )
        ).all()
        total_cpu += sum(float(job.reserved_cpu or 0) for job in jobs)
        total_memory_mb += sum(int(job.reserved_memory_mib or 0) for job in jobs)
        total_disk_mb += sum(int(job.reserved_disk_mib or 0) for job in jobs)

        return {
            "cpu": total_cpu,
            "memory_mb": total_memory_mb,
            "disk_mb": total_disk_mb,
        }

    @staticmethod
    def _fits_available(
        available_cpu: float,
        available_memory_mb: float,
        available_disk_mb: float,
        cpu: float,
        memory_mb: float,
        disk_mb: float,
    ) -> bool:
        """The single fit predicate shared by admission checks and ETA simulation."""
        return (
            available_cpu >= cpu
            and available_memory_mb >= memory_mb
            and available_disk_mb >= disk_mb
        )

    async def can_fit(self, plan_id: str) -> bool:
        """Check if a plan can fit in the current resource pool"""
        result = await self.db.execute(
            select(ServerPlan).where(ServerPlan.id == uuid.UUID(plan_id))
        )
        plan = result.scalar_one_or_none()

        if not plan:
            return False

        available = await self.get_available_resources()

        return self._fits_available(
            available["cpu"]["available"],
            available["memory_mb"]["available"],
            available["disk_mb"]["available"],
            plan.cpu_limit,
            self._parse_memory(plan.memory_limit),
            self._parse_memory(plan.disk_limit),
        )

    async def can_fit_resources(self, cpu: float, memory: str, disk: str) -> bool:
        """Check if specific resources can fit"""
        available = await self.get_available_resources()

        return self._fits_available(
            available["cpu"]["available"],
            available["memory_mb"]["available"],
            available["disk_mb"]["available"],
            cpu,
            self._parse_memory(memory),
            self._parse_memory(disk),
        )

    @staticmethod
    def _parse_memory(mem_str: str) -> int:
        """Parse memory string to MB"""
        if not mem_str:
            return 0

        mem_str = str(mem_str).lower().strip()

        if mem_str.endswith("g") or mem_str.endswith("gb"):
            return int(float(mem_str.rstrip("gb").rstrip("g")) * 1024)
        elif mem_str.endswith("m") or mem_str.endswith("mb"):
            return int(float(mem_str.rstrip("mb").rstrip("m")))
        elif mem_str.endswith("t") or mem_str.endswith("tb"):
            return int(float(mem_str.rstrip("tb").rstrip("t")) * 1024 * 1024)
        else:
            return int(float(mem_str))

    # Aging helpers re-exported on the service for callers that already hold a
    # pool instance; the module functions above are the implementation.
    queue_aging_bonus = staticmethod(queue_aging_bonus)
    queue_effective_priority = staticmethod(queue_effective_priority)

    async def get_queue_position(self, queue_entry_id: str) -> int | None:
        """One-based effective-priority order; missing/terminal rows have none."""
        entry_id = uuid.UUID(queue_entry_id)
        result = await self.db.execute(
            select(ServerQueue.id)
            .where(ServerQueue.status == "pending")
            .order_by(
                queue_effective_priority_expression().desc(),
                ServerQueue.requested_at.asc().nulls_last(),
                ServerQueue.id.asc(),
            )
        )
        for position, candidate_id in enumerate(result.scalars().all(), start=1):
            if candidate_id == entry_id:
                return position
        return None

    def _entry_resources(self, entry: ServerQueue) -> tuple[float, int, int, int] | None:
        """Requested (cpu, memory_mib, disk_mib, gpu), or None when unavailable.

        Column values win; the immutable plan snapshot is the fallback for
        legacy rows. Any missing/unparseable input makes the entry's fit
        unknown rather than silently zero-sized.
        """
        snapshot = entry.plan_snapshot if isinstance(entry.plan_snapshot, dict) else {}
        cpu = entry.requested_cpu if entry.requested_cpu is not None else snapshot.get("cpu")
        memory = (
            entry.requested_memory
            if entry.requested_memory not in (None, "")
            else snapshot.get("memory")
        )
        disk = (
            entry.requested_disk if entry.requested_disk not in (None, "") else snapshot.get("disk")
        )
        gpu = entry.requested_gpu
        if gpu is None:
            gpu = snapshot.get("gpu_count", 0)
        if cpu is None or memory in (None, "") or disk in (None, ""):
            return None
        try:
            return (
                float(cpu),
                self._parse_memory(str(memory)),
                self._parse_memory(str(disk)),
                int(gpu or 0),
            )
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _entry_volume_ids(entry: ServerQueue) -> set[uuid.UUID]:
        payload = entry.request_payload if isinstance(entry.request_payload, dict) else {}
        mounts = payload.get("volume_mounts")
        ids: set[uuid.UUID] = set()
        if not isinstance(mounts, list):
            return ids
        for mount in mounts:
            if not isinstance(mount, dict):
                continue
            raw = mount.get("volume_id")
            if not raw:
                continue
            try:
                ids.add(uuid.UUID(str(raw)))
            except ValueError:
                continue
        return ids

    async def simulate_queue(
        self, *, now: datetime | None = None, limit: int = QUEUE_SIMULATION_LIMIT
    ) -> dict[uuid.UUID, QueueFitEstimate]:
        """Replay first-fit dispatch over pending entries and estimate each fit.

        Semantics (deliberately narrow — no historical duration modelling):

        * Entries are replayed in effective-priority order (stored priority
          plus the optional capped aging bonus, then ``requested_at``, then id),
          ignoring the dispatch scan's rotating cursor. The cursor only
          rotates which batch is scanned first; within a wave, dispatch is
          first-fit in priority order, which is what is simulated here.
        * The starting pool is what ``get_available_resources`` reports now
          (running/starting/stopping/paused servers and reserved batch jobs already
          subtracted), plus free exclusive-GPU devices when a GPU pool is
          configured. Legacy shared-GPU mode (no pool, GPU enabled) imposes
          no exclusive GPU constraint.
        * An entry that fits the simulated remaining pool — and is not
          volume-busy (an active volume guard on a requested volume, or a
          last-dispatch ``volume_busy`` reason) — consumes its resources for
          later entries and counts towards their ``ahead_count``. Blocked or
          unknown entries consume nothing and do not count as ahead, matching
          first-fit skipping.
        * ``eta_seconds`` is ``0`` only for entries that fit in this wave.
          Anything else is ``None`` (unknown) with a ``blocking_reason`` of
          ``capacity``, ``gpu``, ``volume_busy`` (in dispatch check order), or
          ``unknown`` when the entry's requested resources are unavailable.
          Running servers finishing is *not* modelled, so a blocked entry
          never gets a guessed wait time.
        """
        scan_now = _naive_utc(now or utc_now())
        entries = (
            await self.db.scalars(
                select(ServerQueue)
                .where(ServerQueue.status == "pending")
                .order_by(
                    queue_effective_priority_expression(scan_now).desc(),
                    ServerQueue.requested_at.asc().nulls_last(),
                    ServerQueue.id.asc(),
                )
                .limit(limit)
            )
        ).all()
        if not entries:
            return {}

        try:
            available = await self.get_available_resources()
        except Exception:
            return {
                entry.id: QueueFitEstimate(None, "unknown", None, index)
                for index, entry in enumerate(entries, start=1)
            }
        remaining_cpu = float(available["cpu"]["available"])
        remaining_memory = float(available["memory_mb"]["available"])
        remaining_disk = float(available["disk_mb"]["available"])

        from app.services.gpu_allocator import GpuAllocatorService

        allocator = GpuAllocatorService(self.db)
        gpu_pool = allocator.pool()
        gpu_remaining: int | None = None
        if gpu_pool:
            try:
                gpu_remaining = len(await allocator.available())
            except Exception:
                return {
                    entry.id: QueueFitEstimate(None, "unknown", None, index)
                    for index, entry in enumerate(entries, start=1)
                }

        busy_volume_ids: set[uuid.UUID] = set()
        wanted_volume_ids: set[uuid.UUID] = set()
        for entry in entries:
            wanted_volume_ids.update(self._entry_volume_ids(entry))
        if wanted_volume_ids:
            try:
                from app.models.volume_operation import VolumeOperation
                from app.services.volume_operation_service import ACTIVE_STATES

                busy_volume_ids = set(
                    (
                        await self.db.scalars(
                            select(VolumeOperation.volume_id).where(
                                VolumeOperation.volume_id.in_(wanted_volume_ids),
                                VolumeOperation.state.in_(ACTIVE_STATES),
                            )
                        )
                    ).all()
                )
            except Exception:
                return {
                    entry.id: QueueFitEstimate(None, "unknown", None, index)
                    for index, entry in enumerate(entries, start=1)
                }

        estimates: dict[uuid.UUID, QueueFitEstimate] = {}
        fitting_ahead = 0
        for index, entry in enumerate(entries, start=1):
            resources = self._entry_resources(entry)
            if resources is None:
                estimates[entry.id] = QueueFitEstimate(None, "unknown", fitting_ahead, index)
                continue
            cpu, memory_mb, disk_mb, gpu_count = resources
            capacity_fits = self._fits_available(
                remaining_cpu, remaining_memory, remaining_disk, cpu, memory_mb, disk_mb
            )
            gpu_blocked = gpu_count > 0 and (
                (gpu_remaining is not None and gpu_remaining < gpu_count)
                or (not gpu_pool and not settings.gpu_enabled)
            )
            volume_busy = entry.reason_code == "volume_busy" or bool(
                self._entry_volume_ids(entry) & busy_volume_ids
            )
            if capacity_fits and not gpu_blocked and not volume_busy:
                estimates[entry.id] = QueueFitEstimate(0, "none", fitting_ahead, index)
                remaining_cpu -= cpu
                remaining_memory -= memory_mb
                remaining_disk -= disk_mb
                if gpu_remaining is not None:
                    gpu_remaining -= gpu_count
                fitting_ahead += 1
                continue
            # Dispatch checks capacity, then GPU, then volume guards.
            if not capacity_fits:
                blocking = "capacity"
            elif gpu_blocked:
                blocking = "gpu"
            else:
                blocking = "volume_busy"
            estimates[entry.id] = QueueFitEstimate(None, blocking, fitting_ahead, index)
        return estimates
