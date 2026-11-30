# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Tests for PlanService business logic."""

import asyncio
import uuid as uuid_mod
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import and_, delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.environment_revision import EnvironmentRevision
from app.models.environment_template import EnvironmentTemplate
from app.models.plan_access import UserPlanAccess, WorkspacePlanAccess
from app.models.resource_quota import ResourceQuota
from app.models.server import Server
from app.models.server_launch_operation import ServerLaunchOperation
from app.models.server_plan import ServerPlan
from app.models.server_queue import ServerQueue
from app.models.server_volume import ServerVolume
from app.models.shared_workspace import SharedWorkspace, WorkspaceMember
from app.models.user import User
from app.models.volume import Volume
from app.models.volume_operation import VolumeOperation
from app.models.worker_heartbeat import WorkerHeartbeat
from app.schemas.server_queue import QueuedServerResponse
from app.services.operation_finalizer import OperationFinalizer
from app.services.operation_reconciliation import ReconciliationService, TerminalState
from app.services.plan_service import PlanService
from app.services.server_launch_service import (
    LaunchError,
    LaunchReservation,
    ServerLaunchService,
)
from app.services.server_launch_validation import normalize_launch_request
from app.services.server_lifecycle_service import ServerLifecycleService
from app.services.server_operation_service import (
    claim_operation,
    create_operation,
    finish_operation,
)
from app.services.volume_operation_service import ACTIVE_STATES
from tests.conftest import test_engine


class TestPlanServiceGetById:
    """Tests for get_by_id and get_by_slug."""

    @pytest.mark.asyncio
    async def test_get_by_id_found(self, db_session):
        """get_by_id should return plan when found."""
        plan = ServerPlan(name="Test Plan", slug="test-plan", cpu_limit=2)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.get_by_id(str(plan.id))
        assert result is not None
        assert result.name == "Test Plan"

    @pytest.mark.asyncio
    async def test_get_by_id_not_found(self, db_session):
        """get_by_id should return None when not found."""
        service = PlanService(db_session)
        result = await service.get_by_id(str(uuid_mod.uuid4()))
        assert result is None

    @pytest.mark.asyncio
    async def test_get_by_slug_found(self, db_session):
        """get_by_slug should return plan when found."""
        plan = ServerPlan(name="Test Plan", slug="unique-slug", cpu_limit=2)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.get_by_slug("unique-slug")
        assert result is not None
        assert result.slug == "unique-slug"

    @pytest.mark.asyncio
    async def test_get_by_slug_not_found(self, db_session):
        """get_by_slug should return None when not found."""
        service = PlanService(db_session)
        result = await service.get_by_slug("nonexistent")
        assert result is None


class TestPlanServiceList:
    """Tests for list_plans."""

    @pytest.mark.asyncio
    async def test_list_plans_no_filters(self, db_session):
        """list_plans should return all plans without filters."""
        plan1 = ServerPlan(name="Plan 1", slug="plan-1", cpu_limit=1, priority=1)
        plan2 = ServerPlan(name="Plan 2", slug="plan-2", cpu_limit=2, priority=2)
        db_session.add_all([plan1, plan2])
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.list_plans()
        assert result["total"] >= 2
        assert len(result["items"]) >= 2

    @pytest.mark.asyncio
    async def test_list_plans_with_category_filter(self, db_session):
        """list_plans should filter by category."""
        plan = ServerPlan(name="GPU Plan", slug="gpu-plan", category="gpu", cpu_limit=1)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.list_plans(category="gpu")
        assert all(p["category"] == "gpu" for p in result["items"])

    @pytest.mark.asyncio
    async def test_list_plans_with_user_role(self, db_session, test_user):
        """list_plans should filter by user role visibility."""
        public_plan = ServerPlan(
            name="Public Plan", slug="public-plan", is_public=True, cpu_limit=1
        )
        private_plan = ServerPlan(
            name="Private Plan",
            slug="private-plan",
            is_public=False,
            visible_to_roles=["admin"],
            cpu_limit=1,
        )
        db_session.add_all([public_plan, private_plan])
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.list_plans(user_role="user", user_id=str(test_user.id))
        slugs = [p["slug"] for p in result["items"]]
        assert "public-plan" in slugs
        assert "private-plan" not in slugs

    @pytest.mark.asyncio
    async def test_list_plans_admin_sees_all(self, db_session):
        """Admin should see all plans regardless of visibility."""
        private_plan = ServerPlan(
            name="Private Plan", slug="admin-private", is_public=False, cpu_limit=1
        )
        db_session.add(private_plan)
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.list_plans(user_role="admin")
        slugs = [p["slug"] for p in result["items"]]
        assert "admin-private" in slugs

    @pytest.mark.asyncio
    async def test_list_plans_role_visible(self, db_session):
        """User should see plans visible to their role."""
        role_plan = ServerPlan(
            name="User Plan",
            slug="user-plan",
            is_public=False,
            visible_to_roles=["user"],
            cpu_limit=1,
        )
        db_session.add(role_plan)
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.list_plans(user_role="user")
        slugs = [p["slug"] for p in result["items"]]
        assert "user-plan" in slugs

    @pytest.mark.asyncio
    async def test_list_plans_user_access_override(self, db_session, test_user):
        """User should see plans they have direct access to."""
        private_plan = ServerPlan(
            name="Direct Access Plan", slug="direct-plan", is_public=False, cpu_limit=1
        )
        db_session.add(private_plan)
        await db_session.flush()

        access = UserPlanAccess(
            plan_id=private_plan.id,
            user_id=test_user.id,
        )
        db_session.add(access)
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.list_plans(user_role="user", user_id=str(test_user.id))
        slugs = [p["slug"] for p in result["items"]]
        assert "direct-plan" in slugs

    @pytest.mark.asyncio
    async def test_list_plans_workspace_access(self, db_session, test_user):
        """User should see plans accessible via workspace."""
        ws = SharedWorkspace(name="Test WS", owner_id=test_user.id)
        db_session.add(ws)
        await db_session.flush()

        member = WorkspaceMember(workspace_id=ws.id, user_id=test_user.id, role="member")
        db_session.add(member)
        await db_session.flush()

        private_plan = ServerPlan(name="WS Plan", slug="ws-plan", is_public=False, cpu_limit=1)
        db_session.add(private_plan)
        await db_session.flush()

        ws_access = WorkspacePlanAccess(
            plan_id=private_plan.id,
            workspace_id=ws.id,
        )
        db_session.add(ws_access)
        await db_session.commit()

        service = PlanService(db_session)
        result = await service.list_plans(user_role="user", user_id=str(test_user.id))
        slugs = [p["slug"] for p in result["items"]]
        assert "ws-plan" in slugs


