# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Exclusive GPU device allocator.

When ``settings.gpu_devices`` lists CDI device names, each unit of a plan's
gpu_limit exclusively reserves one physical device for a server or a batch
job for its lifetime. Allocation rows are guarded by a UNIQUE(device)
constraint so concurrent spawns/admissions cannot reserve the same device
twice. When the pool is empty the allocator is disabled and GPU workloads
share ``settings.gpu_cdi_device`` (legacy behavior).
"""

import logging
import uuid
from datetime import timedelta

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.models.gpu_allocation import GpuAllocation
from app.models.server import Server

logger = logging.getLogger(__name__)

# Rows younger than this are never reaped: a create-flow allocation commits
# before its Server row exists (the spawn takes seconds), so reconcile must
# not treat fresh rows as orphans and double-book the device.
_RECONCILE_GRACE = timedelta(minutes=15)

# Job states that keep their reserved devices. ``queued`` never holds devices
# (allocation happens in the admission transaction that moves the job to
# ``starting``); terminal jobs release only through the fenced finalizer.
_JOB_KEEP_STATES = ("starting", "running", "cancelling", "recovery_required")


class GpuAllocatorService:
    """Exclusive GPU device pool business logic"""

    def __init__(self, db: AsyncSession):
        self.db = db

    def pool(self) -> list[str]:
        """Configured CDI device names."""
        return settings.gpu_device_list

    def enabled(self) -> bool:
        """The allocator is active only when a device pool is configured."""
        return len(self.pool()) > 0

    async def allocated_devices(self) -> set[str]:
        """Devices currently reserved by any server or job."""
        result = await self.db.execute(select(GpuAllocation.device))
        return set(result.scalars().all())

    async def available(self) -> list[str]:
        """Pool devices not currently reserved, in pool order."""
        allocated = await self.allocated_devices()
        return [device for device in self.pool() if device not in allocated]

    async def _allocate(
        self, owner: dict, count: int, *, commit: bool, label: str
    ) -> list[str] | None:
        if count <= 0 or not self.enabled():
            return []

        devices = (await self.available())[:count]
        if len(devices) < count:
            logger.warning(
                "GPU pool exhausted: %s requested %d device(s), only %d available",
                label,
                count,
                len(devices),
            )
            return None

        # Flush caller reservations outside the savepoint error handler so a
        # caller's unrelated integrity failure is never mistaken for a GPU race.
        await self.db.flush()
        try:
            async with self.db.begin_nested():
                for device in devices:
                    self.db.add(GpuAllocation(device=device, **owner))
                await self.db.flush()
        except IntegrityError:
            # Only the allocation savepoint rolls back. Admission's transaction
            # and advisory lock remain intact for a capacity-wait response.
            logger.warning("GPU allocation race lost for %s", label)
            return None
        if commit:
            await self.db.commit()

        logger.info("Allocated GPU devices %s to %s", devices, label)
        return devices

    async def allocate(
        self, server_id: str, count: int, *, commit: bool = True
    ) -> list[str] | None:
        """Reserve the first ``count`` available devices for a server.

        Returns the allocated device list, [] for count <= 0 or when the
        allocator is disabled, or None when the pool is exhausted or a
        concurrent allocation won the race for the same device. commit=False
        retains the caller's transaction; a unique race rolls back a savepoint
        only, including when using the compatibility commit=True default.
        """
        return await self._allocate(
            {"server_id": uuid.UUID(server_id)}, count, commit=commit, label=f"server {server_id}"
        )

    async def allocate_for_job(
        self, job_id: str, count: int, *, commit: bool = True
    ) -> list[str] | None:
        """Reserve the first ``count`` available devices for a batch job.

        Same contract as :meth:`allocate`, owned by ``job_id`` instead of a
        server. Admission calls this with commit=False inside its lock so the
        allocation, the starting reservation and the reserved_gpu journal
        commit together before any runtime I/O.
        """
        return await self._allocate(
            {"job_id": uuid.UUID(job_id)}, count, commit=commit, label=f"job {job_id}"
        )

    async def devices_for(self, server_id: str) -> list[str]:
        """Devices currently reserved for a server."""
        result = await self.db.execute(
            select(GpuAllocation.device).where(GpuAllocation.server_id == uuid.UUID(server_id))
        )
        return list(result.scalars().all())

    async def devices_for_job(self, job_id: str) -> list[str]:
        """Devices currently reserved for a batch job."""
        result = await self.db.execute(
            select(GpuAllocation.device).where(GpuAllocation.job_id == uuid.UUID(job_id))
        )
        return list(result.scalars().all())

    async def _release(self, owner_column, owner_id: str, *, commit: bool, label: str) -> None:
        result = await self.db.execute(
            delete(GpuAllocation).where(owner_column == uuid.UUID(owner_id))
        )
        if commit:
            await self.db.commit()
        else:
            await self.db.flush()
        if result.rowcount:
            logger.info("Released %d GPU device(s) from %s", result.rowcount, label)

    async def release(self, server_id: str, *, commit: bool = True) -> None:
        """Release a server's devices idempotently; commit=False only flushes."""
        await self._release(
            GpuAllocation.server_id, server_id, commit=commit, label=f"server {server_id}"
        )

    async def release_for_job(self, job_id: str, *, commit: bool = True) -> None:
        """Release a job's devices idempotently; commit=False only flushes.

        Terminal paths call this inside the fenced finalization transaction
        (after executor-termination proof) or admission-failure transactions,
        never while a job is still in a reservation-active state.
        """
        await self._release(GpuAllocation.job_id, job_id, commit=commit, label=f"job {job_id}")

    async def reconcile(self, *, commit: bool = True) -> None:
        """Drop allocation rows whose owner no longer needs them.

        Safety net for crashed releases: removes rows older than
        _RECONCILE_GRACE whose server is gone, is not
        running/starting/stopping/paused (paused servers retain their GPU
        devices), or has allocated_gpu == 0; or whose job is gone, is
        terminal/queued, or has no reserved GPU. Job rows in
        starting/running/cancelling/recovery_required keep their devices
        until the fenced terminal release proves the executor gone. Fresh
        rows are kept so in-flight spawns/admissions are not reaped
        mid-create. commit=False flushes cleanup without committing the
        caller's transaction; ordinary admission does not invoke cleanup.
        """
        result = await self.db.execute(
            select(GpuAllocation).execution_options(populate_existing=True)
        )
        rows = result.scalars().all()
        if not rows:
            return

        cutoff = utc_now() - _RECONCILE_GRACE
        candidates = [row for row in rows if row.created_at and row.created_at < cutoff]
        if not candidates:
            return

        stale_ids: list[uuid.UUID] = []

        server_ids = {row.server_id for row in candidates if row.server_id is not None}
        servers: dict[uuid.UUID, tuple] = {}
        if server_ids:
            result = await self.db.execute(
                select(Server.id, Server.status, Server.allocated_gpu).where(
                    Server.id.in_(server_ids)
                )
            )
            servers = {row.id: row for row in result.all()}

        job_ids = {row.job_id for row in candidates if row.job_id is not None}
        jobs: dict[uuid.UUID, tuple] = {}
        if job_ids:
            result = await self.db.execute(
                select(BatchJob.id, BatchJob.state, BatchJob.reserved_gpu).where(
                    BatchJob.id.in_(job_ids)
                )
            )
            jobs = {row.id: row for row in result.all()}

        for row in candidates:
            if row.job_id is not None:
                job = jobs.get(row.job_id)
                if job is None or job.state not in _JOB_KEEP_STATES or not job.reserved_gpu:
                    stale_ids.append(row.id)
            elif row.server_id is not None:
                server = servers.get(row.server_id)
                if (
                    server is None
                    or server.status not in ("running", "starting", "stopping", "paused")
                    or not server.allocated_gpu
                ):
                    stale_ids.append(row.id)
            else:  # defensive: the CHECK constraint forbids ownerless rows
                stale_ids.append(row.id)
        if stale_ids:
            await self.db.execute(delete(GpuAllocation).where(GpuAllocation.id.in_(stale_ids)))
            if commit:
                await self.db.commit()
            else:
                await self.db.flush()
            logger.info("Reconciled %d stale GPU allocation(s)", len(stale_ids))
