# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Delayed (dormant) batch submission and activation-time revalidation."""

import uuid
from datetime import UTC, datetime, timedelta, timezone

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.models.credit_hold import CreditHold
from app.models.system_setting import SystemSetting
from app.schemas.batch_job import BatchJobSubmitRequest
from app.services.batch_job_admission_service import BatchJobAdmissionService
from app.services.batch_job_dispatch_service import BatchJobDispatchService
from app.services.batch_job_service import BatchJobService, JobError
from app.services.credit_hold_service import HELD
from tests.conftest import test_engine
from tests.services.test_batch_job_admission import _make_resources, admission_driver
from tests.services.test_batch_job_service import make_resources


@pytest_asyncio.fixture(autouse=True)
async def reset_dispatch_cursor():
    async with AsyncSession(test_engine) as db, db.begin():
        await db.execute(
            delete(SystemSetting).where(SystemSetting.key == "batch_jobs_dispatch_cursor")
        )
    yield


@pytest.fixture
def jobs_enabled(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    return settings


def _submit(db, user, resources, *, scheduled_for_marker=None, **overrides):
    payload = {
        "name": "Scheduled run",
        "revision_id": resources.revision.id,
        "plan_id": resources.plan.id,
        "volume_id": resources.volume.id,
        "argv": ["python", "/work/input.py"],
        "max_runtime_seconds": 600,
    }
    payload.update(overrides)
    if scheduled_for_marker is not None:
        payload["scheduled_for"] = scheduled_for_marker
    return BatchJobSubmitRequest(**payload)


async def _load(db, job_id):
    return await db.get(BatchJob, job_id, populate_existing=True)


async def _make_due(db, job_id):
    job = await _load(db, job_id)
    job.scheduled_for = utc_now() - timedelta(minutes=1)
    await db.commit()
    return job


@pytest.mark.asyncio
async def test_submit_with_future_scheduled_for_creates_dormant_job(
    db_session, test_user, jobs_enabled
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    future = utc_now() + timedelta(hours=5)
    request = _submit(
        db_session,
        test_user,
        type("R", (), {"revision": revision, "plan": plan, "volume": volume})(),
        scheduled_for_marker=future,
    )

    detail = await BatchJobService(db_session).submit(test_user, "dormant-key-1", request)

    assert detail.state == "queued"
    assert detail.reason_code == "scheduled"
    assert detail.scheduled_for == future
    assert detail.activated_at is None
    assert detail.queue_expires_at is None
    stored = await _load(db_session, detail.id)
    assert stored.scheduled_for == future
    assert stored.queue_expires_at is None
    assert stored.activated_at is None

    # Same key + payload replays the dormant row unchanged.
    replay = await BatchJobService(db_session).submit(test_user, "dormant-key-1", request)
    assert replay.replayed is True
    assert replay.id == detail.id


@pytest.mark.asyncio
async def test_submit_normalizes_aware_scheduled_for_to_naive_utc(
    db_session, test_user, jobs_enabled
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    aware = (datetime.now(UTC) + timedelta(hours=7)).astimezone(timezone(timedelta(hours=2)))
    request = _submit(
        db_session,
        test_user,
        type("R", (), {"revision": revision, "plan": plan, "volume": volume})(),
        scheduled_for_marker=aware,
    )

    detail = await BatchJobService(db_session).submit(test_user, "dormant-key-tz", request)

    assert detail.scheduled_for.tzinfo is None
    assert detail.scheduled_for == aware.astimezone(UTC).replace(tzinfo=None)


@pytest.mark.asyncio
async def test_submit_rejects_past_scheduled_for(db_session, test_user, jobs_enabled):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    request = _submit(
        db_session,
        test_user,
        type("R", (), {"revision": revision, "plan": plan, "volume": volume})(),
        scheduled_for_marker=utc_now() - timedelta(minutes=1),
    )

    with pytest.raises(JobError) as excinfo:
        await BatchJobService(db_session).submit(test_user, "dormant-key-past", request)

    assert excinfo.value.code == "scheduled_for_in_past"
    assert excinfo.value.field == "scheduled_for"
    assert excinfo.value.status_code == 422
    count = await db_session.scalar(select(func.count()).select_from(BatchJob))
    assert count == 0


@pytest.mark.asyncio
async def test_dormant_job_skipped_by_dispatch_and_admission_without_expiry(jobs_enabled):
    from app.models.user import User
    from tests.services.test_batch_job_runtime import cleanup_owner, load_job, set_job

    # Committed-session setup: dispatch runs on its own session, so the row
    # must be visible outside the savepoint-wrapped test session.
    owner_id = uuid.uuid4()
    marker = uuid.uuid4().hex
    try:
        async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
            owner = User(
                id=owner_id,
                username=f"dormant-{marker}",
                email=f"dormant-{marker}@example.test",
                role="user",
                is_active=True,
                is_verified=True,
                nuke_balance=100,
            )
            db.add(owner)
            await db.flush()
            resources = await _make_resources(db, owner)
            resource_ids = (resources.revision.id, resources.plan.id, resources.volume.id)
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            owner = await db.get(User, owner_id)
            future = utc_now() + timedelta(days=1)
            detail = await BatchJobService(db).submit(
                owner,
                "dormant-dispatch-key",
                BatchJobSubmitRequest(
                    name="Dormant dispatch",
                    revision_id=resource_ids[0],
                    plan_id=resource_ids[1],
                    volume_id=resource_ids[2],
                    argv=["true"],
                    max_runtime_seconds=300,
                    scheduled_for=future,
                ),
            )
        # Age the row so an (incorrect) expiry path would have something to eat.
        await set_job(detail.id, created_at=utc_now() - timedelta(days=30))

        sent = []
        async with AsyncSession(test_engine, expire_on_commit=False) as dispatch_db:
            report = await BatchJobDispatchService(
                dispatch_db, admission_driver(), enqueue=sent.append
            ).dispatch(limit=5)
        assert report.selected == 0
        assert report.admitted == 0
        assert sent == []

        async with AsyncSession(test_engine, expire_on_commit=False) as admit_db:
            admitted = await BatchJobAdmissionService(admit_db, admission_driver()).admit(
                detail.id, executor_id=uuid.uuid4()
            )
        assert admitted is None

        job = await load_job(detail.id)
        assert job.state == "queued"
        assert job.reason_code == "scheduled"
        assert job.queue_expires_at is None
        assert job.activated_at is None
    finally:
        await cleanup_owner(owner_id)


@pytest.mark.asyncio
async def test_due_scheduled_job_activates_with_fresh_queue_deadline(
    db_session, test_user, jobs_enabled
):
    resources = await _make_resources(db_session, test_user)
    await db_session.commit()
    detail = await BatchJobService(db_session).submit(
        test_user,
        "dormant-due-key",
        _submit(
            db_session,
            test_user,
            resources,
            scheduled_for_marker=utc_now() + timedelta(hours=1),
        ),
    )
    await _make_due(db_session, detail.id)

    service = BatchJobAdmissionService(db_session, admission_driver())
    admission = await service.admit(detail.id, executor_id=uuid.uuid4())

    assert admission is not None
    job = await _load(db_session, detail.id)
    assert job.state == "starting"
    assert job.activated_at is not None
    assert job.queue_expires_at == job.activated_at + timedelta(
        seconds=settings.batch_jobs_queue_ttl_seconds
    )
    assert job.queue_expires_at > utc_now()


@pytest.mark.asyncio
async def test_activation_rejects_revoked_revision(db_session, test_user, jobs_enabled):
    resources = await _make_resources(db_session, test_user)
    await db_session.commit()
    detail = await BatchJobService(db_session).submit(
        test_user,
        "dormant-revoked-key",
        _submit(
            db_session,
            test_user,
            resources,
            scheduled_for_marker=utc_now() + timedelta(hours=1),
        ),
    )
    await _make_due(db_session, detail.id)
    revision = resources.revision
    revision.revoked = True
    await db_session.commit()

    service = BatchJobAdmissionService(db_session, admission_driver())
    assert await service.admit(detail.id, executor_id=uuid.uuid4()) is None

    job = await _load(db_session, detail.id)
    assert job.state == "failed"
    assert job.reason_code == "revision_unavailable"


@pytest.mark.asyncio
async def test_activation_rejects_changed_plan(db_session, test_user, jobs_enabled):
    resources = await _make_resources(db_session, test_user)
    await db_session.commit()
    detail = await BatchJobService(db_session).submit(
        test_user,
        "dormant-plan-key",
        _submit(
            db_session,
            test_user,
            resources,
            scheduled_for_marker=utc_now() + timedelta(hours=1),
        ),
    )
    await _make_due(db_session, detail.id)
    resources.plan.cpu_limit = 2.0
    await db_session.commit()

    service = BatchJobAdmissionService(db_session, admission_driver())
    assert await service.admit(detail.id, executor_id=uuid.uuid4()) is None

    job = await _load(db_session, detail.id)
    assert job.state == "failed"
    assert job.reason_code == "plan_changed"


async def _paid_scheduled_detail(db_session, test_user, *, balance):
    resources = await _make_resources(db_session, test_user)
    resources.plan.cost_per_hour = 3600
    test_user.nuke_balance = balance
    await db_session.commit()
    detail = await BatchJobService(db_session).submit(
        test_user,
        f"paid-dormant-{uuid.uuid4().hex}",
        _submit(
            db_session,
            test_user,
            resources,
            scheduled_for_marker=utc_now() + timedelta(hours=1),
        ),
    )
    return resources, detail


@pytest.mark.asyncio
async def test_paid_scheduled_defers_hold_and_fails_on_insufficient_at_activation(
    db_session, test_user, jobs_enabled, monkeypatch
):
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    _, detail = await _paid_scheduled_detail(db_session, test_user, balance=10)
    await db_session.commit()

    # No hold at submission: the 600-credit authorization is deferred.
    job = await _load(db_session, detail.id)
    assert job.billing_mode == "paid"
    assert job.authorized_credits == 600
    assert job.billing_state == "none"
    holds = (
        await db_session.scalars(select(CreditHold).where(CreditHold.job_id == detail.id))
    ).all()
    assert holds == []

    await _make_due(db_session, detail.id)
    service = BatchJobAdmissionService(db_session, admission_driver())
    assert await service.admit(detail.id, executor_id=uuid.uuid4()) is None

    job = await _load(db_session, detail.id)
    assert job.state == "failed"
    assert job.reason_code == "insufficient_credits"
    assert job.billing_state == "none"
    holds = (
        await db_session.scalars(select(CreditHold).where(CreditHold.job_id == detail.id))
    ).all()
    assert holds == []


@pytest.mark.asyncio
async def test_paid_scheduled_creates_hold_at_activation_when_funded(
    db_session, test_user, jobs_enabled, monkeypatch
):
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    _, detail = await _paid_scheduled_detail(db_session, test_user, balance=5000)
    await _make_due(db_session, detail.id)

    service = BatchJobAdmissionService(db_session, admission_driver())
    admission = await service.admit(detail.id, executor_id=uuid.uuid4())

    assert admission is not None
    job = await _load(db_session, detail.id)
    assert job.state == "starting"
    assert job.billing_state == HELD
    hold = await db_session.scalar(select(CreditHold).where(CreditHold.job_id == detail.id))
    assert hold is not None
    assert hold.state == HELD
    assert hold.amount == 600


def _auth(token, idempotency_key=None):
    headers = {"Authorization": f"Bearer {token}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


@pytest.mark.asyncio
async def test_submit_scheduled_via_api(client, db_session, test_user, user_token, jobs_enabled):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    future = utc_now() + timedelta(hours=3)
    body = {
        "name": "API scheduled",
        "revision_id": str(revision.id),
        "plan_id": str(plan.id),
        "volume_id": str(volume.id),
        "argv": ["true"],
        "max_runtime_seconds": 300,
        "scheduled_for": future.isoformat(),
    }

    created = await client.post(
        "/api/jobs", headers=_auth(user_token, "api-scheduled-key"), json=body
    )

    assert created.status_code == 202
    detail = created.json()
    assert detail["state"] == "queued"
    assert detail["reason_code"] == "scheduled"
    assert detail["scheduled_for"] == future.isoformat()
    assert detail["activated_at"] is None
    assert detail["queue_expires_at"] is None


@pytest.mark.asyncio
async def test_job_schedule_crud_via_api(client, db_session, test_user, user_token, jobs_enabled):
    resources = await _make_resources(db_session, test_user)
    await db_session.commit()
    body = {
        "name": "API recurring",
        "cron_expression": "0 3 * * *",
        "timezone": "UTC",
        "revision_id": str(resources.revision.id),
        "plan_id": str(resources.plan.id),
        "volume_id": str(resources.volume.id),
        "argv": ["true"],
        "max_runtime_seconds": 300,
    }

    created = await client.post("/api/jobs/schedules", headers=_auth(user_token), json=body)
    assert created.status_code == 201
    schedule = created.json()
    assert schedule["name"] == "API recurring"
    assert schedule["next_run_at"] is not None
    schedule_id = schedule["id"]

    listed = await client.get("/api/jobs/schedules", headers=_auth(user_token))
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["items"]] == [schedule_id]

    runs = await client.get(f"/api/jobs/schedules/{schedule_id}/runs", headers=_auth(user_token))
    assert runs.status_code == 200
    assert runs.json()["items"] == []

    updated = await client.put(
        f"/api/jobs/schedules/{schedule_id}",
        headers=_auth(user_token),
        json={"timezone": "America/New_York"},
    )
    assert updated.status_code == 200
    assert updated.json()["timezone"] == "America/New_York"

    deleted = await client.delete(f"/api/jobs/schedules/{schedule_id}", headers=_auth(user_token))
    assert deleted.status_code == 200

    missing = await client.get(f"/api/jobs/schedules/{schedule_id}", headers=_auth(user_token))
    assert missing.status_code == 404
    assert missing.json()["detail"]["code"] == "job_schedule_not_found"


@pytest.mark.asyncio
async def test_job_schedules_require_jobs_read_scope(client, api_token):
    response = await client.get("/api/jobs/schedules", headers=_auth(api_token.raw_token))
    assert response.status_code == 403
    assert "jobs:read" in response.json()["detail"]


@pytest.mark.asyncio
async def test_paid_activation_rechecks_paid_flag(db_session, test_user, jobs_enabled, monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    _, detail = await _paid_scheduled_detail(db_session, test_user, balance=5000)
    await _make_due(db_session, detail.id)
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", False)

    service = BatchJobAdmissionService(db_session, admission_driver())
    assert await service.admit(detail.id, executor_id=uuid.uuid4()) is None

    job = await _load(db_session, detail.id)
    assert job.state == "failed"
    assert job.reason_code == "paid_plan_unsupported"
    hold = await db_session.scalar(select(CreditHold).where(CreditHold.job_id == detail.id))
    assert hold is None
