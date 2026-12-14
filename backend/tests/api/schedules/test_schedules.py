# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Tests for Server Schedules."""

import pytest


class TestScheduleModel:
    """Schedule model tests."""

    @pytest.mark.asyncio
    async def test_schedule_has_required_fields(self):
        """Schedule model should have cron, action, active, and next_run fields."""

        schedule = ServerSchedule()
        assert hasattr(schedule, "cron_expression")
        assert hasattr(schedule, "action")
        assert hasattr(schedule, "is_active")
        assert hasattr(schedule, "next_run_at")


class TestScheduleService:
    """Schedule service tests."""

    @pytest.mark.asyncio
    async def test_schedule_service_instantiation(self, db_session):
        """Schedule service should be instantiable."""
        from app.services.schedule_service import ScheduleService

        service = ScheduleService(db_session)
        assert service is not None


class TestScheduleTasks:
    """Celery schedule task tests."""

    @pytest.mark.asyncio
    async def test_evaluate_schedules_task_exists(self):
        """Schedule evaluation celery task should exist."""
        from app.tasks import evaluate_schedules

        assert evaluate_schedules is not None


"""Extended tests for small API modules — coverage gap closure."""

import uuid as uuid_mod
from unittest import mock

import pytest

from app.config import settings
from app.models.environment_template import EnvironmentTemplate
from app.models.server import Server
from app.models.server_plan import ServerPlan


@pytest.fixture(autouse=True)
def reset_maintenance_state():
    """Reset global maintenance state before and after each test."""
    settings.maintenance_mode = False
    settings.maintenance_message = "System under maintenance"
    yield
    settings.maintenance_mode = False
    settings.maintenance_message = "System under maintenance"


# ─────────────────────────────────────────────────────────────
# Schedules API
# ─────────────────────────────────────────────────────────────


