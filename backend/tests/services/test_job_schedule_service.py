# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Recurring job schedules: CRUD, firing, idempotency, caps, and paid firings."""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.models.credit_hold import CreditHold
from app.models.job_schedule import JobSchedule
from app.models.user import User
from app.schemas.batch_job import JobScheduleCreateRequest, JobScheduleUpdateRequest
from app.services.batch_job_service import JobError
from app.services.job_schedule_service import JobScheduleService
from tests.services.test_batch_job_admission import _make_resources


@pytest.fixture
def jobs_enabled(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", False)
    monkeypatch.setattr(settings, "credits_enabled", False)
    return settings


def _create_request(resources, **overrides):
    payload = {
        "name": "Nightly checksum",
        "cron_expression": "0 3 * * *",
        "timezone": "UTC",
        "revision_id": resources.revision.id,
        "plan_id": resources.plan.id,
        "volume_id": resources.volume.id,
        "argv": ["python", "/work/check.py"],
        "max_runtime_seconds": 600,
    }
    payload.update(overrides)
    return JobScheduleCreateRequest(**payload)


async def _make_schedule(db_session, test_user, **overrides):
    resources = await _make_resources(db_session, test_user)
    await db_session.commit()
    schedule = await JobScheduleService(db_session).create_schedule(
        test_user, _create_request(resources, **overrides)
    )
    return resources, schedule


async def _due(db_session, schedule_id, *, at=None):
    schedule = await db_session.get(JobSchedule, schedule_id, populate_existing=True)
    schedule.next_run_at = at or utc_now()
    await db_session.commit()
    return schedule


@pytest.mark.asyncio
async def test_create_list_get_update_delete_owner_scoped(
    db_session, test_user, admin_user, jobs_enabled
):
    resources, schedule = await _make_schedule(db_session, test_user)
    assert schedule.next_run_at is not None
    assert schedule.run_count == 0

    service = JobScheduleService(db_session)
    listed = await service.list_schedules(test_user)
    assert [s.id for s in listed] == [schedule.id]
    fetched = await service.get_schedule(test_user, schedule.id)
    assert fetched.name == "Nightly checksum"
    assert fetched.argv == ["python", "/work/check.py"]

    updated = await service.update_schedule(
        test_user,
        schedule.id,
        JobScheduleUpdateRequest(cron_expression="0 4 * * *", timezone="America/New_York"),
    )
    assert updated.cron_expression == "0 4 * * *"
    assert updated.timezone == "America/New_York"
    assert updated.next_run_at is not None

    with pytest.raises(JobError) as foreign:
        await service.get_schedule(admin_user, schedule.id)
    assert foreign.value.code == "job_schedule_not_found"

    assert await service.delete_schedule(test_user, schedule.id) is True
    assert await service.list_schedules(test_user) == []


@pytest.mark.asyncio
async def test_create_rejects_invalid_cron_and_timezone(db_session, test_user, jobs_enabled):
    resources = await _make_resources(db_session, test_user)
    await db_session.commit()
    service = JobScheduleService(db_session)

    with pytest.raises(JobError) as bad_cron:
        await service.create_schedule(
            test_user, _create_request(resources, cron_expression="not-a-cron")
        )
    assert bad_cron.value.code == "invalid_request"
    assert bad_cron.value.field == "cron_expression"

    with pytest.raises(JobError) as bad_tz:
        await service.create_schedule(test_user, _create_request(resources, timezone="Not/AZone"))
    assert bad_tz.value.code == "invalid_request"
    assert bad_tz.value.field == "timezone"


@pytest.mark.asyncio
async def test_execute_fires_once_and_double_fire_replays(db_session, test_user, jobs_enabled):
    _, schedule = await _make_schedule(db_session, test_user)
    occurrence_at = utc_now()
    await _due(db_session, schedule.id, at=occurrence_at)
    service = JobScheduleService(db_session)

    first = await service.execute_schedule(schedule)
    assert first["success"] is True
    job_id = first["job_id"]
    jobs = (
        await db_session.scalars(select(BatchJob).where(BatchJob.user_id == test_user.id))
    ).all()
    assert len(jobs) == 1
    assert jobs[0].argv == ["python", "/work/check.py"]
    assert jobs[0].scheduled_for is None

    stored = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    assert stored.run_count == 1
    assert stored.next_run_at > stored.last_run_at

    # Simulate a crash after submit but before the schedule advanced: the
    # same occurrence is evaluated again and must replay, not double-fire.
    await _due(db_session, schedule.id, at=occurrence_at)
    retry_schedule = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    second = await service.execute_schedule(
        retry_schedule, now=occurrence_at + timedelta(seconds=30)
    )
    assert second["success"] is True
    assert second["replayed"] is True
    assert second["job_id"] == job_id

    count = await db_session.scalar(
        select(func.count()).select_from(BatchJob).where(BatchJob.user_id == test_user.id)
    )
    assert count == 1

    runs = await service.list_run_history(test_user, schedule.id)
    assert runs[0]["outcome"] == "fired"
    assert runs[0]["result_id"] == job_id


@pytest.mark.asyncio
async def test_execute_misfire_skips_and_counts(db_session, test_user, jobs_enabled):
    _, schedule = await _make_schedule(db_session, test_user, cron_expression="0 * * * *")
    await _due(db_session, schedule.id, at=datetime(2026, 1, 1, 0, 0))

    outcome = await JobScheduleService(db_session).execute_schedule(
        schedule, now=datetime(2026, 1, 1, 2, 30)
    )

    assert outcome["skipped"] is True
    assert outcome["missed_count"] == 3  # 00:00, 01:00, 02:00 UTC
    stored = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    assert stored.missed_count == 3
    assert stored.next_run_at == datetime(2026, 1, 1, 3, 0)
    count = await db_session.scalar(select(func.count()).select_from(BatchJob))
    assert count == 0
    runs = await JobScheduleService(db_session).list_run_history(test_user, schedule.id)
    assert runs[0]["outcome"] == "skipped"
    assert runs[0]["reason_code"] == "misfire"


@pytest.mark.asyncio
async def test_overlapping_fire_at_owner_cap_fails_truthfully_with_backoff(
    db_session, test_user, jobs_enabled, monkeypatch
):
    monkeypatch.setattr(settings, "batch_jobs_max_active_per_owner", 1)
    resources, schedule = await _make_schedule(db_session, test_user)
    # An already-active job occupies the owner's single active slot.
    now = utc_now()
    db_session.add(
        BatchJob(
            user_id=test_user.id,
            name="already active",
            idempotency_key_hash=uuid.uuid4().hex * 2,
            request_fingerprint=uuid.uuid4().hex * 2,
            revision_id=resources.revision.id,
            plan_id=resources.plan.id,
            volume_id=resources.volume.id,
            argv=["true"],
            max_runtime_seconds=600,
            state="starting",
            state_changed_at=now,
            revision_snapshot={},
            plan_snapshot={},
            volume_snapshot={},
            fencing_token=uuid.uuid4(),
            created_at=now,
            updated_at=now,
        )
    )
    await db_session.commit()
    await _due(db_session, schedule.id)
    before = utc_now()

    owner_id = test_user.id
    outcome = await JobScheduleService(db_session).execute_schedule(schedule)

    assert outcome["success"] is False
    assert outcome["error"] == "job_limit_reached"
    stored = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    assert stored.consecutive_failures == 1
    assert stored.next_run_at >= before + timedelta(seconds=299)
    assert stored.last_error == "job_limit_reached"
    # The failed submit rolled back, expiring the fixture user; reload it.
    owner = await db_session.get(User, owner_id, populate_existing=True)
    runs = await JobScheduleService(db_session).list_run_history(owner, schedule.id)
    assert runs[0]["outcome"] == "failed"
    assert runs[0]["reason_code"] == "job_limit_reached"
    count = await db_session.scalar(
        select(func.count())
        .select_from(BatchJob)
        .where(BatchJob.user_id == owner_id, BatchJob.name == "Nightly checksum")
    )
    assert count == 0


@pytest.mark.asyncio
async def test_paid_recurring_firing_with_insufficient_balance_is_recorded(
    db_session, test_user, jobs_enabled, monkeypatch
):
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    resources = await _make_resources(db_session, test_user)
    resources.plan.cost_per_hour = 3600
    test_user.nuke_balance = 5
    await db_session.commit()
    schedule = await JobScheduleService(db_session).create_schedule(
        test_user, _create_request(resources)
    )
    await _due(db_session, schedule.id)
    owner_id = test_user.id

    outcome = await JobScheduleService(db_session).execute_schedule(schedule)

    assert outcome["success"] is False
    assert outcome["error"] == "insufficient_credits"
    count = await db_session.scalar(select(func.count()).select_from(BatchJob))
    assert count == 0
    holds = (
        await db_session.scalars(select(CreditHold).where(CreditHold.user_id == owner_id))
    ).all()
    assert holds == []
    owner = await db_session.get(User, owner_id, populate_existing=True)
    runs = await JobScheduleService(db_session).list_run_history(owner, schedule.id)
    assert runs[0]["outcome"] == "failed"
    assert runs[0]["reason_code"] == "insufficient_credits"


async def _make_input_volume(db_session, owner):
    from app.models.volume import Volume

    volume = Volume(
        name=f"sched-input-{uuid.uuid4().hex[:12]}",
        display_name="sched input",
        owner_id=owner.id,
        visibility="private",
        status="active",
        max_size_bytes=1024**3,
    )
    db_session.add(volume)
    await db_session.commit()
    return volume


@pytest.mark.asyncio
async def test_update_schedule_replaces_frozen_fields(db_session, test_user, jobs_enabled):
    from app.models.environment_revision import EnvironmentRevision
    from app.models.environment_template import EnvironmentTemplate
    from app.models.server_plan import ServerPlan
    from tests.services.test_batch_job_admission import configuration, local_identity

    _, schedule = await _make_schedule(db_session, test_user)
    # A second revision/plan/volume without re-running _make_resources
    # (which would collide on the per-user resource quota).
    marker = uuid.uuid4().hex[:12]
    plan2 = ServerPlan(
        name=f"sched-plan2-{marker}",
        slug=f"sched-plan2-{marker}",
        cpu_limit=1.0,
        memory_limit="1g",
        disk_limit="2g",
        gpu_limit=0,
        cost_per_hour=0,
        allow_batch_jobs=True,
        is_active=True,
        is_public=True,
    )
    template2 = EnvironmentTemplate(
        name=f"sched-env2-{marker}",
        slug=f"sched-env2-{marker}",
        image="approved:latest",
        tool_image=None,
        tool_mounts=[],
        is_active=True,
        is_public=True,
    )
    db_session.add_all([plan2, template2])
    await db_session.flush()
    revision2 = EnvironmentRevision(
        template_id=template2.id,
        fingerprint=uuid.uuid4().hex * 2,
        template_fingerprint=uuid.uuid4().hex * 2,
        configuration=configuration(),
        runtime_identity=local_identity(),
    )
    db_session.add(revision2)
    volume2 = await _make_input_volume(db_session, test_user)
    await db_session.commit()

    updated = await JobScheduleService(db_session).update_schedule(
        test_user,
        schedule.id,
        JobScheduleUpdateRequest(
            name="Renamed job",
            argv=["python", "/work/other.py"],
            max_runtime_seconds=1200,
            revision_id=revision2.id,
            plan_id=plan2.id,
            volume_id=volume2.id,
            is_active=False,
        ),
    )
    assert updated.name == "Renamed job"
    assert updated.argv == ["python", "/work/other.py"]
    assert updated.max_runtime_seconds == 1200
    assert updated.revision_id == revision2.id
    assert updated.plan_id == plan2.id
    assert updated.volume_id == volume2.id
    assert updated.is_active is False


@pytest.mark.asyncio
async def test_update_schedule_rejects_invalid_timezone_and_cron(
    db_session, test_user, jobs_enabled
):
    _, schedule = await _make_schedule(db_session, test_user)
    service = JobScheduleService(db_session)
    with pytest.raises(JobError) as bad_tz:
        await service.update_schedule(
            test_user, schedule.id, JobScheduleUpdateRequest(timezone="Not/AZone")
        )
    assert bad_tz.value.code == "invalid_request" and bad_tz.value.field == "timezone"
    with pytest.raises(JobError) as bad_cron:
        await service.update_schedule(
            test_user, schedule.id, JobScheduleUpdateRequest(cron_expression="bogus")
        )
    assert bad_cron.value.code == "invalid_request"
    assert bad_cron.value.field == "cron_expression"


@pytest.mark.asyncio
async def test_update_schedule_input_volumes_round_trip(db_session, test_user, jobs_enabled):
    from app.schemas.batch_job import JobInputVolume

    _, schedule = await _make_schedule(db_session, test_user)
    input_volume = await _make_input_volume(db_session, test_user)
    service = JobScheduleService(db_session)

    updated = await service.update_schedule(
        test_user,
        schedule.id,
        JobScheduleUpdateRequest(
            input_volumes=[JobInputVolume(volume_id=input_volume.id, mount_path="inputs/data")]
        ),
    )
    assert len(updated.input_volumes) == 1
    assert updated.input_volumes[0]["volume_id"] == str(input_volume.id)
    assert updated.input_volumes[0]["mount_path"] == "inputs/data"

    # Pointing the output volume at a frozen input must be refused at update
    # time instead of failing every later firing.
    with pytest.raises(JobError):
        await service.update_schedule(
            test_user, schedule.id, JobScheduleUpdateRequest(volume_id=input_volume.id)
        )


@pytest.mark.asyncio
async def test_update_input_volumes_without_output_volume_is_unavailable(
    db_session, test_user, jobs_enabled
):
    from app.schemas.batch_job import JobInputVolume

    _, schedule = await _make_schedule(db_session, test_user)
    stored = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    stored.volume_id = None
    await db_session.commit()
    input_volume = await _make_input_volume(db_session, test_user)
    with pytest.raises(JobError) as error:
        await JobScheduleService(db_session).update_schedule(
            test_user,
            schedule.id,
            JobScheduleUpdateRequest(
                input_volumes=[JobInputVolume(volume_id=input_volume.id, mount_path="inputs/data")]
            ),
        )
    assert error.value.code == "volume_unavailable"


@pytest.mark.asyncio
async def test_delete_missing_schedule_returns_false(db_session, test_user, jobs_enabled):
    assert await JobScheduleService(db_session).delete_schedule(test_user, uuid.uuid4()) is False


@pytest.mark.asyncio
async def test_get_due_schedules_returns_only_due_active_in_order(
    db_session, test_user, jobs_enabled
):
    resources = await _make_resources(db_session, test_user)
    await db_session.commit()
    service0 = JobScheduleService(db_session)
    due_late = await service0.create_schedule(test_user, _create_request(resources))
    due_early = await service0.create_schedule(test_user, _create_request(resources))
    future = await service0.create_schedule(test_user, _create_request(resources))
    inactive = await service0.create_schedule(test_user, _create_request(resources))
    now = datetime(2026, 1, 1, 12, 0)
    for schedule, at, active in [
        (due_late, datetime(2026, 1, 1, 11, 0), True),
        (due_early, datetime(2026, 1, 1, 10, 0), True),
        (future, datetime(2026, 1, 1, 13, 0), True),
        (inactive, datetime(2026, 1, 1, 9, 0), False),
    ]:
        row = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
        row.next_run_at = at
        row.is_active = active
    await db_session.commit()

    due = await JobScheduleService(db_session).get_due_schedules(now=now)
    assert [s.id for s in due] == [due_early.id, due_late.id]


@pytest.mark.asyncio
async def test_execute_missing_schedule_row_reports_not_found(db_session, test_user, jobs_enabled):
    ghost = JobSchedule(id=uuid.uuid4(), user_id=test_user.id)
    outcome = await JobScheduleService(db_session).execute_schedule(ghost)
    assert outcome == {"success": False, "error": "job_schedule_not_found"}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["plan_id", "volume_id"])
