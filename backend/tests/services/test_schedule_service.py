# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Tests for ScheduleService business logic."""

import uuid as uuid_mod
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, Mock, patch

import pytest

from app.models.server import Server
from app.models.server_schedule import ServerSchedule
from app.services.schedule_service import ScheduleService, _get_next_run, _validate_cron


class TestCronHelpers:
    """Tests for cron helper functions."""

    def test_validate_cron_valid(self):
        """Should not raise for valid cron."""
        _validate_cron("0 9 * * *")

    def test_validate_cron_invalid(self):
        """Should raise ValueError for invalid cron."""
        with pytest.raises(ValueError):
            _validate_cron("not-a-cron")

    def test_get_next_run(self):
        """Should return a future datetime."""
        next_run = _get_next_run("0 9 * * *")
        assert isinstance(next_run, datetime)
        assert next_run > datetime.now(UTC).replace(tzinfo=None)


class TestScheduleServiceGet:
    """Tests for get_schedules_for_server."""

    @pytest.mark.asyncio
    async def test_get_schedules_empty(self, db_session):
        """Should return empty list for server with no schedules."""
        service = ScheduleService(db_session)
        result = await service.get_schedules_for_server(str(uuid_mod.uuid4()))
        assert result == []

    @pytest.mark.asyncio
    async def test_get_schedules_for_server(self, db_session, test_user):
        """Should return schedules for server."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        result = await service.get_schedules_for_server(str(server.id))
        assert len(result) == 1
        assert result[0]["action"] == "start"

    @pytest.mark.asyncio
    async def test_get_schedules_filtered_by_user(self, db_session, test_user, admin_user):
        """Should filter schedules by user_id."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        result = await service.get_schedules_for_server(str(server.id), user_id=str(admin_user.id))
        assert result == []


class TestScheduleServiceCreate:
    """Tests for create_schedule."""

    @pytest.mark.asyncio
    async def test_create_schedule_success(self, db_session, test_user):
        """Should create a schedule."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.commit()

        service = ScheduleService(db_session)
        schedule = await service.create_schedule(
            str(server.id), str(test_user.id), action="start", cron_expression="0 9 * * *"
        )
        assert schedule.action == "start"
        assert schedule.cron_expression == "0 9 * * *"
        assert schedule.next_run_at is not None

    @pytest.mark.asyncio
    async def test_create_schedule_invalid_action(self, db_session, test_user):
        """Should reject invalid action."""
        service = ScheduleService(db_session)
        with pytest.raises(ValueError) as exc_info:
            await service.create_schedule(
                str(uuid_mod.uuid4()),
                str(test_user.id),
                action="delete",
                cron_expression="0 9 * * *",
            )
        assert "Invalid action" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_create_schedule_invalid_cron(self, db_session, test_user):
        """Should reject invalid cron."""
        service = ScheduleService(db_session)
        with pytest.raises(ValueError):
            await service.create_schedule(
                str(uuid_mod.uuid4()), str(test_user.id), action="start", cron_expression="invalid"
            )


class TestScheduleServiceUpdate:
    """Tests for update_schedule."""

    @pytest.mark.asyncio
    async def test_update_schedule_action(self, db_session, test_user):
        """Should update schedule action."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        updated = await service.update_schedule(str(sched.id), str(test_user.id), action="stop")
        assert updated.action == "stop"

    @pytest.mark.asyncio
    async def test_update_schedule_cron(self, db_session, test_user):
        """Should update cron and recalculate next_run."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        updated = await service.update_schedule(
            str(sched.id), str(test_user.id), cron_expression="0 18 * * *"
        )
        assert updated.cron_expression == "0 18 * * *"
        assert updated.next_run_at is not None

    @pytest.mark.asyncio
    async def test_update_schedule_not_found(self, db_session, test_user):
        """Should raise when schedule not found."""
        service = ScheduleService(db_session)
        with pytest.raises(ValueError) as exc_info:
            await service.update_schedule(str(uuid_mod.uuid4()), str(test_user.id), action="stop")
        assert "not found" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_update_schedule_invalid_action(self, db_session, test_user):
        """Should reject invalid action."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        with pytest.raises(ValueError):
            await service.update_schedule(str(sched.id), str(test_user.id), action="invalid")

    @pytest.mark.asyncio
    async def test_update_schedule_toggle_active(self, db_session, test_user):
        """Should toggle is_active."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
            is_active=True,
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        updated = await service.update_schedule(str(sched.id), str(test_user.id), is_active=False)
        assert updated.is_active is False


class TestScheduleServiceDelete:
    """Tests for delete_schedule."""

    @pytest.mark.asyncio
    async def test_delete_schedule_success(self, db_session, test_user):
        """Should delete schedule."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        result = await service.delete_schedule(str(sched.id), str(test_user.id))
        assert result is True

    @pytest.mark.asyncio
    async def test_delete_schedule_not_found(self, db_session, test_user):
        """Should return False when schedule not found."""
        service = ScheduleService(db_session)
        result = await service.delete_schedule(str(uuid_mod.uuid4()), str(test_user.id))
        assert result is False


