# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Batch job monitoring: observe identity, stop safely and finalize once."""

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJobLog
from app.models.user import User
from app.services.batch_job_monitor import BatchJobMonitorService
from app.services.batch_job_service import BatchJobService
from tests.conftest import test_engine
from tests.services.test_batch_job_runtime import (
    committed_admitted_job as committed_admitted_job,
)
from tests.services.test_batch_job_runtime import (
    load_job,
    set_job,
    volume_operation,
)


async def promote(driver, fixture, *, state="running", **info):
    container_id = info.pop("container_id", "job-container")
    editor = await set_job(
        fixture.job_id,
        state=state,
        container_id=container_id,
    )
    info.setdefault("started_at", utc_now() - timedelta(minutes=1))
    driver.add_job_container(editor, container_id=container_id, **info)
    return editor


@pytest.mark.asyncio
async def test_running_job_refreshes_heartbeat_and_deadline(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    job = await promote(driver, fixture, status="running")
    old_heartbeat = job.heartbeat_at

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "running"
    updated = await load_job(fixture.job_id)
    assert updated.state == "running"
    assert updated.heartbeat_at is not None and updated.heartbeat_at >= old_heartbeat
    assert updated.started_at is not None
    assert updated.deadline_at == updated.started_at + timedelta(seconds=600)
    assert updated.start_observed_at is not None


@pytest.mark.asyncio
async def test_natural_zero_exit_succeeds_with_bounded_logs(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    driver.logs = "hello from the job"
    finished = utc_now() - timedelta(seconds=2)
    await promote(
        driver,
        fixture,
        status="exited",
        exit_code=0,
        started_at=utc_now() - timedelta(minutes=1),
        finished_at=finished,
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "succeeded"
    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.outcome_code == "succeeded"
    assert job.exit_code == 0
    assert job.proof_class == "runtime"
    assert job.reservation_active is False
    assert job.cleanup_state == "complete"
    assert job.cleanup_attempts == 1
    assert job.log_state == "available"
    assert job.log_size_bytes == len("hello from the job")
    async with AsyncSession(test_engine) as db:
        payload = await db.get(BatchJobLog, fixture.job_id)
    assert payload is not None
    assert payload.text == "hello from the job"
    assert driver.deleted == [(job.container_id, False)]
    guard = await volume_operation(fixture.job_id)
    assert guard.state == "succeeded"


@pytest.mark.asyncio
async def test_nonzero_exit_fails_and_releases_guard(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await promote(
        driver,
        fixture,
        status="exited",
        exit_code=7,
        started_at=utc_now() - timedelta(minutes=1),
        finished_at=utc_now() - timedelta(seconds=1),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)
    assert observation.action == "failed"
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reason_code == "nonzero_exit"
    assert job.exit_code == 7
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
async def test_oom_kill_is_reported_as_failed(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await promote(
        driver,
        fixture,
        status="exited",
        exit_code=137,
        oom_killed=True,
        started_at=utc_now() - timedelta(minutes=1),
        finished_at=utc_now() - timedelta(seconds=1),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)
    assert observation.action == "failed"
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reason_code == "oom_killed"
    assert job.exit_code == 137


@pytest.mark.asyncio
async def test_deadline_stops_the_verified_runtime_and_times_out(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    job = await promote(driver, fixture, status="running")
    await set_job(
        fixture.job_id,
        started_at=utc_now() - timedelta(minutes=20),
        deadline_at=utc_now() - timedelta(seconds=1),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "timed_out"
    assert driver.stopped and driver.stopped[0][0] == job.container_id
    updated = await load_job(fixture.job_id)
    assert updated.state == "timed_out"
    assert updated.reason_code == "job_deadline_exceeded"
    assert updated.reservation_active is False
    assert updated.cleanup_state == "complete"


@pytest.mark.asyncio
async def test_cancelling_running_job_stops_and_finishes_cancelled(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    job = await promote(driver, fixture, status="running")
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, fixture.owner_id)
        cancelled = await BatchJobService(db).cancel(owner, fixture.job_id)
    assert cancelled.state == "cancelling"

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "cancelled"
    assert driver.stopped and driver.stopped[0][0] == job.container_id
    updated = await load_job(fixture.job_id)
    assert updated.state == "cancelled"
    assert updated.reason_code == "request_cancelled"
    assert updated.reservation_active is False


@pytest.mark.asyncio
async def test_natural_exit_before_stop_request_wins_over_cancellation(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    stop_at = utc_now()
    finished = stop_at - timedelta(seconds=30)
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        container_id="job-container",
        stop_requested_at=stop_at,
    )
    driver.add_job_container(
        editor,
        status="exited",
        exit_code=0,
        started_at=stop_at - timedelta(minutes=1),
        finished_at=finished,
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "succeeded"
    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.exit_code == 0
    assert driver.stopped == []


@pytest.mark.asyncio
async def test_log_tail_is_truncated_to_the_configured_budget(committed_admitted_job, monkeypatch):
    fixture = committed_admitted_job
    driver = fixture.driver
    monkeypatch.setattr(settings, "batch_jobs_log_tail_bytes", 10)
    driver.logs = "0123456789abcdef"
    await promote(
        driver,
        fixture,
        status="exited",
        exit_code=0,
        started_at=utc_now() - timedelta(minutes=1),
        finished_at=utc_now() - timedelta(seconds=1),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.log_state == "truncated"
    assert job.log_truncated is True
    assert job.log_size_bytes == 16
    async with AsyncSession(test_engine) as db:
        payload = await db.get(BatchJobLog, fixture.job_id)
    assert payload.text == "6789abcdef"
    assert payload.truncated is True


@pytest.mark.asyncio
async def test_log_capture_failure_keeps_the_exit_result(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    driver.log_error = RuntimeError("log driver unavailable")
    await promote(
        driver,
        fixture,
        status="exited",
        exit_code=0,
        started_at=utc_now() - timedelta(minutes=1),
        finished_at=utc_now() - timedelta(seconds=1),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.log_state == "unavailable"
    async with AsyncSession(test_engine) as db:
        assert await db.get(BatchJobLog, fixture.job_id) is None


@pytest.mark.asyncio
async def test_container_identity_mismatch_requires_recovery(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    job = await promote(driver, fixture, status="running")
    driver.containers[job.container_id]["Config"]["Labels"]["nukelab.job.fence"] = str(uuid.uuid4())

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    updated = await load_job(fixture.job_id)
    assert updated.state == "recovery_required"
    assert updated.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"
    assert driver.stopped == []


@pytest.mark.asyncio
async def test_missing_runtime_for_starting_job_starts_exactly_once(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "running"
    assert len(driver.created) == 1
    assert driver.started == ["created-1"]
    job = await load_job(fixture.job_id)
    assert job.state == "running"


@pytest.mark.asyncio
async def test_missing_runtime_for_running_job_requires_recovery(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="running",
        container_id="missing-container",
        container_name=f"nukelab-job-{fixture.job_id}",
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert driver.created == []


@pytest.mark.asyncio
async def test_created_container_is_started_when_no_start_was_issued(committed_admitted_job):
    from tests.services.test_batch_job_runtime import register_worker

    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="starting",
        create_requested_at=utc_now() - timedelta(seconds=5),
        container_id="created-only",
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    await register_worker(editor.executor_id, state="stopped")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "running"
    assert driver.started == ["created-only"]
    job = await load_job(fixture.job_id)
    assert job.state == "running"
    assert job.start_requested_at is not None


@pytest.mark.asyncio
async def test_created_container_after_start_checkpoint_requires_recovery(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    started = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="starting",
        create_requested_at=started - timedelta(seconds=10),
        start_requested_at=started,
        heartbeat_at=started - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
        container_id="created-only",
    )
    driver.add_job_container(editor, container_id="created-only", status="created")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    assert driver.started == []
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"


@pytest.mark.asyncio
async def test_cancelled_created_container_is_removed_and_journaled_zero_usage(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    stop_at = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=stop_at,
        create_requested_at=stop_at - timedelta(seconds=10),
        container_id="created-only",
    )
    driver.add_job_container(editor, container_id="created-only", status="created")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "cancelled"
    assert driver.started == []
    assert driver.deleted[0] == ("created-only", False)
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.started_at is None
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
async def test_monitor_bound_and_scan_are_bounded(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await promote(driver, fixture, status="running")
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobMonitorService(db, driver)
        with pytest.raises(ValueError, match="between 1 and 500"):
            await service.monitor(limit=0)
        report = await service.monitor(limit=1)
    assert report.scanned >= 1


@pytest.mark.asyncio
async def test_natural_124_before_deadline_is_not_a_timeout(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    await set_job(
        fixture.job_id,
        state="running",
        container_id="job-container",
        started_at=now - timedelta(minutes=10),
        deadline_at=now - timedelta(seconds=1),
    )
    driver.add_job_container(
        SimpleNamespace(
            id=fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            container_name=f"nukelab-job-{fixture.job_id}",
        ),
        container_id="job-container",
        status="exited",
        exit_code=124,
        started_at=now - timedelta(minutes=10),
        finished_at=now - timedelta(minutes=2),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "failed"
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reason_code == "nonzero_exit"
    assert job.exit_code == 124
    assert job.reservation_active is False


@pytest.mark.asyncio
async def test_oom_after_deadline_keeps_oom_precedence(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    await set_job(
        fixture.job_id,
        state="running",
        container_id="job-container",
        started_at=now - timedelta(minutes=10),
        deadline_at=now - timedelta(seconds=1),
    )
    driver.add_job_container(
        SimpleNamespace(
            id=fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            container_name=f"nukelab-job-{fixture.job_id}",
        ),
        container_id="job-container",
        status="exited",
        exit_code=137,
        oom_killed=True,
        started_at=now - timedelta(minutes=10),
        finished_at=now,
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "failed"
    job = await load_job(fixture.job_id)
    assert job.reason_code == "oom_killed"
    assert job.state == "failed"


@pytest.mark.asyncio
async def test_deadline_watchdog_runs_after_worker_loss(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    job = await promote(driver, fixture, status="running", container_id="job-container")
    stopped_executor = uuid.uuid4()
    await set_job(
        fixture.job_id,
        started_at=now - timedelta(minutes=20),
        deadline_at=now - timedelta(seconds=1),
        executor_id=stopped_executor,
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    from app.models.worker_heartbeat import WorkerHeartbeat

    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            WorkerHeartbeat(
                executor_id=stopped_executor,
                hostname="stopped-worker",
                pid=1,
                schema_version="test",
                state="stopped",
                heartbeat_at=now,
            )
        )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "timed_out"
    assert driver.stopped and driver.stopped[0][0] == job.container_id
    updated = await load_job(fixture.job_id)
    assert updated.state == "timed_out"
    assert updated.reason_code == "job_deadline_exceeded"
    assert updated.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
async def test_monitor_fast_path_skips_global_lock_for_fresh_running_row(
    committed_admitted_job, monkeypatch
):
    fixture = committed_admitted_job
    driver = fixture.driver
    await promote(driver, fixture, status="running")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        monitor = BatchJobMonitorService(db, driver)
        first = await monitor.observe_job(fixture.job_id)
        assert first.action == "running"

        calls = {"count": 0}
        import app.services.batch_job_runtime as runtime_module

        original = runtime_module.acquire_admission_lock

        async def counting_lock(session):
            calls["count"] += 1
            return await original(session)

        monkeypatch.setattr(runtime_module, "acquire_admission_lock", counting_lock)
        second = await monitor.observe_job(fixture.job_id)

    assert second.action == "running"
    assert calls["count"] == 0


@pytest.mark.asyncio
async def test_stale_live_executor_is_not_released(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="starting",
        create_requested_at=now - timedelta(seconds=30),
        start_requested_at=now - timedelta(seconds=20),
        container_id="created-only",
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    from app.models.worker_heartbeat import WorkerHeartbeat

    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            WorkerHeartbeat(
                executor_id=editor.executor_id,
                hostname="live-worker",
                pid=1,
                schema_version="test",
                state="running",
                heartbeat_at=now,
            )
        )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action in ("recovery_required", "retained", "deferred")
    assert driver.started == []
    job = await load_job(fixture.job_id)
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_dead_executor_with_surviving_helper_retains_reservation(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        create_requested_at=now - timedelta(minutes=1),
        start_requested_at=now - timedelta(seconds=30),
        container_id="created-only",
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    driver.add_prep_helper(fixture.job_id, status="exited")
    from app.models.worker_heartbeat import WorkerHeartbeat

    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            WorkerHeartbeat(
                executor_id=editor.executor_id,
                hostname="dead-worker",
                pid=1,
                schema_version="test",
                state="stopped",
                heartbeat_at=now,
            )
        )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_recent_unresolved_create_is_not_absence_proof(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="starting",
        create_requested_at=now - timedelta(seconds=5),
        container_id=None,
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    from app.models.worker_heartbeat import WorkerHeartbeat

    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            WorkerHeartbeat(
                executor_id=editor.executor_id,
                hostname="dead-worker",
                pid=1,
                schema_version="test",
                state="stopped",
                heartbeat_at=now,
            )
        )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action in ("recovery_required", "retained", "deferred")
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_monitor_default_limit_counts_observation_errors(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await promote(driver, fixture, status="running")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobMonitorService(db, driver)
        report = await service.monitor()

    assert report.scanned >= 1
    assert report.as_dict()["observed"] >= 1

    async def broken(_job_id, **_kwargs):
        raise RuntimeError("observation deferred")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobMonitorService(db, driver)
        service.observe_job = broken
        failed = await service.monitor(limit=5)
    assert failed.errors >= 1
    assert failed.observed == 0


@pytest.mark.asyncio
async def test_monitor_requires_a_clean_session_but_rolls_back_open_transactions(
    committed_admitted_job,
):
    from app.models.batch_job import BatchJob

    fixture = committed_admitted_job
    driver = fixture.driver
    await promote(driver, fixture, status="running")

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
            await BatchJobMonitorService(db, driver).monitor(limit=1)
        await db.rollback()

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        await db.execute(select(1))
        assert db.in_transaction()
        report = await BatchJobMonitorService(db, driver).monitor(limit=1)
    assert report.scanned >= 1


@pytest.mark.asyncio
async def test_observe_reports_missing_inactive_and_unobservable_rows(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobMonitorService(db, driver)
        missing = await service.observe_job(uuid.uuid4())
        assert missing.detail == "job_not_found"

    await set_job(fixture.job_id, reservation_active=False)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        inactive = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)
    assert inactive.detail == "not_active"

    await set_job(
        fixture.job_id,
        reservation_active=True,
        state="recovery_required",
        heartbeat_at=utc_now() - timedelta(days=1),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        retained = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)
    assert retained.action == "retained"
    assert retained.detail == "recovery_required"


@pytest.mark.asyncio
async def test_monitor_daemon_unavailable_escalates_to_recovery(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver

    async def unavailable(*args, **kwargs):
        raise RuntimeError("daemon unavailable")

    driver.get_container_info = unavailable
    driver.get_container_by_name = unavailable

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True


@pytest.mark.asyncio
async def test_missing_runtime_with_aged_create_and_dead_executor_retains(
    committed_admitted_job,
):
    from tests.services.test_batch_job_runtime import register_worker

    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="starting",
        create_requested_at=now - timedelta(seconds=settings.batch_jobs_stop_timeout_seconds + 5),
        container_id=None,
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    await register_worker(editor.executor_id, state="stopped")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    assert not driver.started
    assert not driver.deleted
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_cancelled_missing_prestart_job_settles_zero_usage(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=now,
        create_requested_at=None,
        container_id=None,
        started_at=None,
        heartbeat_at=now,
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "cancelled"
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.started_at is None
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
async def test_retained_prestart_cancel_settles_after_worker_replacement(
    committed_admitted_job,
):
    from tests.services.test_batch_job_runtime import register_worker

    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    executor = uuid.uuid4()
    stale_at = now - timedelta(seconds=settings.worker_heartbeat_stale_seconds + 5)
    await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        reservation_active=True,
        stop_requested_at=now,
        prepare_requested_at=now - timedelta(minutes=10),
        prepared_at=now - timedelta(minutes=9),
        container_id=None,
        started_at=None,
        executor_id=executor,
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    await register_worker(
        executor,
        state="running",
        heartbeat_at=stale_at,
        container_id="worker-1",
        container_started_at="2026-11-29T00:00:00Z",
        single_process_container=True,
    )
    driver.containers["worker-1"] = {
        "Id": "worker-1",
        "State": {
            "Running": True,
            "StartedAt": "2026-11-29T01:00:00Z",
        },
    }

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "cancelled"
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.started_at is None
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
async def test_created_recovery_row_with_dead_executor_is_resolved(
    committed_admitted_job,
):
    from tests.services.test_batch_job_runtime import register_worker

    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        create_requested_at=now - timedelta(minutes=5),
        container_id="created-only",
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    await register_worker(editor.executor_id, state="stopped")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "failed"
    assert driver.deleted[0] == ("created-only", False)
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reservation_active is False


@pytest.mark.asyncio
async def test_created_starting_row_with_unresolved_start_stays_retained(
    committed_admitted_job,
):
    from tests.services.test_batch_job_runtime import register_worker

    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="starting",
        create_requested_at=now - timedelta(minutes=5),
        start_requested_at=now - timedelta(minutes=4),
        container_id="created-only",
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    await register_worker(editor.executor_id, state="stopped")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    assert not driver.started
    assert not driver.deleted
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_running_recovery_row_honours_a_stop_request(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        container_id="job-container",
        stop_requested_at=now,
        started_at=now - timedelta(minutes=1),
        deadline_at=now + timedelta(minutes=5),
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="running",
        started_at=now - timedelta(minutes=1),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "cancelled"
    assert driver.stopped and driver.stopped[0][0] == "job-container"
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.reservation_active is False


@pytest.mark.asyncio
async def test_running_recovery_row_honours_a_passed_deadline(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        container_id="job-container",
        started_at=now - timedelta(minutes=20),
        deadline_at=now - timedelta(seconds=1),
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="running",
        started_at=now - timedelta(minutes=20),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "timed_out"
    job = await load_job(fixture.job_id)
    assert job.state == "timed_out"
    assert job.reason_code == "job_deadline_exceeded"


@pytest.mark.asyncio
async def test_running_recovery_row_without_action_is_retained(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        container_id="job-container",
        started_at=now - timedelta(minutes=1),
        deadline_at=now + timedelta(minutes=5),
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="running",
        started_at=now - timedelta(minutes=1),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "retained"
    assert observation.detail == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"


@pytest.mark.asyncio
async def test_running_deadline_is_derived_from_the_start_timestamp(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="running",
        container_id="job-container",
        started_at=now - timedelta(hours=2),
        deadline_at=None,
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="running",
        started_at=now - timedelta(hours=2),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "timed_out"
    job = await load_job(fixture.job_id)
    assert job.state == "timed_out"
    assert job.reason_code == "job_deadline_exceeded"


@pytest.mark.asyncio
async def test_recovery_conflict_keeps_an_unreleased_recovery_row(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        container_id="job-container",
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="running",
        labels={"nukelab.job.fence": str(uuid.uuid4())},
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "retained"
    assert observation.detail == "runtime_unverifiable"
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_owned_claim_without_a_heartbeat_escalates(committed_admitted_job, monkeypatch):
    fixture = committed_admitted_job
    driver = fixture.driver
    executor_id = uuid.uuid4()
    await set_job(
        fixture.job_id,
        state="starting",
        executor_id=executor_id,
        heartbeat_at=None,
    )
    monkeypatch.setattr("app.services.batch_job_monitor.current_executor_id", lambda: executor_id)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("daemon unavailable")

    driver.get_container_info = unavailable
    driver.get_container_by_name = unavailable

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"


def test_monitor_report_counts_every_observation_action():
    from app.services.batch_job_monitor import JobObservation, MonitorReport, _count_observation

    report = MonitorReport()
    job_id = uuid.uuid4()
    for action in ("running", "succeeded", "failed", "timed_out", "recovery_required"):
        _count_observation(report, JobObservation(job_id=job_id, action=action))
    for action in ("retained", "noop", "deferred", "other"):
        _count_observation(report, JobObservation(job_id=job_id, action=action))
    assert report.as_dict() == {
        "scanned": 0,
        "observed": 9,
        "started": 1,
        "finalized": 3,
        "recovery_required": 1,
        "retained": 3,
        "errors": 0,
    }


@pytest.mark.asyncio
async def test_recorded_runtime_identity_cannot_be_replaced_by_name(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="starting",
        container_id="stale-identity",
        create_requested_at=utc_now() - timedelta(minutes=5),
        heartbeat_at=utc_now()
        - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    driver.add_job_container(editor, container_id="renamed-runtime", status="created")
    driver.names[editor.container_name] = "renamed-runtime"

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    assert not driver.started
    assert not driver.deleted
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_unexpected_runtime_status_escalates_to_recovery(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await promote(driver, fixture, status="paused")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"


@pytest.mark.asyncio
async def test_missing_runtime_on_a_recovery_row_is_retained(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        container_id="missing-runtime",
        heartbeat_at=utc_now() - timedelta(days=1),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "retained"
    assert observation.detail == "runtime_unverifiable"
    job = await load_job(fixture.job_id)
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_created_recovery_row_with_an_ambiguous_executor_is_retained(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        create_requested_at=utc_now() - timedelta(minutes=5),
        container_id="created-only",
        executor_id=None,
        heartbeat_at=utc_now() - timedelta(days=1),
    )
    driver.add_job_container(editor, container_id="created-only", status="created")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(
            fixture.job_id, allow_recovery=True
        )

    assert observation.action == "retained"
    assert observation.detail == "created_unstarted"
    assert driver.started == []
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_owned_live_create_claim_defers_recovery(committed_admitted_job, monkeypatch):
    fixture = committed_admitted_job
    driver = fixture.driver
    executor_id = uuid.uuid4()
    await set_job(
        fixture.job_id,
        state="starting",
        executor_id=executor_id,
        heartbeat_at=utc_now(),
    )
    monkeypatch.setattr("app.services.batch_job_monitor.current_executor_id", lambda: executor_id)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("daemon unavailable")

    driver.get_container_info = unavailable
    driver.get_container_by_name = unavailable

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        observation = await BatchJobMonitorService(db, driver).observe_job(fixture.job_id)

    assert observation.action == "deferred"
    job = await load_job(fixture.job_id)
    assert job.state == "starting"
    assert job.reservation_active is True


def test_deadline_helper_derives_from_the_start_timestamp():
    from app.services.batch_job_monitor import _deadline_passed

    now = utc_now()
    snapshot = SimpleNamespace(
        deadline_at=None,
        started_at=now - timedelta(seconds=601),
        max_runtime_seconds=600,
    )
    assert _deadline_passed(snapshot) is True
    snapshot.started_at = now
    assert _deadline_passed(snapshot) is False
    snapshot.started_at = None
    assert _deadline_passed(snapshot) is False