class TestPlanServiceCRUD:
    """Tests for create, update, delete plans."""

    @pytest.mark.asyncio
    async def test_create_plan_success(self, db_session):
        """create_plan should create a new plan."""
        service = PlanService(db_session)
        plan = await service.create_plan(
            name="New Plan",
            slug="new-plan",
            description="A new plan",
            cpu_limit=4,
            memory_limit="8g",
            cost_per_hour=5,
        )
        assert plan.name == "New Plan"
        assert plan.slug == "new-plan"
        assert plan.cpu_limit == 4

    @pytest.mark.asyncio
    async def test_create_plan_duplicate_slug(self, db_session):
        """create_plan should reject duplicate slug."""
        plan = ServerPlan(name="Existing", slug="existing", cpu_limit=1)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        with pytest.raises(Exception) as exc_info:
            await service.create_plan(name="Existing 2", slug="existing", cpu_limit=2)
        assert "already exists" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_cannot_disable_server_availability_for_used_plan(self, db_session, test_user):
        service = PlanService(db_session)
        plan = await service.create_plan(
            name="Used Plan",
            slug="used-plan",
            cpu_limit=1,
            allow_servers=True,
            allow_batch_jobs=True,
        )
        db_session.add(
            Server(
                name="uses-the-plan",
                user_id=test_user.id,
                plan_id=plan.id,
                status="stopped",
            )
        )
        await db_session.commit()

        with pytest.raises(HTTPException) as exc:
            await service.update_plan(str(plan.id), allow_servers=False)
        assert exc.value.status_code == 409
        assert "servers use this plan" in str(exc.value.detail)

    @pytest.mark.asyncio
    async def test_update_plan_success(self, db_session):
        """update_plan should update plan fields."""
        plan = ServerPlan(name="Old Name", slug="update-plan", cpu_limit=1)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        updated = await service.update_plan(str(plan.id), name="New Name", cpu_limit=8)
        assert updated.name == "New Name"
        assert updated.cpu_limit == 8

    @pytest.mark.asyncio
    async def test_update_plan_not_found(self, db_session):
        """update_plan should raise when plan not found."""
        service = PlanService(db_session)
        with pytest.raises(Exception) as exc_info:
            await service.update_plan(str(uuid_mod.uuid4()), name="X")
        assert "not found" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_deactivate_plan(self, db_session):
        """deactivate_plan should set is_active=False when another active plan remains."""
        plan = ServerPlan(name="Active", slug="active-plan", is_active=True, cpu_limit=1)
        fallback = ServerPlan(
            name="Fallback", slug="active-fallback", is_active=True, is_public=True, cpu_limit=1
        )
        db_session.add_all([plan, fallback])
        await db_session.commit()

        service = PlanService(db_session)
        updated = await service.deactivate_plan(str(plan.id))
        assert updated.is_active is False

    @pytest.mark.asyncio
    async def test_activate_plan(self, db_session):
        """activate_plan should set is_active=True."""
        plan = ServerPlan(name="Inactive", slug="inactive-plan", is_active=False, cpu_limit=1)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        updated = await service.activate_plan(str(plan.id))
        assert updated.is_active is True

    @pytest.mark.asyncio
    async def test_delete_plan_success(self, db_session):
        """delete_plan should remove plan when another active plan remains."""
        plan = ServerPlan(name="To Delete", slug="delete-plan", cpu_limit=1)
        fallback = ServerPlan(
            name="Fallback", slug="delete-fallback", is_active=True, is_public=True, cpu_limit=1
        )
        db_session.add_all([plan, fallback])
        await db_session.commit()

        service = PlanService(db_session)
        await service.delete_plan(str(plan.id))

        result = await db_session.execute(select(ServerPlan).where(ServerPlan.id == plan.id))
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_delete_plan_not_found(self, db_session):
        """delete_plan should raise when plan not found."""
        service = PlanService(db_session)
        with pytest.raises(Exception) as exc_info:
            await service.delete_plan(str(uuid_mod.uuid4()))
        assert "not found" in str(exc_info.value)


