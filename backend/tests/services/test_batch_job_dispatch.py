# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Bounded dispatch claims each queued job once and survives broker failure."""

import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.models.system_setting import SystemSetting
from app.models.user import User
from app.schemas.batch_job import BatchJobSubmitRequest
from app.services.batch_job_dispatch_service import BatchJobDispatchService
from app.services.batch_job_monitor import BatchJobMonitorService
from app.services.batch_job_service import BatchJobService
from tests.conftest import test_engine
from tests.services.test_batch_job_runtime import (
    committed_queued_job as committed_queued_job,
)
from tests.services.test_batch_job_runtime import (
    load_job,
    make_driver,
    set_job,
    volume_operation,
)


@pytest_asyncio.fixture(autouse=True)
async def reset_dispatch_cursor():
    async with AsyncSession(test_engine) as db, db.begin():
        await db.execute(
            delete(SystemSetting).where(SystemSetting.key == "batch_jobs_dispatch_cursor")
        )
    yield


@pytest.mark.asyncio
async def test_dispatch_selects_queued_job_and_enqueues_only_its_id(committed_queued_job):
    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2020))
    driver = make_driver()
    sent = []

    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=1)

    assert report.selected == 1
    assert report.admitted == 1
    assert report.enqueued == 1
    assert sent == [str(fixture.job_id)]
    job = await load_job(fixture.job_id)
    assert job.state == "starting"
    assert job.reservation_active is True
    assert job.create_requested_at is None
    assert job.start_requested_at is None
    guard = await volume_operation(fixture.job_id)
    assert guard.state == "reserved"
    assert driver.created == []

    async with AsyncSession(test_engine) as db:
        duplicate = await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=1)
    assert duplicate.admitted == 0
    assert sent == [str(fixture.job_id)]


@pytest.mark.asyncio
async def test_broker_failure_leaves_a_monitor_recoverable_starting_job(
    committed_queued_job,
):
    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2020))
    driver = make_driver()

    def enqueue(_job_id):
        raise RuntimeError("broker down")

    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(db, driver, enqueue=enqueue).dispatch(limit=1)

    assert report.admitted == 1
    assert report.enqueued == 0
    assert report.errors == 1
    job = await load_job(fixture.job_id)
    assert job.state == "starting"
    assert job.reservation_active is True

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)
    assert observation.action == "running"
    job = await load_job(fixture.job_id)
    assert job.state == "running"
    assert job.container_id is not None
    assert driver.started == [job.container_id]


@pytest.mark.asyncio
async def test_owner_capacity_waits_without_creating_a_runtime(committed_queued_job, monkeypatch):
    fixture = committed_queued_job
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_max_active_per_owner", 1)
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2019))

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, fixture.owner_id)
        second = await BatchJobService(db).submit(
            owner,
            uuid.uuid4().hex,
            BatchJobSubmitRequest(
                name="second job",
                revision_id=fixture.resources.revision.id,
                plan_id=fixture.resources.plan.id,
                volume_id=fixture.resources.volume.id,
                argv=["true"],
                max_runtime_seconds=300,
            ),
        )
    await set_job(second.id, created_at=utc_now().replace(year=2020))

    driver = make_driver()
    sent = []
    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=2)

    assert report.admitted == 1
    assert report.waiting >= 1
    assert len(sent) == 1
    first = await load_job(fixture.job_id)
    waiting = await load_job(second.id)
    assert first.state == "starting"
    assert waiting.state == "queued"
    assert waiting.reason_code == "waiting_capacity"
    assert driver.created == []


@pytest.mark.asyncio
async def test_expired_queued_job_finishes_without_a_runtime(committed_queued_job):
    fixture = committed_queued_job
    await set_job(
        fixture.job_id,
        created_at=utc_now().replace(year=2019),
        queue_expires_at=utc_now().replace(year=2019),
    )
    driver = make_driver()
    sent = []

    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=1)

    assert report.admitted == 0
    assert report.failed == 1
    assert sent == []
    job = await load_job(fixture.job_id)
    assert job.state == "expired"
    assert job.reason_code == "queue_expired"
    assert driver.created == []


@pytest.mark.asyncio
async def test_admission_is_not_selected_twice_after_terminal(committed_queued_job):
    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2018))
    driver = make_driver()
    sent = []
    async with AsyncSession(test_engine) as db:
        first = await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=1)
    assert first.admitted == 1
    await set_job(fixture.job_id, state="succeeded", outcome_code="succeeded")
    async with AsyncSession(test_engine) as db:
        second = await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=1)
    assert second.admitted == 0
    assert len(sent) == 1
    assert (await load_job(fixture.job_id)).state == "succeeded"


@pytest.mark.asyncio
async def test_dispatch_bound_rejects_invalid_values(committed_queued_job):
    async with AsyncSession(test_engine) as db:
        service = BatchJobDispatchService(db, make_driver())
        for value in (0, -1, 101, True, "10"):
            with pytest.raises(ValueError, match="between 1 and 100"):
                await service.dispatch(limit=value)


@pytest.mark.asyncio
async def test_dispatch_scan_orders_by_created_at_and_id(committed_queued_job):
    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2017))
    async with AsyncSession(test_engine) as db:
        service = BatchJobDispatchService(db, make_driver(), enqueue=lambda _job: None)
        async with db.begin():
            ids = await service._scan_batch(5)
    assert ids
    assert ids[0] == fixture.job_id


@pytest.mark.asyncio
async def test_dispatch_default_limit_and_report_shape(committed_queued_job):
    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2016))
    sent = []
    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(db, make_driver(), enqueue=sent.append).dispatch()
    assert report.admitted == 1
    assert report.as_dict()["enqueued"] == 1


