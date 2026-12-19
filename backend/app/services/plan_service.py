# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Server plan service for business logic.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.permissions import Permission
from app.core.roles import get_role_permissions
from app.models.plan_access import UserPlanAccess, WorkspacePlanAccess
from app.models.server import Server
from app.models.server_launch_operation import ServerLaunchOperation
from app.models.server_plan import ServerPlan
from app.models.shared_workspace import WorkspaceMember
from app.services.activity_service import ActivityService
from app.services.admission_service import acquire_admission_lock
from app.services.server_operation_service import ACTIVE_STATES


class PlanService:
    """Server plan business logic"""

    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def _plan_snapshot(plan: ServerPlan) -> dict[str, Any]:
        """Bounded plan state stored on explicit audit rows."""
        return {
            "id": str(plan.id) if plan.id else None,
            "name": plan.name,
            "slug": plan.slug,
            "category": plan.category,
            "cpu_limit": plan.cpu_limit,
            "memory_limit": plan.memory_limit,
            "disk_limit": plan.disk_limit,
            "gpu_limit": plan.gpu_limit,
            "max_servers_per_user": plan.max_servers_per_user,
            "cost_per_hour": plan.cost_per_hour,
            "cooldown_seconds": plan.cooldown_seconds,
            "allow_servers": plan.allow_servers,
            "allow_batch_jobs": plan.allow_batch_jobs,
            "is_public": plan.is_public,
            "is_starter": plan.is_starter,
            "visible_to_roles": list(plan.visible_to_roles or []),
            "is_active": plan.is_active,
            "priority": plan.priority,
        }

    async def _stage_audit(
        self,
        *,
        action: str,
        actor_id: str | None,
        target_id: str,
        details: dict[str, Any] | None = None,
        before_state: dict[str, Any] | None = None,
        after_state: dict[str, Any] | None = None,
    ) -> None:
        """Stage an explicit audit row in the caller's transaction (fail-closed).

        The flush forces the audit insert before the caller commits, so an
        unavailable audit trail rolls the mutation back instead of letting it
        persist unaudited. Callers without an actor (seeding, internal reads)
        skip the explicit row entirely.
        """
        if actor_id is None:
            return
        try:
            ActivityService(self.db).record(
                action=action,
                target_type="server_plan",
                target_id=target_id,
                actor_id=str(actor_id),
                details=details or {},
                before_state=before_state or {},
                after_state=after_state or {},
            )
            await self.db.flush()
        except Exception:
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "audit_unavailable"},
            ) from None

    async def get_by_id(self, plan_id: str) -> ServerPlan | None:
        """Get plan by ID"""
        result = await self.db.execute(
            select(ServerPlan).where(ServerPlan.id == uuid.UUID(plan_id))
        )
        return result.scalar_one_or_none()

    async def get_server_enabled_plan(self, plan_id: uuid.UUID) -> ServerPlan | None:
        """Read the current catalog eligibility for server assignment."""
        return await self.db.scalar(
            select(ServerPlan)
            .where(
                ServerPlan.id == plan_id,
                ServerPlan.is_active.is_(True),
                ServerPlan.allow_servers.is_(True),
            )
            .execution_options(populate_existing=True)
        )

    async def get_by_slug(self, slug: str) -> ServerPlan | None:
        """Get plan by slug"""
        result = await self.db.execute(select(ServerPlan).where(ServerPlan.slug == slug))
        return result.scalar_one_or_none()

    async def list_plans(
        self,
        category: str | None = None,
        is_active: bool | None = None,
        user_role: str | None = None,
        user_id: str | None = None,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List plans with filtering and pagination"""

        query = select(ServerPlan)

        # Apply filters
        filters = []
        if category:
            filters.append(ServerPlan.category == category)
        if is_active is not None:
            filters.append(ServerPlan.is_active == is_active)

        if filters:
            query = query.where(and_(*filters))

        # Count total (before visibility filtering)
        count_query = select(func.count()).select_from(query.subquery())
        total_result = await self.db.execute(count_query)
        total = total_result.scalar()

        # Sort by priority desc, then name
        query = query.order_by(ServerPlan.priority.desc(), ServerPlan.name)
        query = query.offset((page - 1) * limit).limit(limit)

        result = await self.db.execute(query)
        plans = list(result.scalars().all())

        # If no user context, return all (e.g., admin view)
        if not user_role and not user_id:
            return {
                "items": [plan.to_dict() for plan in plans],
                "total": total,
                "page": page,
                "limit": limit,
                "pages": (total + limit - 1) // limit,
            }

        # Gather visibility data in bulk
        plan_ids = [plan.id for plan in plans]
        user_plan_ids = set()
        workspace_plan_ids = set()

        if user_id and plan_ids:
            # Direct user access
            user_access_result = await self.db.execute(
                select(UserPlanAccess.plan_id).where(
                    UserPlanAccess.user_id == uuid.UUID(user_id),
                    UserPlanAccess.plan_id.in_(plan_ids),
                )
            )
            user_plan_ids = {row[0] for row in user_access_result.all()}

            # Workspace-based access: find workspaces the user is in
            # that have access to any of these plans
            workspace_access_result = await self.db.execute(
                select(WorkspacePlanAccess.plan_id).where(
                    WorkspacePlanAccess.plan_id.in_(plan_ids),
                    WorkspacePlanAccess.workspace_id.in_(
                        select(WorkspaceMember.workspace_id).where(
                            WorkspaceMember.user_id == uuid.UUID(user_id)
                        )
                    ),
                )
            )
            workspace_plan_ids = {row[0] for row in workspace_access_result.all()}

        # Filter plans by visibility
        visible_plans = []
        for plan in plans:
            # Public plans are visible to all
            public_visible = plan.is_public
            # Admin/super_admin always have access
            user_perms = get_role_permissions(user_role) if user_role else []
            admin_visible = Permission.ADMIN_ACCESS in user_perms or Permission.ALL in user_perms
            # Role-based visibility
            role_visible = (
                user_role and plan.visible_to_roles and user_role in plan.visible_to_roles
            )
            # Direct user access
            user_visible = plan.id in user_plan_ids
            # Workspace access
            workspace_visible = plan.id in workspace_plan_ids

            if public_visible or admin_visible or role_visible or user_visible or workspace_visible:
                visible_plans.append(plan)

        return {
            "items": [plan.to_dict() for plan in visible_plans],
            "total": total,
            "page": page,
            "limit": limit,
            "pages": (total + limit - 1) // limit,
        }

    async def create_plan(
        self,
        name: str,
        slug: str,
        description: str | None = None,
        category: str = "cpu",
        cpu_limit: float = 1.0,
        memory_limit: str = "2g",
        disk_limit: str = "10g",
        gpu_limit: int = 0,
        max_servers_per_user: int = 3,
        cost_per_hour: int = 10,
        cooldown_seconds: int = 0,
        is_public: bool = False,
        visible_to_roles: list[str] | None = None,
        allow_servers: bool = True,
        allow_batch_jobs: bool = False,
        is_starter: bool = False,
        priority: int = 0,
        actor_id: str | None = None,
        reason: str | None = None,
    ) -> ServerPlan:
        """Create new server plan.

        When ``actor_id`` is supplied (the admin API pocket) the create is
        staged with an explicit ``plan.create`` audit row in the same
        transaction; an audit failure blocks the create.
        """

        # Check for duplicate slug
        existing = await self.get_by_slug(slug)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Plan with slug '{slug}' already exists",
            )

        plan = ServerPlan(
            name=name,
            slug=slug,
            description=description,
            category=category,
            cpu_limit=cpu_limit,
            memory_limit=memory_limit,
            disk_limit=disk_limit,
            gpu_limit=gpu_limit,
            max_servers_per_user=max_servers_per_user,
            cost_per_hour=cost_per_hour,
            cooldown_seconds=cooldown_seconds,
            is_public=is_public,
            visible_to_roles=visible_to_roles or [],
            allow_servers=allow_servers,
            allow_batch_jobs=allow_batch_jobs,
            is_starter=is_starter,
            priority=priority,
        )

        self.db.add(plan)
        await self.db.flush()
        await self._stage_audit(
            action="plan.create",
            actor_id=actor_id,
            target_id=str(plan.id),
            details={"reason": reason} if reason is not None else {},
            after_state=self._plan_snapshot(plan),
        )
        await self.db.commit()
        await self.db.refresh(plan)

        return plan

    # ─── Plan Availability Guard ───

    @staticmethod
    def _is_user_usable(plan: ServerPlan) -> bool:
        """Return True when a plan is active, server-enabled, and exposed to users."""
        if not plan.is_active or not plan.allow_servers:
            return False
        return bool(plan.is_public or "user" in (plan.visible_to_roles or []))

    @staticmethod
    def _as_uuid(plan_id: str | uuid.UUID) -> uuid.UUID:
        return plan_id if isinstance(plan_id, uuid.UUID) else uuid.UUID(str(plan_id))

    async def _has_other_active_plan(self, plan_id: str | uuid.UUID) -> bool:
        """Return True when an active plan other than this one exists."""
        result = await self.db.execute(
            select(ServerPlan.id)
            .where(
                ServerPlan.is_active.is_(True),
                ServerPlan.id != self._as_uuid(plan_id),
            )
            .limit(1)
        )
        return result.first() is not None

    async def _has_other_user_usable_plan(self, plan_id: str | uuid.UUID) -> bool:
        """Return True when another active plan is public or visible to users."""
        result = await self.db.execute(
            select(ServerPlan)
            .where(
                ServerPlan.is_active.is_(True),
                ServerPlan.id != self._as_uuid(plan_id),
            )
            .execution_options(populate_existing=True)
        )
        return any(self._is_user_usable(plan) for plan in result.scalars().all())

    async def _locked_plan(self, plan_id: str | uuid.UUID) -> ServerPlan | None:
        """Read one plan fresh under the shared admission lock.

        Availability changes and server reservations share the admission lock.
        The fresh plan and server reads under it decide whether a disable or a
        reservation wins; never rely on a plan read from before the lock.
        """
        if not self.db.in_transaction():
            await self.db.begin()
        await acquire_admission_lock(self.db)
        plan_uuid = self._as_uuid(plan_id)
        return await self.db.scalar(
            select(ServerPlan)
            .where(ServerPlan.id == plan_uuid)
            .execution_options(populate_existing=True)
        )

    async def _ensure_plan_remains_usable(
        self,
        plan: ServerPlan,
        *,
        proposed_active: bool,
        proposed_public: bool,
        proposed_roles: list[str] | None,
        proposed_allow_servers: bool = True,
    ) -> None:
        """Reject changes that would leave the platform without a usable plan.

        The platform must keep at least one active plan and at least one active
        plan that normal users can actually select. Plans that are already
        inactive/private are never blocked from staying that way.
        """
        proposed_active = bool(proposed_active)
        currently_active = bool(plan.is_active)

        if (
            currently_active
            and not proposed_active
            and not await self._has_other_active_plan(plan.id)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Cannot deactivate or delete the last active plan. Activate another plan first."
                ),
            )

        proposed_user_usable = (
            proposed_active
            and proposed_allow_servers
            and bool(proposed_public or "user" in (proposed_roles or []))
        )
        if (
            self._is_user_usable(plan)
            and not proposed_user_usable
            and not await self._has_other_user_usable_plan(plan.id)
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Cannot remove the last plan available to users. "
                    "Make another active plan public or visible to the 'user' role first."
                ),
            )

    async def _ensure_server_plan_unused(self, plan_id: uuid.UUID) -> None:
        """Block availability changes that would invalidate a server or runtime intent."""
        used_by_server = await self.db.scalar(
            select(Server.id).where(Server.plan_id == plan_id).limit(1)
        )
        if used_by_server is None:
            used_by_server = await self.db.scalar(
                select(ServerLaunchOperation.id)
                .where(
                    ServerLaunchOperation.state.in_(ACTIVE_STATES),
                    ServerLaunchOperation.generation.is_not(None),
                    ServerLaunchOperation.request_payload["plan_id"].astext == str(plan_id),
                )
                .limit(1)
            )
        if used_by_server is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Cannot remove server availability while servers use this plan. "
                    "Move or delete those servers first."
                ),
            )

    async def update_plan(
        self,
        plan_id: str,
        *,
        actor_id: str | None = None,
        reason: str | None = None,
        audit_action: str | None = None,
        **updates,
    ) -> ServerPlan:
        """Update a plan; availability changes serialize with server reservation.

        With ``actor_id`` the update is staged with an explicit audit row
        (``audit_action`` or ``plan.update``) in the same transaction.
        """

        plan = await self._locked_plan(plan_id)
        if not plan:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
        before_state = self._plan_snapshot(plan)

        # update_plan ignores None values, so a proposed state of None means
        # "keep the current value".
        proposed_active = updates.get("is_active")
        if proposed_active is None:
            proposed_active = plan.is_active
        proposed_public = updates.get("is_public")
        if proposed_public is None:
            proposed_public = plan.is_public
        proposed_roles = updates.get("visible_to_roles")
        if proposed_roles is None:
            proposed_roles = plan.visible_to_roles
        proposed_allow_servers = updates.get("allow_servers")
        if proposed_allow_servers is None:
            proposed_allow_servers = plan.allow_servers

        await self._ensure_plan_remains_usable(
            plan,
            proposed_active=proposed_active,
            proposed_public=proposed_public,
            proposed_roles=proposed_roles,
            proposed_allow_servers=proposed_allow_servers,
        )

        if updates.get("allow_servers") is False or updates.get("is_active") is False:
            await self._ensure_server_plan_unused(plan.id)

        # Update fields
        for key, value in updates.items():
            if hasattr(plan, key) and value is not None:
                setattr(plan, key, value)

        plan.updated_at = datetime.now(UTC).replace(tzinfo=None)
        details: dict[str, Any] = {
            "changed_fields": sorted(key for key, value in updates.items() if value is not None)
        }
        if reason is not None:
            details["reason"] = reason
        await self._stage_audit(
            action=audit_action or "plan.update",
            actor_id=actor_id,
            target_id=str(plan.id),
            details=details,
            before_state=before_state,
            after_state=self._plan_snapshot(plan),
        )
        await self.db.commit()
        await self.db.refresh(plan)

        return plan

    async def deactivate_plan(
        self, plan_id: str, *, actor_id: str | None = None, reason: str | None = None
    ) -> ServerPlan:
        """Deactivate plan"""
        return await self.update_plan(
            plan_id,
            is_active=False,
            actor_id=actor_id,
            reason=reason,
            audit_action="plan.deactivate",
        )

    async def activate_plan(
        self, plan_id: str, *, actor_id: str | None = None, reason: str | None = None
    ) -> ServerPlan:
        """Activate plan"""
        return await self.update_plan(
            plan_id, is_active=True, actor_id=actor_id, reason=reason, audit_action="plan.activate"
        )

    async def delete_plan(
        self, plan_id: str, *, actor_id: str | None = None, reason: str | None = None
    ) -> None:
        """Permanently delete a plan; serialize with server reservation."""
        plan = await self._locked_plan(plan_id)
        if not plan:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")
        before_state = self._plan_snapshot(plan)

        await self._ensure_plan_remains_usable(
            plan,
            proposed_active=False,
            proposed_public=False,
            proposed_roles=[],
        )
        await self._ensure_server_plan_unused(plan.id)

        await self.db.delete(plan)
        details: dict[str, Any] = {"outcome": "permanent"}
        if reason is not None:
            details["reason"] = reason
        await self._stage_audit(
            action="plan.delete",
            actor_id=actor_id,
            target_id=str(plan.id),
            details=details,
            before_state=before_state,
            after_state={},
        )
        await self.db.commit()

    async def can_user_use_plan(
        self, plan_id: str, user_role: str, user_id: str | None = None
    ) -> bool:
        """Check if a user can use a plan"""
        plan = await self.get_by_id(plan_id)
        if not plan or not plan.is_active:
            return False

        # Admin/super_admin always have access
        user_perms = get_role_permissions(user_role) if user_role else []
        if Permission.ADMIN_ACCESS in user_perms or Permission.ALL in user_perms:
            return True

        # Public plans are usable by all
        if plan.is_public:
            return True

        # Role-based check
        if plan.visible_to_roles and user_role in plan.visible_to_roles:
            return True

        # Direct user access
        if user_id:
            access = await self.db.execute(
                select(UserPlanAccess).where(
                    UserPlanAccess.plan_id == uuid.UUID(plan_id),
                    UserPlanAccess.user_id == uuid.UUID(user_id),
                )
            )
            if access.scalar_one_or_none():
                return True

            # Workspace-based access
            workspace_access = await self.db.execute(
                select(WorkspacePlanAccess).where(
                    WorkspacePlanAccess.plan_id == uuid.UUID(plan_id),
                    WorkspacePlanAccess.workspace_id.in_(
                        select(WorkspaceMember.workspace_id).where(
                            WorkspaceMember.user_id == uuid.UUID(user_id)
                        )
                    ),
                )
            )
            if workspace_access.scalar_one_or_none():
                return True

        return False

    # ─── User Plan Access ───

    async def list_plan_users(self, plan_id: str) -> list[dict[str, Any]]:
        """List users with direct access to a plan"""
        result = await self.db.execute(
            select(UserPlanAccess)
            .where(UserPlanAccess.plan_id == uuid.UUID(plan_id))
            .options(
                selectinload(UserPlanAccess.user), selectinload(UserPlanAccess.granted_by_user)
            )
        )
        accesses = result.scalars().all()
        data = []
        for access in accesses:
            item = access.to_dict()
            if access.user:
                item["username"] = access.user.username
                item["display_name"] = access.user.display_name
            if access.granted_by_user:
                item["granted_by_username"] = access.granted_by_user.username
            data.append(item)
        return data

    async def grant_user_access(
        self,
        plan_id: str,
        user_id: str,
        granted_by: str | None = None,
        *,
        actor_id: str | None = None,
        reason: str | None = None,
    ) -> UserPlanAccess:
        """Grant a user access to a plan (audited when an actor is known)."""
        plan = await self.get_by_id(plan_id)
        if not plan:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

        # Check if already exists
        existing = await self.db.execute(
            select(UserPlanAccess).where(
                UserPlanAccess.plan_id == uuid.UUID(plan_id),
                UserPlanAccess.user_id == uuid.UUID(user_id),
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="User already has access to this plan"
            )

        access = UserPlanAccess(
            plan_id=uuid.UUID(plan_id),
            user_id=uuid.UUID(user_id),
            granted_by=uuid.UUID(granted_by) if granted_by else None,
            granted_at=datetime.now(UTC).replace(tzinfo=None),
        )
        self.db.add(access)
        await self.db.flush()
        details: dict[str, Any] = {"user_id": user_id}
        if reason is not None:
            details["reason"] = reason
        await self._stage_audit(
            action="plan.user_access.grant",
            actor_id=actor_id or granted_by,
            target_id=plan_id,
            details=details,
            after_state={"user_id": user_id, "plan_id": plan_id},
        )
        await self.db.commit()
        await self.db.refresh(access)
        return access

    async def revoke_user_access(
        self,
        plan_id: str,
        user_id: str,
        *,
        actor_id: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Revoke a user's access to a plan (audited when an actor is known)."""
        result = await self.db.execute(
            select(UserPlanAccess).where(
                UserPlanAccess.plan_id == uuid.UUID(plan_id),
                UserPlanAccess.user_id == uuid.UUID(user_id),
            )
        )
        access = result.scalar_one_or_none()
        if access:
            await self.db.delete(access)
            details: dict[str, Any] = {"user_id": user_id}
            if reason is not None:
                details["reason"] = reason
            await self._stage_audit(
                action="plan.user_access.revoke",
                actor_id=actor_id,
                target_id=plan_id,
                details=details,
                before_state={"user_id": user_id, "plan_id": plan_id},
            )
            await self.db.commit()

    # ─── Workspace Plan Access ───

    async def list_plan_workspaces(self, plan_id: str) -> list[dict[str, Any]]:
        """List workspaces with access to a plan"""
        from app.models.shared_workspace import SharedWorkspace

        result = await self.db.execute(
            select(WorkspacePlanAccess)
            .where(WorkspacePlanAccess.plan_id == uuid.UUID(plan_id))
            .options(
                selectinload(WorkspacePlanAccess.workspace).selectinload(SharedWorkspace.owner),
                selectinload(WorkspacePlanAccess.granted_by_user),
            )
        )
        accesses = result.scalars().all()
        data = []
        for access in accesses:
            item = access.to_dict()
            if access.workspace:
                item["workspace_name"] = access.workspace.name
                if access.workspace.owner:
                    item["owner_name"] = (
                        access.workspace.owner.display_name or access.workspace.owner.username
                    )
                    item["owner_username"] = access.workspace.owner.username
            if access.granted_by_user:
                item["granted_by_username"] = access.granted_by_user.username
            data.append(item)
        return data

    async def grant_workspace_access(
        self,
        plan_id: str,
        workspace_id: str,
        granted_by: str | None = None,
        *,
        actor_id: str | None = None,
        reason: str | None = None,
    ) -> WorkspacePlanAccess:
        """Grant a workspace access to a plan (audited when an actor is known)."""
        plan = await self.get_by_id(plan_id)
        if not plan:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Plan not found")

        # Check if already exists
        existing = await self.db.execute(
            select(WorkspacePlanAccess).where(
                WorkspacePlanAccess.plan_id == uuid.UUID(plan_id),
                WorkspacePlanAccess.workspace_id == uuid.UUID(workspace_id),
            )
        )
        if existing.scalar_one_or_none():
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Workspace already has access to this plan",
            )

        access = WorkspacePlanAccess(
            plan_id=uuid.UUID(plan_id),
            workspace_id=uuid.UUID(workspace_id),
            granted_by=uuid.UUID(granted_by) if granted_by else None,
            granted_at=datetime.now(UTC).replace(tzinfo=None),
        )
        self.db.add(access)
        await self.db.flush()
        details: dict[str, Any] = {"workspace_id": workspace_id}
        if reason is not None:
            details["reason"] = reason
        await self._stage_audit(
            action="plan.workspace_access.grant",
            actor_id=actor_id or granted_by,
            target_id=plan_id,
            details=details,
            after_state={"workspace_id": workspace_id, "plan_id": plan_id},
        )
        await self.db.commit()
        await self.db.refresh(access)
        return access

    async def revoke_workspace_access(
        self,
        plan_id: str,
        workspace_id: str,
        *,
        actor_id: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Revoke a workspace's access to a plan (audited when an actor is known)."""
        result = await self.db.execute(
            select(WorkspacePlanAccess).where(
                WorkspacePlanAccess.plan_id == uuid.UUID(plan_id),
                WorkspacePlanAccess.workspace_id == uuid.UUID(workspace_id),
            )
        )
        access = result.scalar_one_or_none()
        if access:
            await self.db.delete(access)
            details: dict[str, Any] = {"workspace_id": workspace_id}
            if reason is not None:
                details["reason"] = reason
            await self._stage_audit(
                action="plan.workspace_access.revoke",
                actor_id=actor_id,
                target_id=plan_id,
                details=details,
                before_state={"workspace_id": workspace_id, "plan_id": plan_id},
            )
            await self.db.commit()