class TestScheduleServiceDue:
    """Tests for get_due_schedules."""

    @pytest.mark.asyncio
    async def test_get_due_schedules_empty(self, db_session):
        """Should return empty when no schedules are due."""
        service = ScheduleService(db_session)
        result = await service.get_due_schedules()
        assert result == []

    @pytest.mark.asyncio
    async def test_get_due_schedules_returns_due(self, db_session, test_user):
        """Should return schedules that are due."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5),
            is_active=True,
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        result = await service.get_due_schedules()
        assert len(result) == 1
        assert result[0].action == "start"

    @pytest.mark.asyncio
    async def test_get_due_schedules_skips_future(self, db_session, test_user):
        """Should not return future schedules."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1),
            is_active=True,
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        result = await service.get_due_schedules()
        assert result == []

    @pytest.mark.asyncio
    async def test_get_due_schedules_skips_inactive(self, db_session, test_user):
        """Should not return inactive schedules."""
        server = Server(name="srv", user_id=test_user.id, status="stopped")
        db_session.add(server)
        await db_session.flush()

        sched = ServerSchedule(
            server_id=server.id,
            user_id=test_user.id,
            action="start",
            cron_expression="0 9 * * *",
            next_run_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=5),
            is_active=False,
        )
        db_session.add(sched)
        await db_session.commit()

        service = ScheduleService(db_session)
        result = await service.get_due_schedules()
        assert result == []


@pytest.fixture
def schedule_inputs(db_session, test_user):
    owner_id = test_user.id

    async def create(action="start", status="stopped", container_id="old-container", plan_id=None):
        server = Server(
            name=f"scheduled-{uuid_mod.uuid4().hex}",
            user_id=owner_id,
            status=status,
            container_id=container_id,
            plan_id=plan_id,
        )
        db_session.add(server)
        await db_session.flush()
        schedule = ServerSchedule(
            server_id=server.id,
            user_id=owner_id,
            action=action,
            cron_expression="0 9 * * *",
            timezone="UTC",
            next_run_at=datetime.now(UTC).replace(tzinfo=None),
            is_active=True,
        )
        db_session.add(schedule)
        await db_session.commit()
        return server.id, schedule.id, owner_id, schedule

    return create