class TestPlanServiceAvailabilityGuard:
    """Tests for the safeguard against leaving the platform without a plan."""

    @pytest.mark.asyncio
    async def test_cannot_deactivate_last_active_plan(self, db_session):
        """Deactivating the only active plan should be rejected."""
        plan = ServerPlan(
            name="Only Plan", slug="only-plan", is_public=True, is_active=True, cpu_limit=1
        )
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        with pytest.raises(HTTPException) as exc_info:
            await service.deactivate_plan(str(plan.id))

        assert exc_info.value.status_code == 409
        assert "last active plan" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_cannot_delete_last_active_plan(self, db_session):
        """Deleting the only active plan should be rejected."""
        plan = ServerPlan(
            name="Only Plan Delete",
            slug="only-plan-delete",
            is_public=True,
            is_active=True,
            cpu_limit=1,
        )
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        with pytest.raises(HTTPException) as exc_info:
            await service.delete_plan(str(plan.id))

        assert exc_info.value.status_code == 409
        assert "last active plan" in exc_info.value.detail
        result = await db_session.execute(select(ServerPlan).where(ServerPlan.id == plan.id))
        assert result.scalar_one_or_none() is not None

    @pytest.mark.asyncio
    async def test_cannot_make_last_user_usable_plan_private(self, db_session):
        """Hiding the only user-usable plan should be rejected."""
        plan = ServerPlan(
            name="User Plan", slug="user-visible-plan", is_public=True, is_active=True, cpu_limit=1
        )
        private_plan = ServerPlan(
            name="Admin Plan",
            slug="admin-private-plan",
            is_public=False,
            visible_to_roles=[],
            is_active=True,
            cpu_limit=1,
        )
        db_session.add_all([plan, private_plan])
        await db_session.commit()

        service = PlanService(db_session)
        with pytest.raises(HTTPException) as exc_info:
            await service.update_plan(str(plan.id), is_public=False)

        assert exc_info.value.status_code == 409
        assert "last plan available to users" in exc_info.value.detail
        result = await db_session.execute(select(ServerPlan).where(ServerPlan.id == plan.id))
        assert result.scalar_one().is_public is True

    @pytest.mark.asyncio
    async def test_cannot_remove_user_role_from_last_user_usable_plan(self, db_session):
        """Removing the user role from the only user-visible plan should be rejected."""
        plan = ServerPlan(
            name="Role Plan",
            slug="role-visible-plan",
            is_public=False,
            visible_to_roles=["user"],
            is_active=True,
            cpu_limit=1,
        )
        private_plan = ServerPlan(
            name="Admin Plan",
            slug="admin-private-role-plan",
            is_public=False,
            visible_to_roles=[],
            is_active=True,
            cpu_limit=1,
        )
        db_session.add_all([plan, private_plan])
        await db_session.commit()

        service = PlanService(db_session)
        with pytest.raises(HTTPException) as exc_info:
            await service.update_plan(str(plan.id), visible_to_roles=[])

        assert exc_info.value.status_code == 409
        assert "last plan available to users" in exc_info.value.detail
        result = await db_session.execute(select(ServerPlan).where(ServerPlan.id == plan.id))
        assert "user" in result.scalar_one().visible_to_roles

    @pytest.mark.asyncio
    async def test_cannot_delete_last_user_usable_plan(self, db_session):
        """Deleting the only user-usable plan should be rejected."""
        plan = ServerPlan(
            name="User Plan Delete",
            slug="user-visible-delete",
            is_public=True,
            is_active=True,
            cpu_limit=1,
        )
        private_plan = ServerPlan(
            name="Admin Plan",
            slug="admin-private-delete",
            is_public=False,
            visible_to_roles=[],
            is_active=True,
            cpu_limit=1,
        )
        db_session.add_all([plan, private_plan])
        await db_session.commit()

        service = PlanService(db_session)
        with pytest.raises(HTTPException) as exc_info:
            await service.delete_plan(str(plan.id))

        assert exc_info.value.status_code == 409
        assert "last plan available to users" in exc_info.value.detail

    @pytest.mark.asyncio
    async def test_can_deactivate_when_another_active_plan_remains(self, db_session):
        """Deactivation is allowed when another active plan remains."""
        plan = ServerPlan(
            name="Active Plan", slug="deactivate-allowed", is_active=True, cpu_limit=1
        )
        fallback = ServerPlan(
            name="Fallback", slug="deactivate-fallback", is_active=True, is_public=True, cpu_limit=1
        )
        db_session.add_all([plan, fallback])
        await db_session.commit()

        service = PlanService(db_session)
        updated = await service.deactivate_plan(str(plan.id))
        assert updated.is_active is False

    @pytest.mark.asyncio
    async def test_can_delete_when_another_user_usable_plan_remains(self, db_session):
        """Deletion is allowed when another active user-usable plan remains."""
        plan = ServerPlan(
            name="User Plan", slug="delete-allowed", is_public=True, is_active=True, cpu_limit=1
        )
        fallback = ServerPlan(
            name="Fallback",
            slug="delete-allowed-fallback",
            is_public=True,
            is_active=True,
            cpu_limit=1,
        )
        db_session.add_all([plan, fallback])
        await db_session.commit()

        service = PlanService(db_session)
        await service.delete_plan(str(plan.id))

        result = await db_session.execute(select(ServerPlan).where(ServerPlan.id == plan.id))
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_can_hide_plan_when_another_user_usable_plan_remains(self, db_session):
        """Making a plan private is allowed when another user-usable plan remains."""
        plan = ServerPlan(
            name="User Plan", slug="hide-allowed", is_public=True, is_active=True, cpu_limit=1
        )
        fallback = ServerPlan(
            name="Fallback",
            slug="hide-allowed-fallback",
            is_public=True,
            is_active=True,
            cpu_limit=1,
        )
        db_session.add_all([plan, fallback])
        await db_session.commit()

        service = PlanService(db_session)
        updated = await service.update_plan(str(plan.id), is_public=False)
        assert updated.is_public is False

    @pytest.mark.asyncio
    async def test_can_activate_and_publish_inactive_private_plan(self, db_session):
        """Activating or publishing a plan is always allowed."""
        plan = ServerPlan(
            name="Dormant Plan",
            slug="dormant-plan",
            is_active=False,
            is_public=False,
            visible_to_roles=[],
            cpu_limit=1,
        )
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        activated = await service.activate_plan(str(plan.id))
        assert activated.is_active is True

        published = await service.update_plan(str(plan.id), is_public=True)
        assert published.is_public is True

    @pytest.mark.asyncio
    async def test_can_delete_inactive_private_plan(self, db_session):
        """A plan that is already inactive/private does not trip the guard."""
        active_plan = ServerPlan(
            name="Active Plan",
            slug="inactive-delete-active",
            is_public=True,
            is_active=True,
            cpu_limit=1,
        )
        stale_plan = ServerPlan(
            name="Stale Plan",
            slug="inactive-delete-stale",
            is_active=False,
            is_public=False,
            visible_to_roles=[],
            cpu_limit=1,
        )
        db_session.add_all([active_plan, stale_plan])
        await db_session.commit()

        service = PlanService(db_session)
        await service.delete_plan(str(stale_plan.id))

        result = await db_session.execute(select(ServerPlan).where(ServerPlan.id == stale_plan.id))
        assert result.scalar_one_or_none() is None


