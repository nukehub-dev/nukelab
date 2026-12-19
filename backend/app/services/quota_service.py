# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Resource quota service for business logic.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.batch_job import ACTIVE_JOB_STATES, BatchJob
from app.models.resource_quota import ResourceQuota
from app.models.server import RESERVED_SERVER_STATES, Server
from app.models.server_plan import ServerPlan
from app.models.volume import Volume

_RESERVED_JOB_STATES = tuple(state for state in ACTIVE_JOB_STATES if state != "queued")


class QuotaService:
    """Resource quota business logic"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def _persist(self, quota: ResourceQuota, *, commit: bool) -> None:
        if commit:
            await self.db.commit()
            await self.db.refresh(quota)
        else:
            await self.db.flush()

    async def get_default_limits(self) -> dict[str, float | int | str]:
        """Return system-wide default quota limits."""
        from app.services.setting_service import SettingService

        service = SettingService(self.db)
        return await service.get_quota_defaults()

    async def get_user_quota(self, user_id: str) -> ResourceQuota | None:
        """Get quota for a user"""
        result = await self.db.execute(
            select(ResourceQuota)
            .where(ResourceQuota.user_id == uuid.UUID(user_id))
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def get_or_create_user_quota(self, user_id: str, *, commit: bool = True) -> ResourceQuota:
        """Get/create quota; commit=False leaves its flushed row caller-owned."""
        quota = await self.get_user_quota(user_id)
        if not quota:
            defaults = await self.get_default_limits()
            quota = ResourceQuota(
                user_id=uuid.UUID(user_id),
                max_cpu_total=defaults["max_cpu_total"],
                max_memory_total=defaults["max_memory_total"],
                max_disk_total=defaults["max_disk_total"],
                max_gpu_total=defaults["max_gpu_total"],
                max_servers_total=defaults["max_servers_total"],
            )
            self.db.add(quota)
            await self._persist(quota, commit=commit)
        return quota

    async def get_role_quota(self, role: str) -> ResourceQuota | None:
        """Get quota for a role"""
        result = await self.db.execute(select(ResourceQuota).where(ResourceQuota.role == role))
        return result.scalar_one_or_none()

    async def list_quotas(
        self, search: str | None = None, page: int = 1, limit: int = 50
    ) -> dict[str, Any]:
        """List all users with their quota limits (admin view)"""
        from sqlalchemy import func

        from app.models.user import User

        # Build base query: all active users left joined with their quotas
        query = (
            select(User, ResourceQuota)
            .outerjoin(ResourceQuota, User.id == ResourceQuota.user_id)
            .where(User.is_active.is_(True))
        )

        # Apply search filter
        if search:
            search_lower = f"%{search.lower()}%"
            query = query.where(
                func.lower(User.username).like(search_lower)
                | func.lower(User.email).like(search_lower)
                | func.lower(func.coalesce(User.first_name, "")).like(search_lower)
                | func.lower(func.coalesce(User.last_name, "")).like(search_lower)
            )

        # Count total
        count_query = select(func.count()).select_from(query.subquery())
        total_result = await self.db.execute(count_query)
        total = total_result.scalar()

        # Pagination
        query = query.order_by(User.created_at.desc())
        query = query.offset((page - 1) * limit).limit(limit)

        result = await self.db.execute(query)
        rows = result.all()

        items = []
        default_limits = await self.get_default_limits()

        for user, quota in rows:
            limits = quota.to_dict()["limits"] if quota else default_limits
            usage = (
                quota.to_dict()["usage"]
                if quota
                else dict.fromkeys(["cpu", "memory_mb", "disk_mb", "gpu", "servers"], 0)
            )
            items.append(
                {
                    "user_id": str(user.id),
                    "username": user.username,
                    "display_name": user.display_name,
                    "email": user.email,
                    "role": user.role,
                    "limits": limits,
                    "usage": usage,
                    "quota_id": str(quota.id) if quota else None,
                }
            )

        return {
            "items": items,
            "total": total,
            "page": page,
            "limit": limit,
            "pages": (total + limit - 1) // limit,
        }

    async def update_user_quota(
        self,
        user_id: str,
        max_cpu_total: float | None = None,
        max_memory_total: str | None = None,
        max_disk_total: str | None = None,
        max_gpu_total: int | None = None,
        max_servers_total: int | None = None,
    ) -> ResourceQuota:
        """Update user's quota limits"""

        quota = await self.get_or_create_user_quota(user_id)

        if max_cpu_total is not None:
            quota.max_cpu_total = max_cpu_total
        if max_memory_total is not None:
            quota.max_memory_total = max_memory_total
        if max_disk_total is not None:
            quota.max_disk_total = max_disk_total
        if max_gpu_total is not None:
            quota.max_gpu_total = max_gpu_total
        if max_servers_total is not None:
            quota.max_servers_total = max_servers_total

        quota.updated_at = datetime.now(UTC).replace(tzinfo=None)
        await self.db.commit()
        await self.db.refresh(quota)

        return quota

    async def recalculate_usage(
        self, user_id: str, exclude_server_id: str | None = None, *, commit: bool = True
    ) -> ResourceQuota:
        """Recalculate usage from persisted active servers and volume reservations.

        commit=False flushes without committing and skips GPU orphan cleanup.
        Admission callers hold the shared lock until their reservations commit.
        """

        # Keep exclusive GPU allocations truthful on quota reads: drop rows
        # whose server stopped, vanished, or no longer needs a GPU.
        from app.services.gpu_allocator import GpuAllocatorService

        allocator = GpuAllocatorService(self.db)
        # Admission must not reap GPU reservations or commit its caller's lock.
        # Leave reconciliation to ordinary reads/background maintenance.
        if commit and allocator.enabled():
            await allocator.reconcile()

        quota = await self.get_or_create_user_quota(user_id, commit=commit)

        # Get all active servers for user. Paused servers count as active
        # usage: pausing freezes compute billing but retains the reservation.
        conditions = [
            Server.user_id == uuid.UUID(user_id),
            Server.status.in_(RESERVED_SERVER_STATES),
        ]
        if exclude_server_id:
            conditions.append(Server.id != uuid.UUID(exclude_server_id))

        result = await self.db.execute(
            select(Server).where(and_(*conditions)).execution_options(populate_existing=True)
        )
        servers = result.scalars().all()

        # Disk usage is a persistent reservation: the sum of the user's volume
        # size limits, independent of server state. Plan disk allocations are
        # per-server capacity (enforced via volume mount checks), not user
        # quota, so they are deliberately not counted here.
        result = await self.db.execute(
            select(Volume)
            .where(Volume.owner_id == uuid.UUID(user_id))
            .execution_options(populate_existing=True)
        )
        volumes = result.scalars().all()
        total_disk_mb = sum((v.max_size_bytes or 0) // (1024 * 1024) for v in volumes)

        # Calculate totals
        total_cpu = sum(s.allocated_cpu for s in servers)
        total_memory_mb = sum(self._parse_memory(s.allocated_memory) for s in servers)
        total_gpu = sum(s.allocated_gpu for s in servers)
        total_servers = len(servers)

        # Active job reservations consume the same owner CPU/memory budget and
        # one active slot each. Job disk is deliberately excluded: the selected
        # private volume's max_size_bytes is already counted above, so adding
        # the plan disk reservation would charge the same storage twice.
        jobs = (
            await self.db.execute(
                select(
                    BatchJob.reserved_cpu,
                    BatchJob.reserved_memory_mib,
                    BatchJob.reserved_gpu,
                ).where(
                    BatchJob.user_id == uuid.UUID(user_id),
                    BatchJob.reservation_active.is_(True),
                    BatchJob.state.in_(_RESERVED_JOB_STATES),
                )
            )
        ).all()
        total_cpu += sum(float(job.reserved_cpu or 0) for job in jobs)
        total_memory_mb += sum(int(job.reserved_memory_mib or 0) for job in jobs)
        # Reserved job GPUs consume the same per-user GPU quota as servers;
        # check_spawn_allowed's user-quota GPU check below then covers jobs
        # exactly like launches (physical pool scarcity stays admission's
        # explicit allocator check, so it can wait as gpu_wait).
        total_gpu += sum(int(job.reserved_gpu or 0) for job in jobs)
        total_servers += len(jobs)

        quota.usage_cpu = total_cpu
        quota.usage_memory_mb = total_memory_mb
        quota.usage_disk_mb = total_disk_mb
        quota.usage_gpu = total_gpu
        quota.usage_servers = total_servers
        quota.updated_at = datetime.now(UTC).replace(tzinfo=None)

        await self._persist(quota, commit=commit)

        return quota

    def _parse_memory(self, mem_str: str) -> int:
        """Parse memory string to MB"""
        if not mem_str:
            return 0

        mem_str = str(mem_str).lower().strip()

        if mem_str.endswith("g"):
            return int(float(mem_str[:-1]) * 1024)
        elif mem_str.endswith("gb"):
            return int(float(mem_str[:-2]) * 1024)
        elif mem_str.endswith("m"):
            return int(float(mem_str[:-1]))
        elif mem_str.endswith("mb"):
            return int(float(mem_str[:-2]))
        elif mem_str.endswith("t"):
            return int(float(mem_str[:-1]) * 1024 * 1024)
        elif mem_str.endswith("tb"):
            return int(float(mem_str[:-2]) * 1024 * 1024)
        else:
            return int(float(mem_str))

    def _format_memory(self, mem_mb: int) -> str:
        """Format MB to human-readable string"""
        if mem_mb >= 1024 * 1024:
            return f"{mem_mb / (1024 * 1024):.1f} TB"
        elif mem_mb >= 1024:
            return f"{mem_mb / 1024:.1f} GB"
        else:
            return f"{mem_mb} MB"

    async def check_spawn_allowed(
        self,
        user_id: str,
        plan_id: str,
        exclude_server_id: str | None = None,
        *,
        commit: bool = True,
        include_gpu_pool: bool = True,
    ) -> dict[str, Any]:
        """Check fresh reservation accounting, leaving commit=False caller-owned.

        Exclude an already-persisted server reservation when checking its own
        start/recreation, so it is not counted again as an additional request.
        include_gpu_pool=False leaves physical device capacity to launch queueing;
        the owner's GPU quota is always enforced.
        """

        quota = await self.recalculate_usage(user_id, exclude_server_id, commit=commit)

        # Get plan details
        result = await self.db.execute(
            select(ServerPlan)
            .where(ServerPlan.id == uuid.UUID(plan_id))
            .execution_options(populate_existing=True)
        )
        plan = result.scalar_one_or_none()

        if not plan:
            return {"allowed": False, "reason": "Plan not found"}

        # Check server count limit
        if quota.usage_servers >= quota.max_servers_total:
            return {
                "allowed": False,
                "reason": f"Maximum server limit reached ({quota.max_servers_total})",
            }

        # Count the same reservations as total usage, including restart exclusions.
        plan_conditions = [
            Server.user_id == uuid.UUID(user_id),
            Server.plan_id == uuid.UUID(plan_id),
            Server.status.in_(RESERVED_SERVER_STATES),
        ]
        if exclude_server_id:
            plan_conditions.append(Server.id != uuid.UUID(exclude_server_id))
        result = await self.db.execute(
            select(func.count()).select_from(Server).where(*plan_conditions)
        )
        plan_server_count = result.scalar()

        # Active jobs using the same plan consume the same per-plan slots.
        plan_job_count = await self.db.scalar(
            select(func.count())
            .select_from(BatchJob)
            .where(
                BatchJob.user_id == uuid.UUID(user_id),
                BatchJob.plan_id == uuid.UUID(plan_id),
                BatchJob.reservation_active.is_(True),
                BatchJob.state.in_(_RESERVED_JOB_STATES),
            )
        )

        if (plan_server_count or 0) + int(plan_job_count or 0) >= plan.max_servers_per_user:
            return {
                "allowed": False,
                "reason": f"Plan limit reached for {plan.name} (max {plan.max_servers_per_user})",
            }

        # Check CPU limit
        if quota.usage_cpu + plan.cpu_limit > quota.max_cpu_total:
            available = max(0, quota.max_cpu_total - quota.usage_cpu)
            return {
                "allowed": False,
                "reason": f"CPU limit exceeded. This plan needs {plan.cpu_limit} cores, but you only have {available:.1f} cores available (limit: {quota.max_cpu_total} cores, currently using: {quota.usage_cpu} cores).",
            }

        # Check memory limit
        plan_memory_mb = self._parse_memory(plan.memory_limit)
        max_memory_mb = self._parse_memory(quota.max_memory_total)
        if quota.usage_memory_mb + plan_memory_mb > max_memory_mb:
            available_mb = max(0, max_memory_mb - quota.usage_memory_mb)
            return {
                "allowed": False,
                "reason": f"Memory limit exceeded. This plan needs {self._format_memory(plan_memory_mb)}, but you only have {self._format_memory(available_mb)} available (limit: {self._format_memory(max_memory_mb)}, currently using: {self._format_memory(quota.usage_memory_mb)}).",
            }

        # Disk is intentionally not checked here: the user's disk quota
        # (max_disk_total) reserves persistent volume capacity and is enforced
        # at volume creation time (check_volume_creation_allowed). Per-server
        # plan disk is mount capacity, gated by check_volumes_quota instead.

        # Check GPU limit
        if quota.usage_gpu + plan.gpu_limit > quota.max_gpu_total:
            available = max(0, quota.max_gpu_total - quota.usage_gpu)
            return {
                "allowed": False,
                "reason": f"GPU limit exceeded. This plan needs {plan.gpu_limit} GPU(s), but you only have {available} available (limit: {quota.max_gpu_total} GPU(s), currently using: {quota.usage_gpu}).",
            }

        # Check the exclusive GPU device pool (only when one is configured).
        # Devices the excluded server already holds count as available: a plan
        # change releases and re-reserves them.
        if include_gpu_pool and plan.gpu_limit > 0:
            from app.services.gpu_allocator import GpuAllocatorService

            allocator = GpuAllocatorService(self.db)
            if allocator.enabled():
                available_count = len(await allocator.available())
                if exclude_server_id:
                    available_count += len(await allocator.devices_for(exclude_server_id))
                if available_count < plan.gpu_limit:
                    pool_size = len(allocator.pool())
                    return {
                        "allowed": False,
                        "reason": f"No GPUs available on the host (all {pool_size} in use)",
                    }

        return {"allowed": True, "reason": None, "estimated_cost_per_hour": plan.cost_per_hour}

    async def check_volume_creation_allowed(
        self,
        user_id: str,
        requested_size_bytes: int | None = None,
        exclude_volume_id: str | None = None,
        *,
        commit: bool = True,
    ) -> dict[str, Any]:
        """Check if user can create a volume with given size.

        Pass exclude_volume_id when resizing an existing volume so its current
        limit is not counted twice. commit=False flushes new quota metadata
        without committing the caller's volume/admission transaction.
        """

        quota = await self.get_or_create_user_quota(user_id, commit=commit)

        # Count current volume usage separately from server disk
        conditions = [Volume.owner_id == uuid.UUID(user_id)]
        if exclude_volume_id:
            conditions.append(Volume.id != uuid.UUID(exclude_volume_id))
        result = await self.db.execute(
            select(Volume).where(and_(*conditions)).execution_options(populate_existing=True)
        )
        volumes = result.scalars().all()
        volume_usage_mb = sum((v.max_size_bytes or 0) // (1024 * 1024) for v in volumes)

        max_disk_mb = self._parse_memory(quota.max_disk_total)

        # If no size specified, assume a reasonable default (1GB)
        requested_mb = (requested_size_bytes or 1024 * 1024 * 1024) // (1024 * 1024)

        if volume_usage_mb + requested_mb > max_disk_mb:
            available_mb = max(0, max_disk_mb - volume_usage_mb)
            return {
                "allowed": False,
                "reason": f"Disk quota exceeded. Volume needs {self._format_memory(requested_mb)}, but you only have {self._format_memory(available_mb)} available (limit: {self._format_memory(max_disk_mb)}, currently using: {self._format_memory(volume_usage_mb)}).",
            }

        return {"allowed": True, "reason": None}

    async def increment_usage(
        self, user_id: str, plan_id: str, *, commit: bool = True
    ) -> ResourceQuota:
        """Update usage after start; transaction-owned calls recount persisted reservations.

        With commit=False, persist the starting Server first. Recounting makes
        delivery retries idempotent and avoids counting that reservation twice.
        """
        if not commit:
            return await self.recalculate_usage(user_id, commit=False)

        quota = await self.get_or_create_user_quota(user_id)

        result = await self.db.execute(
            select(ServerPlan)
            .where(ServerPlan.id == uuid.UUID(plan_id))
            .execution_options(populate_existing=True)
        )
        plan = result.scalar_one_or_none()

        if plan:
            quota.usage_cpu += plan.cpu_limit
            quota.usage_memory_mb += self._parse_memory(plan.memory_limit)
            # Disk usage is volume-capacity based (see recalculate_usage) and
            # does not change when a server starts.
            quota.usage_gpu += plan.gpu_limit
            quota.usage_servers += 1
            quota.updated_at = datetime.now(UTC).replace(tzinfo=None)

            await self.db.commit()
            await self.db.refresh(quota)

        return quota

    async def decrement_usage(self, user_id: str, plan_id: str) -> ResourceQuota:
        """Decrement usage when server stops"""

        quota = await self.get_or_create_user_quota(user_id)

        result = await self.db.execute(
            select(ServerPlan)
            .where(ServerPlan.id == uuid.UUID(plan_id))
            .execution_options(populate_existing=True)
        )
        plan = result.scalar_one_or_none()

        if plan:
            quota.usage_cpu = max(0, quota.usage_cpu - plan.cpu_limit)
            quota.usage_memory_mb = max(
                0, quota.usage_memory_mb - self._parse_memory(plan.memory_limit)
            )
            # Disk usage is volume-capacity based (see recalculate_usage) and
            # does not change when a server stops.
            quota.usage_gpu = max(0, quota.usage_gpu - plan.gpu_limit)
            quota.usage_servers = max(0, quota.usage_servers - 1)
            quota.updated_at = datetime.now(UTC).replace(tzinfo=None)

            await self.db.commit()
            await self.db.refresh(quota)

        return quota