class TestScheduleServiceExecute:
    @pytest.mark.asyncio
    async def test_missing_server_disables_schedule(self, db_session, schedule_inputs):
        _, schedule_id, _, schedule = await schedule_inputs()
        result = Mock()
        result.scalar_one_or_none.return_value = None
        with patch.object(db_session, "execute", AsyncMock(return_value=result)):
            outcome = await ScheduleService(db_session).execute_schedule(schedule)
        assert outcome == {"success": False, "error": "Server not found"}
        stored = await db_session.get(ServerSchedule, schedule_id, populate_existing=True)
        assert not stored.is_active

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "action,initial,expected",
        [
            ("start", "stopped", "running"),
            ("stop", "running", "stopped"),
            ("restart", "running", "running"),
            # Paused semantics: start resumes, stop releases, restart
            # unpauses then restarts.
            ("start", "paused", "running"),
            ("stop", "paused", "stopped"),
            ("restart", "paused", "running"),
        ],
    )
    async def test_actions_use_guarded_boundary_and_close_driver(
        self, db_session, schedule_inputs, action, initial, expected
    ):
        from types import SimpleNamespace

        from sqlalchemy import select

        from app.models.notification import Notification

        server_id, schedule_id, owner_id, schedule = await schedule_inputs(action, initial)
        runtime = SimpleNamespace(close=AsyncMock())

        async def perform(id_, owner_id=None):
            assert id_ == server_id
            # Shared lifecycle expires all read-only identities before admission.
            await db_session.rollback()
            server = await db_session.get(Server, id_, populate_existing=True)
            server.status = expected
            server.container_id = None if expected == "stopped" else "new-container"
            await db_session.commit()
            return server

        lifecycle = Mock(
            start=AsyncMock(side_effect=perform), restart=AsyncMock(side_effect=perform)
        )
        termination = Mock(stop=AsyncMock(side_effect=perform))
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch("app.services.schedule_service.ServerLifecycleService", return_value=lifecycle),
            patch(
                "app.services.schedule_service.ServerTerminationService", return_value=termination
            ),
            patch("app.services.schedule_service.broadcast_server_status_change", AsyncMock()),
        ):
            outcome = await ScheduleService(db_session).execute_schedule(schedule)
        assert outcome["success"] is True
        boundary = termination.stop if action == "stop" else getattr(lifecycle, action)
        if action == "stop":
            boundary.assert_awaited_once_with(server_id, owner_id)
        else:
            boundary.assert_awaited_once_with(server_id, owner_id=owner_id)
        stored = await db_session.get(ServerSchedule, schedule_id, populate_existing=True)
        assert stored.run_count == 1 and stored.last_run_at is not None
        assert stored.next_run_at > stored.last_run_at
        notifications = (
            await db_session.scalars(select(Notification).where(Notification.user_id == owner_id))
        ).all()
        assert len(notifications) == 1
        assert notifications[0].extra_data["event_key"] == "schedule_run"
        runtime.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_schedule_notification_honours_channel_preferences(
        self, db_session, schedule_inputs, test_user
    ):
        from types import SimpleNamespace

        from sqlalchemy import select

        from app.models.notification import Notification

        test_user.preferences = {
            "notifications": {
                "events": [
                    {
                        "event": "schedule_run",
                        "channels": {
                            "email": True,
                            "webhook": False,
                            "in_app": False,
                            "push": False,
                        },
                    }
                ]
            }
        }
        await db_session.commit()
        server_id, schedule_id, owner_id, schedule = await schedule_inputs()
        runtime = SimpleNamespace(close=AsyncMock())
        lifecycle = Mock(start=AsyncMock(return_value=SimpleNamespace(container_id="new")))
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch("app.services.schedule_service.ServerLifecycleService", return_value=lifecycle),
            patch("app.services.schedule_service.broadcast_server_status_change", AsyncMock()),
            patch("app.services.notification_service.send_notification_channels") as channels,
        ):
            outcome = await ScheduleService(db_session).execute_schedule(schedule)
        assert outcome["success"] is True
        notifications = (
            await db_session.scalars(select(Notification).where(Notification.user_id == owner_id))
        ).all()
        assert notifications == []
        channels.delay.assert_called_once()
        assert channels.delay.call_args.kwargs["event_key"] == "schedule_run"
        stored = await db_session.get(ServerSchedule, schedule_id, populate_existing=True)
        assert stored.run_count == 1

    @pytest.mark.asyncio
    async def test_start_without_container_still_uses_shared_recreation_policy(
        self, db_session, schedule_inputs
    ):
        from types import SimpleNamespace

        server_id, _, owner_id, schedule = await schedule_inputs(container_id=None)
        runtime = SimpleNamespace(close=AsyncMock())
        launched = SimpleNamespace(container_id="recreated-runtime")
        lifecycle = Mock(start=AsyncMock(return_value=launched))
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch("app.services.schedule_service.ServerLifecycleService", return_value=lifecycle),
            patch("app.services.schedule_service.broadcast_server_status_change", AsyncMock()),
        ):
            outcome = await ScheduleService(db_session).execute_schedule(schedule)
        assert outcome["success"]
        lifecycle.start.assert_awaited_once_with(server_id, owner_id=owner_id)
        runtime.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_already_running_start_is_noop(self, db_session, schedule_inputs):
        _, schedule_id, _, schedule = await schedule_inputs(status="running")
        with patch("app.services.schedule_service.get_fresh_driver", AsyncMock()) as factory:
            outcome = await ScheduleService(db_session).execute_schedule(schedule)
        assert outcome["success"] is False
        factory.assert_not_awaited()
        stored = await db_session.get(ServerSchedule, schedule_id, populate_existing=True)
        assert stored.run_count == 1

    @pytest.mark.asyncio
    async def test_runtime_failure_is_sanitized_and_driver_closed(
        self, db_session, schedule_inputs
    ):
        from types import SimpleNamespace

        from app.services.server_launch_service import LaunchError

        _, schedule_id, _, schedule = await schedule_inputs()
        runtime = SimpleNamespace(close=AsyncMock())
        lifecycle = Mock(start=AsyncMock(side_effect=LaunchError("launch_in_progress", 409)))
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch("app.services.schedule_service.ServerLifecycleService", return_value=lifecycle),
        ):
            outcome = await ScheduleService(db_session).execute_schedule(schedule)
        assert outcome == {"success": False, "error": "launch_in_progress"}
        runtime.close.assert_awaited_once()
        stored = await db_session.get(ServerSchedule, schedule_id, populate_existing=True)
        assert stored.run_count == 0

    @pytest.mark.asyncio
    async def test_stop_reconciles_billing_after_guarded_termination(
        self, db_session, schedule_inputs
    ):
        from types import SimpleNamespace

        from app.models.server_plan import ServerPlan

        plan = ServerPlan(
            name="schedule-billing",
            slug="schedule-billing",
            cpu_limit=1,
            memory_limit="1g",
            disk_limit="1g",
            cost_per_hour=1,
        )
        db_session.add(plan)
        await db_session.commit()
        plan_id = plan.id
        server_id, _, _, schedule = await schedule_inputs(
            action="stop", status="running", plan_id=plan_id
        )
        server = await db_session.get(Server, server_id)
        runtime = SimpleNamespace(close=AsyncMock())
        termination = Mock(stop=AsyncMock(return_value=server))
        credit = Mock(reconcile_server_billing=AsyncMock())
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch(
                "app.services.schedule_service.ServerTerminationService", return_value=termination
            ),
            patch("app.services.credit_service.CreditService", return_value=credit),
            patch("app.services.schedule_service.broadcast_server_status_change", AsyncMock()),
        ):
            outcome = await ScheduleService(db_session).execute_schedule(schedule)
        assert outcome["success"]
        credit.reconcile_server_billing.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_multiple_due_schedules_survive_session_expiration(
        self, db_session, schedule_inputs
    ):
        from types import SimpleNamespace

        first_id, _, _, _ = await schedule_inputs()
        second_id, _, _, _ = await schedule_inputs()
        service = ScheduleService(db_session)
        schedules = await service.get_due_schedules()
        runtime = SimpleNamespace(close=AsyncMock())
        seen = []

        async def launch(server_id, owner_id=None):
            seen.append(server_id)
            await db_session.rollback()
            server = await db_session.get(Server, server_id, populate_existing=True)
            server.status = "running"
            await db_session.commit()
            return server

        lifecycle = Mock(start=AsyncMock(side_effect=launch))
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch("app.services.schedule_service.ServerLifecycleService", return_value=lifecycle),
            patch("app.services.schedule_service.broadcast_server_status_change", AsyncMock()),
        ):
            for schedule in schedules:
                assert (await service.execute_schedule(schedule))["success"]
        assert set(seen) == {first_id, second_id}
        assert runtime.close.await_count == 2

    @pytest.mark.asyncio
    async def test_cancellation_propagates_and_closes_action_driver(
        self, db_session, schedule_inputs
    ):
        import asyncio
        from types import SimpleNamespace

        _, _, _, schedule = await schedule_inputs()
        runtime = SimpleNamespace(close=AsyncMock())
        lifecycle = Mock(start=AsyncMock(side_effect=asyncio.CancelledError()))
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch("app.services.schedule_service.ServerLifecycleService", return_value=lifecycle),
        ):
            with pytest.raises(asyncio.CancelledError):
                await ScheduleService(db_session).execute_schedule(schedule)
        runtime.close.assert_awaited_once()