class TestPlanServiceCanUse:
    """Tests for can_user_use_plan."""

    @pytest.mark.asyncio
    async def test_can_use_public_plan(self, db_session):
        """Any user can use public plan."""
        plan = ServerPlan(name="Public", slug="public", is_public=True, is_active=True, cpu_limit=1)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        assert await service.can_user_use_plan(str(plan.id), "user") is True

    @pytest.mark.asyncio
    async def test_can_use_inactive_plan(self, db_session):
        """Inactive plan should be rejected."""
        plan = ServerPlan(name="Inactive", slug="inactive", is_active=False, cpu_limit=1)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        assert await service.can_user_use_plan(str(plan.id), "user") is False

    @pytest.mark.asyncio
    async def test_can_use_admin_override(self, db_session):
        """Admin can use any active plan."""
        plan = ServerPlan(
            name="Private", slug="private", is_public=False, is_active=True, cpu_limit=1
        )
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        assert await service.can_user_use_plan(str(plan.id), "admin") is True

    @pytest.mark.asyncio
    async def test_can_use_role_visible(self, db_session):
        """User can use plan visible to their role."""
        plan = ServerPlan(
            name="Role Plan",
            slug="role-plan",
            is_public=False,
            visible_to_roles=["user"],
            is_active=True,
            cpu_limit=1,
        )
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        assert await service.can_user_use_plan(str(plan.id), "user") is True

    @pytest.mark.asyncio
    async def test_can_use_direct_access(self, db_session, test_user):
        """User can use plan they have direct access to."""
        plan = ServerPlan(
            name="Direct", slug="direct", is_public=False, is_active=True, cpu_limit=1
        )
        db_session.add(plan)
        await db_session.flush()

        access = UserPlanAccess(plan_id=plan.id, user_id=test_user.id)
        db_session.add(access)
        await db_session.commit()

        service = PlanService(db_session)
        assert await service.can_user_use_plan(str(plan.id), "user", str(test_user.id)) is True

    @pytest.mark.asyncio
    async def test_can_use_workspace_access(self, db_session, test_user):
        """User can use plan accessible via workspace."""
        ws = SharedWorkspace(name="Test WS", owner_id=test_user.id)
        db_session.add(ws)
        await db_session.flush()

        member = WorkspaceMember(workspace_id=ws.id, user_id=test_user.id, role="member")
        db_session.add(member)
        await db_session.flush()

        plan = ServerPlan(
            name="WS Plan", slug="ws-plan-2", is_public=False, is_active=True, cpu_limit=1
        )
        db_session.add(plan)
        await db_session.flush()

        ws_access = WorkspacePlanAccess(plan_id=plan.id, workspace_id=ws.id)
        db_session.add(ws_access)
        await db_session.commit()

        service = PlanService(db_session)
        assert await service.can_user_use_plan(str(plan.id), "user", str(test_user.id)) is True


class TestPlanServiceUserAccess:
    """Tests for user plan access management."""

    @pytest.mark.asyncio
    async def test_grant_user_access(self, db_session, test_user):
        """grant_user_access should create access record."""
        plan = ServerPlan(name="Plan", slug="grant-plan", cpu_limit=1)
        db_session.add(plan)
        await db_session.commit()

        service = PlanService(db_session)
        access = await service.grant_user_access(str(plan.id), str(test_user.id))
        assert access.plan_id == plan.id
        assert access.user_id == test_user.id

    @pytest.mark.asyncio
    async def test_grant_user_access_duplicate(self, db_session, test_user):
        """grant_user_access should reject duplicate."""
        plan = ServerPlan(name="Plan", slug="dup-plan", cpu_limit=1)
        db_session.add(plan)
        await db_session.flush()

        access = UserPlanAccess(plan_id=plan.id, user_id=test_user.id)
        db_session.add(access)
        await db_session.commit()

        service = PlanService(db_session)
        with pytest.raises(Exception) as exc_info:
            await service.grant_user_access(str(plan.id), str(test_user.id))
        assert "already has access" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_revoke_user_access(self, db_session, test_user):
        """revoke_user_access should remove access."""
        plan = ServerPlan(name="Plan", slug="revoke-plan", cpu_limit=1)
        db_session.add(plan)
        await db_session.flush()

        access = UserPlanAccess(plan_id=plan.id, user_id=test_user.id)
        db_session.add(access)
        await db_session.commit()

        service = PlanService(db_session)
        await service.revoke_user_access(str(plan.id), str(test_user.id))

        result = await db_session.execute(
            select(UserPlanAccess).where(
                and_(UserPlanAccess.plan_id == plan.id, UserPlanAccess.user_id == test_user.id)
            )
        )
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_list_plan_users(self, db_session, test_user, admin_user):
        """list_plan_users should return users with access."""
        plan = ServerPlan(name="Plan", slug="list-plan", cpu_limit=1)
        db_session.add(plan)
        await db_session.flush()

        access = UserPlanAccess(plan_id=plan.id, user_id=test_user.id, granted_by=admin_user.id)
        db_session.add(access)
        await db_session.commit()

        service = PlanService(db_session)
        users = await service.list_plan_users(str(plan.id))
        assert len(users) == 1
        assert users[0]["username"] == test_user.username