@pytest.mark.asyncio
async def test_default_enqueue_delivers_an_opaque_id(monkeypatch):
    from app.services.batch_job_dispatch_service import _default_enqueue

    delivered = []
    monkeypatch.setattr(
        "app.tasks.run_batch_job",
        SimpleNamespace(delay=delivered.append),
    )
    _default_enqueue("job-id")
    assert delivered == ["job-id"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cursor_value",
    [
        "not-json",
        '{"version": 2, "created_at": "2026-01-01T00:00:00", "id": "' + str(uuid.uuid4()) + '"}',
        '{"version": 1, "created_at": "2026-01-01T00:00:00+00:00", "id": "bad-id"}',
    ],
)
async def test_malformed_dispatch_cursors_are_ignored(committed_queued_job, cursor_value):
    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2015))
    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            SystemSetting(
                key="batch_jobs_dispatch_cursor",
                value=cursor_value,
                updated_at=utc_now(),
            )
        )
    sent = []
    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(db, make_driver(), enqueue=sent.append).dispatch(
            limit=1
        )
    assert report.admitted == 1
    assert sent == [str(fixture.job_id)]


@pytest.mark.asyncio
async def test_dispatch_requires_a_clean_session_but_rolls_back_open_transactions(
    committed_queued_job,
):

    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2014))
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        db.add(
            BatchJob(
                user_id=fixture.owner_id,
                name="dirty",
                idempotency_key_hash=uuid.uuid4().hex * 2,
                request_fingerprint=uuid.uuid4().hex * 2,
                revision_id=fixture.revision_id,
                plan_id=fixture.plan_id,
                volume_id=fixture.volume_id,
                argv=["true"],
                max_runtime_seconds=60,
                revision_snapshot={},
                plan_snapshot={},
                volume_snapshot={},
                fencing_token=uuid.uuid4(),
            )
        )
        with pytest.raises(RuntimeError, match="clean session"):
            await BatchJobDispatchService(db, make_driver()).dispatch(limit=1)
        await db.rollback()

    async with AsyncSession(test_engine) as db:
        await db.execute(select(BatchJob.id).limit(1))
        report = await BatchJobDispatchService(
            db, make_driver(), enqueue=lambda _id: None
        ).dispatch(limit=1)
    assert report.admitted == 1


@pytest.mark.asyncio
async def test_dispatch_handles_deleted_and_in_flight_outcomes(committed_queued_job, monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2013))
    driver = make_driver()
    service_admission = SimpleNamespace()

    async def delete_then_return_none(job_id, *, executor_id):
        await set_job(job_id, state="cancelled")
        async with AsyncSession(test_engine) as db, db.begin():
            await db.execute(delete(BatchJob).where(BatchJob.id == job_id))
        return None

    service_admission.admit = delete_then_return_none
    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(
            db,
            driver,
            admission=service_admission,
            enqueue=lambda _id: None,
        ).dispatch(limit=1)
    assert report.selected == 1
    assert report.admitted == 0

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        second = await BatchJobService(db).submit(
            await db.get(User, fixture.owner_id),
            uuid.uuid4().hex,
            BatchJobSubmitRequest(
                name="in-flight",
                revision_id=fixture.resources.revision.id,
                plan_id=fixture.resources.plan.id,
                volume_id=fixture.resources.volume.id,
                argv=["true"],
                max_runtime_seconds=300,
            ),
        )
    await set_job(second.id, state="starting", created_at=utc_now().replace(year=2012))
    async with AsyncSession(test_engine) as db:
        outcome = await BatchJobDispatchService(db, driver)._outcome(second.id)
    assert outcome == "waiting"


@pytest.mark.asyncio
async def test_dispatch_counts_admission_errors_and_awaits_async_enqueue(
    committed_queued_job,
):
    fixture = committed_queued_job
    await set_job(fixture.job_id, created_at=utc_now().replace(year=2011))
    driver = make_driver()
    sent = []

    async def enqueue(job_id):
        sent.append(job_id)

    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(db, driver, enqueue=enqueue).dispatch(limit=1)
    assert report.admitted == 1
    assert report.enqueued == 1
    assert sent == [str(fixture.job_id)]

    await set_job(fixture.job_id, state="queued", created_at=utc_now().replace(year=2010))
    broken_admission = SimpleNamespace(admit=AsyncMockSideEffect())

    async with AsyncSession(test_engine) as db:
        failed = await BatchJobDispatchService(
            db,
            driver,
            admission=broken_admission,
            enqueue=enqueue,
        ).dispatch(limit=1)
    assert failed.selected == 1
    assert failed.errors == 1
    assert failed.admitted == 0


class AsyncMockSideEffect:
    async def __call__(self, job_id, *, executor_id):
        raise RuntimeError("admission unavailable")


def test_dispatch_worker_boundary_uses_loop_owned_resources(monkeypatch):
    import asyncio

    import app.services.batch_job_dispatch_service as dispatch_module
    import app.services.operation_runner as runner

    observed = {}

    class FakeService:
        def __init__(self, db, driver):
            observed["db"] = db
            observed["driver"] = driver

        async def dispatch(self, limit=None):
            observed["limit"] = limit
            return "dispatched"

    class Context:
        async def __aenter__(self):
            return SimpleNamespace(db="db", driver="driver")

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(dispatch_module, "BatchJobDispatchService", FakeService)
    monkeypatch.setattr(runner, "operation_resources", lambda: Context())
    monkeypatch.setattr(
        runner,
        "run_operation",
        lambda fn, timeout_seconds: asyncio.run(fn()),
    )
    result = dispatch_module.run_batch_job_dispatch(timeout_seconds=5, limit=7)
    assert result == "dispatched"
    assert observed["limit"] == 7