class TestTimezoneAwareCron:
    """Next-run computation honors the schedule timezone across DST."""

    def test_spring_forward_daily_uses_post_transition_offset(self):
        # 2026-03-08 clocks jump 02:00 -> 03:00 in America/New_York, so a
        # 03:30 daily schedule that day is EDT (UTC-4) = 07:30 UTC. The old
        # naive-UTC computation would have stored 03:30 UTC.
        base = datetime(2026, 3, 7, 17, 0, tzinfo=UTC)  # noon EST
        next_run = _get_next_run("30 3 * * *", "America/New_York", base=base)
        assert next_run == datetime(2026, 3, 8, 7, 30)
        assert next_run.tzinfo is None

    def test_nonexistent_local_time_resolves_to_next_valid_instant(self):
        base = datetime(2026, 3, 7, 17, 0, tzinfo=UTC)
        next_run = _get_next_run("30 2 * * *", "America/New_York", base=base)
        assert next_run == datetime(2026, 3, 8, 7, 0)  # 03:00 EDT

    def test_winter_and_summer_offsets_differ_for_same_local_time(self):
        winter = _get_next_run(
            "0 9 * * *", "America/New_York", base=datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
        )
        summer = _get_next_run(
            "0 9 * * *", "America/New_York", base=datetime(2026, 7, 6, 0, 0, tzinfo=UTC)
        )
        assert winter == datetime(2026, 1, 5, 14, 0)  # 09:00 EST
        assert summer == datetime(2026, 7, 6, 13, 0)  # 09:00 EDT

    def test_naive_base_is_treated_as_utc(self):
        next_run = _get_next_run("0 9 * * *", "UTC", base=datetime(2026, 1, 5, 10, 0))
        assert next_run == datetime(2026, 1, 6, 9, 0)

    def test_invalid_timezone_rejected(self):
        with pytest.raises(ValueError, match="Invalid timezone"):
            _get_next_run("0 9 * * *", "Not/AZone")
        with pytest.raises(ValueError, match="Invalid timezone"):
            _validate_cron("0 9 * * *", "Not/AZone")

    def test_count_occurrences_and_backoff_helpers(self):
        from app.services.schedule_cron import (
            count_occurrences,
            failure_backoff_seconds,
            next_run_after_failure,
        )

        count = count_occurrences(
            "0 * * * *",
            "UTC",
            datetime(2026, 1, 1, 0, 0),
            datetime(2026, 1, 1, 2, 30),
        )
        assert count == 3
        assert failure_backoff_seconds(1) == 300
        assert failure_backoff_seconds(2) == 600
        assert failure_backoff_seconds(99) == 3600
        advanced = next_run_after_failure(
            "0 * * * *", "UTC", datetime(2026, 1, 1, 0, 0), consecutive_failures=1
        )
        assert advanced == datetime(2026, 1, 1, 1, 0) or advanced >= datetime(2026, 1, 1, 0, 5)
        assert advanced > datetime(2026, 1, 1, 0, 1)  # never the next 60s tick