class TestPlanServiceWorkspaceAccess:
    """Tests for workspace plan access management."""

    @pytest.mark.asyncio
    async def test_grant_workspace_access(self, db_session, test_user):
        """grant_workspace_access should create access record."""
        plan = ServerPlan(name="Plan", slug="ws-grant-plan", cpu_limit=1)
        ws = SharedWorkspace(name="WS", owner_id=test_user.id)
        db_session.add_all([plan, ws])
        await db_session.commit()

        service = PlanService(db_session)
        access = await service.grant_workspace_access(str(plan.id), str(ws.id))
        assert access.plan_id == plan.id
        assert access.workspace_id == ws.id

    @pytest.mark.asyncio
    async def test_revoke_workspace_access(self, db_session, test_user):
        """revoke_workspace_access should remove access."""
        plan = ServerPlan(name="Plan", slug="ws-revoke-plan", cpu_limit=1)
        ws = SharedWorkspace(name="WS", owner_id=test_user.id)
        db_session.add_all([plan, ws])
        await db_session.flush()

        access = WorkspacePlanAccess(plan_id=plan.id, workspace_id=ws.id)
        db_session.add(access)
        await db_session.commit()

        service = PlanService(db_session)
        await service.revoke_workspace_access(str(plan.id), str(ws.id))

        result = await db_session.execute(
            select(WorkspacePlanAccess).where(
                and_(
                    WorkspacePlanAccess.plan_id == plan.id,
                    WorkspacePlanAccess.workspace_id == ws.id,
                )
            )
        )
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_list_plan_workspaces(self, db_session, test_user):
        """list_plan_workspaces should return workspaces with access."""
        plan = ServerPlan(name="Plan", slug="ws-list-plan", cpu_limit=1)
        ws = SharedWorkspace(name="WS", owner_id=test_user.id)
        db_session.add_all([plan, ws])
        await db_session.flush()

        access = WorkspacePlanAccess(plan_id=plan.id, workspace_id=ws.id)
        db_session.add(access)
        await db_session.commit()

        service = PlanService(db_session)
        workspaces = await service.list_plan_workspaces(str(plan.id))
        assert len(workspaces) == 1
        assert workspaces[0]["workspace_name"] == "WS"


# ── Plan availability and server reservation concurrency ───────────────────

IMAGE_ID = "sha256:" + "a" * 64


@pytest_asyncio.fixture
async def committed_plan_launch_world():
    """Committed plans/environment/owner for independent reservation sessions."""
    marker = uuid_mod.uuid4().hex
    owner_id, plan_id, fallback_id, environment_id, revision_id = (
        uuid_mod.uuid4(),
        uuid_mod.uuid4(),
        uuid_mod.uuid4(),
        uuid_mod.uuid4(),
        uuid_mod.uuid4(),
    )
    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            User(
                id=owner_id,
                username=f"plan_{marker}",
                email=f"{marker}@example.test",
                role="user",
                is_active=True,
                nuke_balance=100,
            )
        )
        db.add(
            ServerPlan(
                id=plan_id,
                name=f"concurrent-plan-{marker}",
                slug=f"concurrent-plan-{marker}",
                cpu_limit=1.0,
                memory_limit="1g",
                disk_limit="2g",
                gpu_limit=0,
                cost_per_hour=0,
                max_servers_per_user=5,
                allow_servers=True,
                allow_batch_jobs=True,
                is_active=True,
                is_public=True,
                visible_to_roles=["user"],
            )
        )
        db.add(
            ServerPlan(
                id=fallback_id,
                name=f"concurrent-fallback-{marker}",
                slug=f"concurrent-fallback-{marker}",
                cpu_limit=1.0,
                memory_limit="1g",
                disk_limit="2g",
                gpu_limit=0,
                cost_per_hour=0,
                max_servers_per_user=5,
                allow_servers=True,
                allow_batch_jobs=True,
                is_active=True,
                is_public=True,
                visible_to_roles=["user"],
            )
        )
        db.add(
            EnvironmentTemplate(
                id=environment_id,
                name=f"concurrent-env-{marker}",
                slug=f"concurrent-env-{marker}",
                image="approved:latest",
                is_active=True,
                is_public=True,
            )
        )
        await db.flush()
        db.add(
            EnvironmentRevision(
                id=revision_id,
                template_id=environment_id,
                fingerprint=uuid_mod.uuid4().hex * 2,
                template_fingerprint=uuid_mod.uuid4().hex * 2,
                configuration={},
                runtime_identity={
                    "requested_reference": "approved:latest",
                    "local_id": IMAGE_ID,
                    "repository_digests": [],
                    "os": "linux",
                    "architecture": "amd64",
                    "registry_verified": False,
                },
            )
        )
        db.add(
            ResourceQuota(
                user_id=owner_id,
                max_cpu_total=8,
                max_memory_total="16g",
                max_disk_total="100g",
                max_servers_total=5,
                max_gpu_total=0,
            )
        )
    world = SimpleNamespace(
        owner_id=owner_id,
        username=f"plan_{marker}",
        plan_id=plan_id,
        fallback_id=fallback_id,
        environment_id=environment_id,
        revision_id=revision_id,
    )
    try:
        yield world
    finally:
        async with AsyncSession(test_engine) as cleanup, cleanup.begin():
            await cleanup.execute(delete(ServerQueue).where(ServerQueue.user_id == owner_id))
            await cleanup.execute(
                delete(VolumeOperation).where(VolumeOperation.owner_id == owner_id)
            )
            await cleanup.execute(delete(Server).where(Server.user_id == owner_id))
            await cleanup.execute(delete(Volume).where(Volume.owner_id == owner_id))
            await cleanup.execute(delete(ResourceQuota).where(ResourceQuota.user_id == owner_id))
            await cleanup.execute(
                delete(EnvironmentRevision).where(
                    EnvironmentRevision.template_id == world.environment_id
                )
            )
            await cleanup.execute(
                delete(EnvironmentTemplate).where(EnvironmentTemplate.id == world.environment_id)
            )
            for plan_id in (world.plan_id, world.fallback_id):
                await cleanup.execute(delete(ServerPlan).where(ServerPlan.id == plan_id))
            await cleanup.execute(delete(User).where(User.id == owner_id))