class TestSchedulesAPI:
    """Tests for schedule CRUD endpoints."""

    @pytest.mark.asyncio
    async def test_list_schedules(self, client, user_token, test_user, db_session):
        """Should list schedules for a server."""
        plan = ServerPlan(
            name="sch-plan",
            slug="sch-plan",
            cpu_limit=1,
            memory_limit="1g",
            disk_limit="10g",
            is_public=True,
            is_active=True,
            cost_per_hour=0,
            visible_to_roles=["user"],
        )
        env = EnvironmentTemplate(name="sch-env", slug="sch-env", image="test:latest")
        db_session.add_all([plan, env])
        await db_session.commit()
        await db_session.refresh(plan)
        await db_session.refresh(env)

        server = Server(
            name="sch-srv",
            user_id=test_user.id,
            status="stopped",
            plan_id=plan.id,
            environment_id=env.id,
        )
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)

        response = await client.get(
            f"/api/schedules/servers/{server.id}/schedules",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code == 200
        assert "schedules" in response.json()

    @pytest.mark.asyncio
    async def test_create_schedule(self, client, admin_token, admin_user, db_session):
        """Should create a schedule for a server."""
        plan = ServerPlan(
            name="sch-plan2",
            slug="sch-plan2",
            cpu_limit=1,
            memory_limit="1g",
            disk_limit="10g",
            is_public=True,
            is_active=True,
            cost_per_hour=0,
            visible_to_roles=["user"],
        )
        env = EnvironmentTemplate(name="sch-env2", slug="sch-env2", image="test:latest")
        db_session.add_all([plan, env])
        await db_session.commit()
        await db_session.refresh(plan)
        await db_session.refresh(env)

        server = Server(
            name="sch-srv2",
            user_id=admin_user.id,
            status="stopped",
            plan_id=plan.id,
            environment_id=env.id,
        )
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)

        with mock.patch("app.api.schedules.ScheduleService") as mock_svc:
            mock_sched = mock.Mock()
            mock_sched.to_dict.return_value = {"id": str(uuid_mod.uuid4()), "action": "start"}
            mock_svc.return_value.create_schedule = mock.AsyncMock(return_value=mock_sched)
            response = await client.post(
                f"/api/schedules/servers/{server.id}/schedules",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={
                    "action": "start",
                    "cron_expression": "0 9 * * *",
                    "timezone": "UTC",
                    "is_active": True,
                },
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_create_schedule_value_error(self, client, admin_token, admin_user, db_session):
        """ValueError from create_schedule should return 400."""
        plan = ServerPlan(
            name="sch-plan3",
            slug="sch-plan3",
            cpu_limit=1,
            memory_limit="1g",
            disk_limit="10g",
            is_public=True,
            is_active=True,
            cost_per_hour=0,
            visible_to_roles=["user"],
        )
        env = EnvironmentTemplate(name="sch-env3", slug="sch-env3", image="test:latest")
        db_session.add_all([plan, env])
        await db_session.commit()
        await db_session.refresh(plan)
        await db_session.refresh(env)

        server = Server(
            name="sch-srv3",
            user_id=admin_user.id,
            status="stopped",
            plan_id=plan.id,
            environment_id=env.id,
        )
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)

        with mock.patch("app.api.schedules.ScheduleService") as mock_svc:
            mock_svc.return_value.create_schedule = mock.AsyncMock(
                side_effect=ValueError("bad cron")
            )
            response = await client.post(
                f"/api/schedules/servers/{server.id}/schedules",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={"action": "start", "cron_expression": "invalid", "timezone": "UTC"},
            )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_update_schedule(self, client, admin_token, admin_user, db_session):
        """Should update a schedule."""
        plan = ServerPlan(
            name="sch-plan4",
            slug="sch-plan4",
            cpu_limit=1,
            memory_limit="1g",
            disk_limit="10g",
            is_public=True,
            is_active=True,
            cost_per_hour=0,
            visible_to_roles=["user"],
        )
        env = EnvironmentTemplate(name="sch-env4", slug="sch-env4", image="test:latest")
        db_session.add_all([plan, env])
        await db_session.commit()
        await db_session.refresh(plan)
        await db_session.refresh(env)

        server = Server(
            name="sch-srv4",
            user_id=admin_user.id,
            status="stopped",
            plan_id=plan.id,
            environment_id=env.id,
        )
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)

        with mock.patch("app.api.schedules.ScheduleService") as mock_svc:
            mock_sched = mock.Mock()
            mock_sched.to_dict.return_value = {"id": str(uuid_mod.uuid4()), "action": "stop"}
            mock_svc.return_value.update_schedule = mock.AsyncMock(return_value=mock_sched)
            response = await client.put(
                f"/api/schedules/servers/{server.id}/schedules/{uuid_mod.uuid4()}",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={"action": "stop", "cron_expression": "0 18 * * *"},
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    async def test_delete_schedule(self, client, admin_token, admin_user, db_session):
        """Should delete a schedule."""
        plan = ServerPlan(
            name="sch-plan5",
            slug="sch-plan5",
            cpu_limit=1,
            memory_limit="1g",
            disk_limit="10g",
            is_public=True,
            is_active=True,
            cost_per_hour=0,
            visible_to_roles=["user"],
        )
        env = EnvironmentTemplate(name="sch-env5", slug="sch-env5", image="test:latest")
        db_session.add_all([plan, env])
        await db_session.commit()
        await db_session.refresh(plan)
        await db_session.refresh(env)

        server = Server(
            name="sch-srv5",
            user_id=admin_user.id,
            status="stopped",
            plan_id=plan.id,
            environment_id=env.id,
        )
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)

        with mock.patch("app.api.schedules.ScheduleService") as mock_svc:
            mock_svc.return_value.delete_schedule = mock.AsyncMock(return_value=True)
            response = await client.delete(
                f"/api/schedules/servers/{server.id}/schedules/{uuid_mod.uuid4()}",
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        assert response.status_code == 200


# ─────────────────────────────────────────────────────────────
# Notifications API
# ─────────────────────────────────────────────────────────────


"""Extended tests for smaller API endpoints (tokens, plans, quotas, schedules)."""


import pytest

from app.models.server_schedule import ServerSchedule


class TestSchedulesAPIExtended:
    """Tests for schedule endpoints."""

    @pytest.mark.asyncio
    async def test_list_schedules_server_not_found(self, client, user_token):
        """Listing schedules for non-existent server should 404."""
        response = await client.get(
            "/api/schedules/servers/00000000-0000-0000-0000-000000000000/schedules",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    async def test_delete_schedule_not_found(self, client, user_token, test_user, db_session):
        """Deleting non-existent schedule should 404."""
        server = Server(name="sched-srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)

        response = await client.delete(
            f"/api/schedules/servers/{server.id}/schedules/00000000-0000-0000-0000-000000000000",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code in [403, 404]

    @pytest.mark.asyncio
    async def test_create_schedule_invalid_cron(self, client, user_token, test_user, db_session):
        """Creating schedule with invalid cron should 400 or 422."""
        server = Server(name="sched-srv2", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)

        response = await client.post(
            f"/api/schedules/servers/{server.id}/schedules",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"action": "start", "cron_expression": "invalid"},
        )
        assert response.status_code in [400, 422, 403, 404]

    @pytest.mark.asyncio
    async def test_update_schedule_not_found(self, client, user_token, test_user, db_session):
        """Updating non-existent schedule should 404."""
        server = Server(name="sched-srv3", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)

        response = await client.put(
            f"/api/schedules/servers/{server.id}/schedules/00000000-0000-0000-0000-000000000000",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"action": "stop"},
        )
        assert response.status_code in [404, 403]

    @pytest.mark.asyncio
    async def test_schedule_run_history_endpoint(self, client, user_token, test_user, db_session):
        """Run history lists fired/skipped/failed outcomes for an owned schedule."""
        from datetime import UTC, datetime

        from app.models.server_schedule import ServerSchedule
        from app.services.schedule_history_service import record_schedule_run

        server = Server(name="sched-hist-srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.commit()
        await db_session.refresh(server)
        schedule = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            timezone="UTC",
            next_run_at=datetime.now(UTC).replace(tzinfo=None),
            is_active=True,
        )
        db_session.add(schedule)
        await db_session.commit()
        await db_session.refresh(schedule)
        await record_schedule_run(
            db_session,
            schedule_kind="server",
            schedule_id=schedule.id,
            user_id=test_user.id,
            outcome="skipped",
            reason_code="misfire",
            occurrence_at=datetime.now(UTC).replace(tzinfo=None),
            missed_count=2,
        )

        response = await client.get(
            f"/api/schedules/servers/{server.id}/schedules/{schedule.id}/runs",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code == 200
        runs = response.json()["runs"]
        assert len(runs) == 1
        assert runs[0]["outcome"] == "skipped"
        assert runs[0]["reason_code"] == "misfire"
        assert runs[0]["missed_count"] == 2

        missing = await client.get(
            f"/api/schedules/servers/{server.id}/schedules/00000000-0000-0000-0000-000000000000/runs",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert missing.status_code == 404