class TestScheduleEngineOutcomes:
    """Misfire skip, failure backoff, and bounded run history."""

    @pytest.mark.asyncio
    async def test_misfire_is_skipped_counted_and_recorded(self, db_session, schedule_inputs):
        from sqlalchemy import select

        from app.models.schedule_run_history import ScheduleRunHistory

        _, schedule_id, _, schedule = await schedule_inputs()
        schedule.cron_expression = "0 9 * * *"
        schedule.next_run_at = datetime(2026, 1, 1, 9, 0)
        await db_session.commit()

        with patch("app.services.schedule_service.get_fresh_driver", AsyncMock()) as factory:
            outcome = await ScheduleService(db_session).execute_schedule(
                schedule, now=datetime(2026, 1, 3, 12, 0)
            )

        factory.assert_not_awaited()
        assert outcome["skipped"] is True
        assert outcome["missed_count"] == 3  # Jan 1, 2, 3 at 09:00 UTC
        stored = await db_session.get(ServerSchedule, schedule_id, populate_existing=True)
        assert stored.missed_count == 3
        assert stored.next_run_at == datetime(2026, 1, 4, 9, 0)
        assert stored.last_outcome == "skipped"
        runs = (
            await db_session.scalars(
                select(ScheduleRunHistory).where(ScheduleRunHistory.schedule_id == schedule_id)
            )
        ).all()
        assert len(runs) == 1
        assert runs[0].outcome == "skipped"
        assert runs[0].reason_code == "misfire"
        assert runs[0].missed_count == 3

    @pytest.mark.asyncio
    async def test_failure_backs_off_instead_of_refiring_next_tick(
        self, db_session, schedule_inputs
    ):
        from types import SimpleNamespace

        from sqlalchemy import select

        from app.models.schedule_run_history import ScheduleRunHistory
        from app.services.server_launch_service import LaunchError

        _, schedule_id, _, schedule = await schedule_inputs()
        runtime = SimpleNamespace(close=AsyncMock())
        lifecycle = Mock(start=AsyncMock(side_effect=LaunchError("launch_in_progress", 409)))
        before = datetime.now(UTC).replace(tzinfo=None)
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch("app.services.schedule_service.ServerLifecycleService", return_value=lifecycle),
        ):
            outcome = await ScheduleService(db_session).execute_schedule(schedule)

        assert outcome == {"success": False, "error": "launch_in_progress"}
        stored = await db_session.get(ServerSchedule, schedule_id, populate_existing=True)
        assert stored.consecutive_failures == 1
        assert stored.next_run_at >= before + timedelta(seconds=299)
        assert stored.last_outcome == "failed"
        # The 60s scheduler tick must not select it again.
        assert await ScheduleService(db_session).get_due_schedules() == []
        runs = (
            await db_session.scalars(
                select(ScheduleRunHistory).where(ScheduleRunHistory.schedule_id == schedule_id)
            )
        ).all()
        assert [(r.outcome, r.reason_code) for r in runs] == [("failed", "launch_in_progress")]

    @pytest.mark.asyncio
    async def test_success_resets_failures_and_records_fired(self, db_session, schedule_inputs):
        from types import SimpleNamespace

        _, schedule_id, _, schedule = await schedule_inputs()
        schedule.consecutive_failures = 3
        await db_session.commit()
        runtime = SimpleNamespace(close=AsyncMock())
        lifecycle = Mock(start=AsyncMock(return_value=SimpleNamespace(container_id="c1")))
        with (
            patch(
                "app.services.schedule_service.get_fresh_driver", AsyncMock(return_value=runtime)
            ),
            patch("app.services.schedule_service.ServerLifecycleService", return_value=lifecycle),
            patch("app.services.schedule_service.broadcast_server_status_change", AsyncMock()),
        ):
            outcome = await ScheduleService(db_session).execute_schedule(schedule)

        assert outcome["success"] is True
        stored = await db_session.get(ServerSchedule, schedule_id, populate_existing=True)
        assert stored.consecutive_failures == 0
        assert stored.last_outcome == "fired"
        assert stored.last_error is None
        runs = await ScheduleService(db_session).list_run_history(
            str(schedule_id), str(stored.user_id)
        )
        assert runs[0]["outcome"] == "fired"

    @pytest.mark.asyncio
    async def test_history_retention_is_capped_per_schedule(self, db_session, schedule_inputs):
        from sqlalchemy import func, select

        from app.models.schedule_run_history import ScheduleRunHistory
        from app.services.schedule_history_service import (
            HISTORY_RETENTION_PER_SCHEDULE,
            record_schedule_run,
        )

        _, schedule_id, owner_id, schedule = await schedule_inputs()
        base = datetime(2026, 1, 1, 0, 0)
        for index in range(HISTORY_RETENTION_PER_SCHEDULE + 5):
            await record_schedule_run(
                db_session,
                schedule_kind="server",
                schedule_id=schedule_id,
                user_id=owner_id,
                outcome="fired",
                occurrence_at=base + timedelta(minutes=index),
                evaluated_at=base + timedelta(minutes=index),
            )
        total = await db_session.scalar(
            select(func.count())
            .select_from(ScheduleRunHistory)
            .where(ScheduleRunHistory.schedule_id == schedule_id)
        )
        assert total == HISTORY_RETENTION_PER_SCHEDULE