def launch_request(world, *, name="concurrent-launch"):
    return normalize_launch_request(
        {
            "name": name,
            "plan_id": str(world.plan_id),
            "environment_id": str(world.environment_id),
            "volume_mounts": [
                {
                    "volume_id": "",
                    "mount_path": f"/home/{world.username}",
                    "mode": "read_write",
                    "max_size_bytes": 1024**3,
                }
            ],
        },
        username=world.username,
    )


async def run_reservation(world, request, holder, *, queue_id=None):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        holder["session"] = db
        try:
            return await ServerLaunchService(db, SimpleNamespace()).reserve(
                world.owner_id,
                request,
                world.revision_id,
                queue_id=queue_id,
            )
        except LaunchError as exc:
            return exc


async def run_disable(world, holder):
    async with AsyncSession(test_engine) as db:
        holder["session"] = db
        try:
            await PlanService(db).update_plan(str(world.plan_id), allow_servers=False)
            return "disabled"
        except HTTPException as exc:
            return exc


@pytest_asyncio.fixture
async def stopped_server_world(committed_plan_launch_world):
    world = committed_plan_launch_world
    world.server_id = uuid_mod.uuid4()
    world.original_volume = uuid_mod.uuid4()
    world.executor_id = uuid_mod.uuid4()
    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            Volume(
                id=world.original_volume,
                name=f"original-{world.original_volume}",
                display_name="Original Data",
                owner_id=world.owner_id,
                max_size_bytes=1024**3,
                labels={"keep": "original"},
                status="active",
            )
        )
        await db.flush()
        db.add(
            Server(
                id=world.server_id,
                name="original-server",
                user_id=world.owner_id,
                plan_id=world.fallback_id,
                environment_id=world.environment_id,
                volume_id=world.original_volume,
                status="stopped",
                allocated_cpu=1,
                allocated_memory="1g",
                allocated_disk="2g",
            )
        )
        await db.flush()
        db.add(
            ServerVolume(
                server_id=world.server_id,
                volume_id=world.original_volume,
                mount_path=f"/home/{world.username}",
                mode="read_write",
                is_primary=True,
            )
        )
    try:
        yield world
    finally:
        async with AsyncSession(test_engine) as db, db.begin():
            await db.execute(
                delete(WorkerHeartbeat).where(WorkerHeartbeat.executor_id == world.executor_id)
            )


def offline_driver():
    volumes = {}

    async def ensure_volume(name, *, labels):
        volumes[name] = {"Name": name, "Labels": labels}

    async def delete_volume(name):
        volumes.pop(name)

    return SimpleNamespace(
        volumes=volumes,
        ensure_volume=AsyncMock(side_effect=ensure_volume),
        get_volume=AsyncMock(side_effect=volumes.get),
        delete_volume=AsyncMock(side_effect=delete_volume),
        list_containers=AsyncMock(return_value=[]),
    )


async def move_stopped_server(world, driver):
    request = launch_request(world, name="moved-server")
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        try:
            return await ServerLifecycleService(db, driver).update(
                world.server_id,
                {
                    "name": request.name,
                    "plan_id": str(request.plan_id),
                    "volume_mounts": [
                        mount.model_dump(mode="json") for mount in request.volume_mounts
                    ],
                },
            )
        except LaunchError as error:
            return error


async def assert_offline_move_state(world, *, moved, reason=None):
    async with AsyncSession(test_engine) as db:
        server = await db.get(Server, world.server_id)
        operation = await db.scalar(
            select(ServerLaunchOperation).where(ServerLaunchOperation.server_id == world.server_id)
        )
        links = (
            await db.scalars(select(ServerVolume).where(ServerVolume.server_id == world.server_id))
        ).all()
        assert len(links) == 1 and links[0].volume_id == server.volume_id
        assert server.status == "stopped"
        assert (
            await db.scalar(
                select(VolumeOperation).where(
                    VolumeOperation.operation_id == operation.id,
                    VolumeOperation.state.in_(ACTIVE_STATES),
                )
            )
            is None
        )
        volumes = (await db.scalars(select(Volume).where(Volume.owner_id == world.owner_id))).all()
        assert len(volumes) == (2 if moved else 1)
        if moved:
            assert server.plan_id == world.plan_id
            assert server.name == "moved-server"
            assert server.volume_id != world.original_volume
            assert operation.state == "succeeded"
        else:
            assert server.plan_id == world.fallback_id
            assert server.name == "original-server"
            assert server.volume_id == world.original_volume
            assert server.allocated_cpu == 1
            assert server.allocated_memory == "1g"
            assert server.allocated_disk == "2g"
            assert volumes[0].labels == {"keep": "original"}
            assert operation.state == "failed"
            assert operation.reason_code == reason