async def test_execute_with_missing_frozen_target_fails_truthfully(
    db_session, test_user, jobs_enabled, field
):
    _, schedule = await _make_schedule(db_session, test_user)
    row = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    setattr(row, field, None)
    await db_session.commit()
    await _due(db_session, schedule.id)

    outcome = await JobScheduleService(db_session).execute_schedule(schedule)
    expected = "plan_unavailable" if field == "plan_id" else "volume_unavailable"
    assert outcome["success"] is False
    assert outcome["error"] == expected
    stored = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    assert stored.consecutive_failures == 1
    assert stored.last_error == expected
    assert stored.last_outcome == "failed"
    count = await db_session.scalar(select(func.count()).select_from(BatchJob))
    assert count == 0


@pytest.mark.asyncio
async def test_execute_submit_runtime_error_is_recorded_as_submit_failed(
    db_session, test_user, jobs_enabled, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.services.batch_job_service import BatchJobService

    _, schedule = await _make_schedule(db_session, test_user)
    await _due(db_session, schedule.id)
    monkeypatch.setattr(
        BatchJobService, "submit", AsyncMock(side_effect=RuntimeError("db exploded"))
    )
    outcome = await JobScheduleService(db_session).execute_schedule(schedule)
    assert outcome["success"] is False
    assert outcome["error"] == "submit_failed"
    stored = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    assert stored.consecutive_failures == 1
    assert stored.last_error == "submit_failed"


@pytest.mark.asyncio
async def test_failed_firing_counts_occurrences_skipped_by_backoff(
    db_session, test_user, jobs_enabled, monkeypatch
):
    from unittest.mock import AsyncMock

    from app.services.batch_job_service import BatchJobService

    _, schedule = await _make_schedule(db_session, test_user, cron_expression="0 * * * *")
    row = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    row.next_run_at = datetime(2026, 1, 1, 10, 0)
    row.consecutive_failures = 10  # backoff caps at 1h, skipping the 11:00 occurrence
    row.missed_count = 0
    await db_session.commit()
    monkeypatch.setattr(
        BatchJobService,
        "submit",
        AsyncMock(side_effect=JobError("job_limit_reached", 409)),
    )
    outcome = await JobScheduleService(db_session).execute_schedule(
        row, now=datetime(2026, 1, 1, 10, 0, 30)
    )
    assert outcome["success"] is False
    assert outcome["error"] == "job_limit_reached"
    assert outcome["missed_count"] >= 1
    stored = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    assert stored.missed_count >= 1
    assert stored.consecutive_failures == 11
