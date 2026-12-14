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