class TestPlanAvailabilityConcurrency:
    @pytest.mark.asyncio
    async def test_disable_waits_and_wins_against_reservation(
        self, committed_plan_launch_world, monkeypatch
    ):
        import app.services.server_launch_service as launch_module

        world = committed_plan_launch_world
        request = launch_request(world)
        disable_db: dict[str, AsyncSession] = {}
        reserve_db: dict[str, AsyncSession] = {}
        disable_commit_ready = asyncio.Event()
        reserve_at_lock = asyncio.Event()
        real_acquire = launch_module.acquire_admission_lock
        real_commit = AsyncSession.commit

        async def acquire(db):
            if db is reserve_db.get("session"):
                reserve_at_lock.set()
            await real_acquire(db)

        async def commit(session):
            if session is disable_db.get("session"):
                disable_commit_ready.set()
                await asyncio.wait_for(reserve_at_lock.wait(), timeout=5)
            await real_commit(session)

        monkeypatch.setattr(launch_module, "acquire_admission_lock", acquire)
        monkeypatch.setattr(AsyncSession, "commit", commit)

        disable_task = asyncio.create_task(run_disable(world, disable_db))
        await asyncio.wait_for(disable_commit_ready.wait(), timeout=5)
        reserve_task = asyncio.create_task(run_reservation(world, request, reserve_db))
        try:
            disabled, reservation = await asyncio.wait_for(
                asyncio.gather(disable_task, reserve_task), timeout=10
            )
        finally:
            disable_db.clear()
            reserve_db.clear()

        assert disabled == "disabled"
        assert isinstance(reservation, LaunchError)
        assert reservation.code == "configuration_changed"

        async with AsyncSession(test_engine) as verify:
            plan = await verify.get(ServerPlan, world.plan_id, populate_existing=True)
            fallback = await verify.get(ServerPlan, world.fallback_id, populate_existing=True)
            servers = (
                await verify.scalars(select(Server).where(Server.user_id == world.owner_id))
            ).all()
        assert plan.allow_servers is False
        assert plan.allow_batch_jobs is True
        assert servers == []
        # The last-usable-plan guard and the untouched catalog entry survive.
        assert fallback.is_active is True
        assert fallback.is_public is True
        assert fallback.allow_servers is True
        assert fallback.allow_batch_jobs is True

    @pytest.mark.asyncio
    async def test_reservation_wins_and_disable_is_refused(
        self, committed_plan_launch_world, monkeypatch
    ):
        import app.services.plan_service as plan_module

        world = committed_plan_launch_world
        request = launch_request(world)
        disable_db: dict[str, AsyncSession] = {}
        reserve_db: dict[str, AsyncSession] = {}
        reservation_in_lock = asyncio.Event()
        release_reservation = asyncio.Event()
        disable_at_lock = asyncio.Event()
        real_policy = ServerLaunchService._policy
        real_acquire = plan_module.acquire_admission_lock

        async def policy(self, owner_id, request):
            if self.db is reserve_db.get("session") and not reservation_in_lock.is_set():
                reservation_in_lock.set()
                await asyncio.wait_for(release_reservation.wait(), timeout=5)
            return await real_policy(self, owner_id, request)

        async def acquire(db):
            if db is disable_db.get("session"):
                disable_at_lock.set()
            await real_acquire(db)

        monkeypatch.setattr(ServerLaunchService, "_policy", policy)
        monkeypatch.setattr(plan_module, "acquire_admission_lock", acquire)

        reserve_task = asyncio.create_task(run_reservation(world, request, reserve_db))
        await asyncio.wait_for(reservation_in_lock.wait(), timeout=5)
        disable_task = asyncio.create_task(run_disable(world, disable_db))
        await asyncio.wait_for(disable_at_lock.wait(), timeout=5)
        release_reservation.set()
        try:
            reservation, refused = await asyncio.wait_for(
                asyncio.gather(reserve_task, disable_task), timeout=10
            )
        finally:
            disable_db.clear()
            reserve_db.clear()

        assert isinstance(reservation, LaunchReservation)
        assert isinstance(refused, HTTPException)
        assert refused.status_code == 409
        assert "servers use this plan" in str(refused.detail)

        async with AsyncSession(test_engine) as verify:
            plan = await verify.get(ServerPlan, world.plan_id, populate_existing=True)
            fallback = await verify.get(ServerPlan, world.fallback_id, populate_existing=True)
            servers = (
                await verify.scalars(select(Server).where(Server.user_id == world.owner_id))
            ).all()
        assert plan.allow_servers is True
        assert plan.allow_batch_jobs is True
        assert len(servers) == 1
        assert servers[0].plan_id == world.plan_id
        assert servers[0].status == "starting"
        assert fallback.allow_servers is True
        assert fallback.allow_batch_jobs is True

    @pytest.mark.asyncio
    async def test_queued_launch_rechecks_disabled_plan_under_admission(
        self, committed_plan_launch_world, monkeypatch
    ):
        from app.config import settings

        world = committed_plan_launch_world
        request = launch_request(world)
        monkeypatch.setattr(settings, "resource_pool_cpu", 0.1)

        queued_holder: dict[str, AsyncSession] = {}
        queued = await run_reservation(world, request, queued_holder)
        assert isinstance(queued, QueuedServerResponse)
        queued_holder.clear()

        assert await run_disable(world, {}) == "disabled"

        dispatch_holder: dict[str, AsyncSession] = {}
        refused = await run_reservation(world, request, dispatch_holder, queue_id=queued.queue_id)
        dispatch_holder.clear()
        assert isinstance(refused, LaunchError)
        assert refused.code == "configuration_changed"

        async with AsyncSession(test_engine) as verify:
            servers = (
                await verify.scalars(select(Server).where(Server.user_id == world.owner_id))
            ).all()
            queue = await verify.get(ServerQueue, queued.queue_id, populate_existing=True)
        assert servers == []
        assert queue.status == "pending"

    @pytest.mark.parametrize("disable_first", [True, False])
    @pytest.mark.asyncio
    async def test_stopped_move_and_disable_serialize(
        self, stopped_server_world, monkeypatch, disable_first
    ):
        world = stopped_server_world
        driver = offline_driver()
        at_barrier, release = asyncio.Event(), asyncio.Event()
        real_ready = ServerLifecycleService._record_offline_volumes_ready
        real_policy = ServerLifecycleService._policy
        policy_calls = 0

        async def staged(self, *args):
            await real_ready(self, *args)
            if disable_first:
                at_barrier.set()
                await asyncio.wait_for(release.wait(), timeout=5)

        async def policy(self, *args):
            nonlocal policy_calls
            policy_calls += 1
            if policy_calls == 2 and not disable_first:
                at_barrier.set()
                await asyncio.wait_for(release.wait(), timeout=5)
            return await real_policy(self, *args)

        monkeypatch.setattr(ServerLifecycleService, "_record_offline_volumes_ready", staged)
        monkeypatch.setattr(ServerLifecycleService, "_policy", policy)
        moving = asyncio.create_task(move_stopped_server(world, driver))
        try:
            await asyncio.wait_for(at_barrier.wait(), timeout=5)
            if disable_first:
                disabled = await run_disable(world, {})
                release.set()
            else:
                import app.services.plan_service as plan_module

                acquire_admission_lock = plan_module.acquire_admission_lock
                disable_reached_lock = asyncio.Event()

                async def acquire(db):
                    disable_reached_lock.set()
                    await acquire_admission_lock(db)

                monkeypatch.setattr(plan_module, "acquire_admission_lock", acquire)
                disabling = asyncio.create_task(run_disable(world, {}))
                await asyncio.wait_for(disable_reached_lock.wait(), timeout=5)
                release.set()
                disabled = await asyncio.wait_for(disabling, timeout=5)
            moved = await asyncio.wait_for(moving, timeout=5)
        finally:
            release.set()
            if not moving.done():
                moving.cancel()
                await asyncio.gather(moving, return_exceptions=True)

        if disable_first:
            assert disabled == "disabled"
            assert isinstance(moved, LaunchError) and moved.code == "configuration_changed"
            assert driver.volumes == {}
        else:
            assert isinstance(moved, Server)
            assert isinstance(disabled, HTTPException) and disabled.status_code == 409
            assert len(driver.volumes) == 1
        await assert_offline_move_state(
            world, moved=not disable_first, reason="configuration_changed"
        )

    @pytest.mark.asyncio
    async def test_interrupted_stopped_move_recovery_discards_staging(
        self, stopped_server_world, monkeypatch
    ):
        from app.services import server_lifecycle_service

        world = stopped_server_world
        driver = offline_driver()
        real_ready = ServerLifecycleService._record_offline_volumes_ready

        async def interrupted(self, *args):
            await real_ready(self, *args)
            raise asyncio.CancelledError

        monkeypatch.setattr(ServerLifecycleService, "_record_offline_volumes_ready", interrupted)
        monkeypatch.setattr(
            server_lifecycle_service, "current_executor_id", lambda: world.executor_id
        )
        with pytest.raises(asyncio.CancelledError):
            await move_stopped_server(world, driver)
        assert len(driver.volumes) == 1
        assert await run_disable(world, {}) == "disabled"
        async with AsyncSession(test_engine) as db, db.begin():
            operation = await db.scalar(
                select(ServerLaunchOperation).where(
                    ServerLaunchOperation.server_id == world.server_id
                )
            )
            operation_id = operation.id
            db.add(
                WorkerHeartbeat(
                    executor_id=world.executor_id,
                    hostname="test-executor",
                    pid=1,
                    schema_version="test",
                    state="stopped",
                )
            )
        async with AsyncSession(test_engine) as db:
            decision = await ReconciliationService(db, driver).inspect("launch", operation_id)
            assert decision.terminal_state is TerminalState.FAILED
            finalizer = OperationFinalizer(db, driver)
            assert await finalizer.finalize(decision) is True
            assert await finalizer.finalize(decision) is False
        assert driver.volumes == {}
        await assert_offline_move_state(world, moved=False, reason=decision.reason_code)

    @pytest.mark.parametrize("mutation", ["disable", "deactivate", "delete"])
    @pytest.mark.asyncio
    async def test_runtime_replacement_pins_target_until_resolved(
        self, stopped_server_world, mutation
    ):
        world = stopped_server_world
        async with AsyncSession(test_engine) as db, db.begin():
            operation = await create_operation(
                db,
                server_id=world.server_id,
                owner_id=world.owner_id,
                action="update",
                username=world.username,
                resources={},
                request_payload=launch_request(world).model_dump(mode="json"),
                generation=2,
                revision_id=world.revision_id,
                previous_status="running",
            )
            identifier, fence = operation.id, operation.fencing_token
            await claim_operation(db, identifier, fence)

        async def mutate_plan(db):
            service = PlanService(db)
            if mutation == "deactivate":
                return await service.deactivate_plan(str(world.plan_id))
            if mutation == "delete":
                return await service.delete_plan(str(world.plan_id))
            return await service.update_plan(str(world.plan_id), allow_servers=False)

        async with AsyncSession(test_engine) as db:
            with pytest.raises(HTTPException) as blocked:
                await mutate_plan(db)
            assert blocked.value.status_code == 409
            assert "servers use this plan" in str(blocked.value.detail)

        async with AsyncSession(test_engine) as db, db.begin():
            await finish_operation(db, identifier, fence, "failed", executor_terminated=True)

        async with AsyncSession(test_engine) as db:
            await mutate_plan(db)
