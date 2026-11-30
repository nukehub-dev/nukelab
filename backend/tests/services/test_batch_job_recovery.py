# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Batch job recovery: stale inspections, retained guards and cleanup retry."""

import uuid
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.system_setting import SystemSetting
from app.models.worker_heartbeat import WorkerHeartbeat
from app.services.batch_job_reconciliation import (
    SCAN_STATE_KEY,
    BatchJobReconciliationService,
)
from tests.conftest import test_engine
from tests.services.test_batch_job_runtime import (
    committed_admitted_job as committed_admitted_job,
)
from tests.services.test_batch_job_runtime import (
    load_job,
    make_driver,
    set_job,
    volume_operation,
)


async def register_stopped_worker(executor_id, *, state="stopped", heartbeat_at=None):
    if executor_id is None:
        return
    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            WorkerHeartbeat(
                executor_id=executor_id,
                hostname="recovery-test",
                pid=1,
                schema_version="test",
                state=state,
                heartbeat_at=heartbeat_at or utc_now(),
            )
        )


async def stale_running(driver, fixture, **info):
    editor = await set_job(
        fixture.job_id,
        state="running",
        container_id="job-container",
        started_at=utc_now() - timedelta(minutes=1),
        deadline_at=utc_now() + timedelta(minutes=9),
        heartbeat_at=utc_now() - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
    )
    info.setdefault("status", "running")
    info.setdefault("started_at", utc_now() - timedelta(minutes=1))
    driver.add_job_container(editor, container_id="job-container", **info)
    return editor


@pytest.mark.asyncio
async def test_stale_heartbeat_triggers_inspection_not_takeover(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    old = await stale_running(driver, fixture)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        report = await BatchJobReconciliationService(db, driver).scan(limit=5)

    assert report.scanned >= 1
    assert report.started >= 1
    assert driver.created == []
    assert driver.started == []
    job = await load_job(fixture.job_id)
    assert job.state == "running"
    assert job.heartbeat_at > old.heartbeat_at
    assert job.reservation_active is True


@pytest.mark.asyncio
async def test_fresh_heartbeat_is_not_selected_for_inspection(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="running",
        container_id="job-container",
        heartbeat_at=utc_now(),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobReconciliationService(db, driver)
        async with db.begin():
            candidates = await service._stale_candidates(10)
    assert fixture.job_id not in candidates
    assert driver.created == []


@pytest.mark.asyncio
async def test_started_job_is_never_started_again_after_stale_inspection(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    await set_job(
        fixture.job_id,
        state="starting",
        create_requested_at=now - timedelta(minutes=10),
        start_requested_at=now - timedelta(minutes=9),
        heartbeat_at=now - timedelta(minutes=10),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        report = await BatchJobReconciliationService(db, driver).scan(limit=5)

    assert report.recovery_required >= 1
    assert driver.created == []
    assert driver.started == []
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_recovery_required_row_retains_reservation_and_guard(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="recovery_required",
        heartbeat_at=utc_now()
        - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        report = await BatchJobReconciliationService(db, driver).scan(limit=5)
    assert report.retained >= 1
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_recovery_required_exited_runtime_is_finalized(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id="job-container",
        heartbeat_at=utc_now()
        - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 60),
        started_at=utc_now() - timedelta(minutes=10),
        deadline_at=utc_now() + timedelta(minutes=10),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="exited",
        exit_code=0,
        started_at=utc_now() - timedelta(minutes=2),
        finished_at=utc_now() - timedelta(minutes=1),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        report = await BatchJobReconciliationService(db, driver).scan(limit=5)

    assert report.finalized >= 1
    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "succeeded"


@pytest.mark.asyncio
async def test_cleanup_failure_is_recorded_and_retried(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="failed",
        outcome_code="failed",
        reason_code="nonzero_exit",
        finished_at=utc_now(),
        container_id="job-container",
        cleanup_state="pending",
        cleanup_attempts=0,
        reservation_active=False,
    )
    driver.add_job_container(editor, container_id="job-container", status="exited", exit_code=1)
    driver.delete_side_effect = RuntimeError("daemon busy")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        report = await BatchJobReconciliationService(db, driver).scan(limit=10)
    assert report.cleanup_pending >= 1
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.cleanup_state == "pending"
    assert job.cleanup_attempts == 1

    driver.delete_side_effect = None
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        report = await BatchJobReconciliationService(db, driver).scan(limit=10)
    assert report.cleanup_completed >= 1
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.cleanup_state == "complete"
    assert job.cleanup_attempts == 2


@pytest.mark.asyncio
async def test_scan_state_is_persisted_without_identifiers(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await stale_running(driver, fixture)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        await BatchJobReconciliationService(db, driver).scan(limit=5)
    async with AsyncSession(test_engine) as db:
        state = await db.get(SystemSetting, SCAN_STATE_KEY)
    assert state is not None
    assert '"report"' in state.value
    assert str(fixture.job_id) not in state.value
    assert str(fixture.owner_id) not in state.value


@pytest.mark.asyncio
async def test_recovery_scan_bound_is_validated(committed_admitted_job):
    driver = committed_admitted_job.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobReconciliationService(db, driver)
        for value in (0, 501, True, "5"):
            with pytest.raises(ValueError, match="between 1 and 500"):
                await service.scan(limit=value)


def stale_heartbeat() -> datetime:
    return utc_now() - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5)


async def inspect(fixture, driver):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        return await BatchJobReconciliationService(db, driver).inspect(fixture.job_id)


@pytest.mark.asyncio
async def test_inspect_running_container_is_read_only(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await stale_running(driver, fixture)
    before = await load_job(fixture.job_id)
    before_guard = await volume_operation(fixture.job_id)

    decision = await inspect(fixture, driver)

    assert decision.state == "running"
    assert decision.terminal_state is None
    assert decision.reason_code == "runtime_running"
    assert decision.proof_source == "runtime_inspection"
    assert decision.runtime_state == "present"
    assert decision.liveness == "ambiguous"
    assert decision.exit_code is None

    after = await load_job(fixture.job_id)
    assert after.state == before.state
    assert after.heartbeat_at == before.heartbeat_at
    assert after.container_id == before.container_id
    assert after.reservation_active is True
    assert after.updated_at == before.updated_at
    assert (await volume_operation(fixture.job_id)).state == before_guard.state
    assert driver.created == []
    assert driver.started == []
    assert driver.stopped == []
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_inspect_absent_runtime_after_preparation_ack_is_reconcilable(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="recovery_required",
        prepare_requested_at=utc_now() - timedelta(minutes=11),
        prepared_at=utc_now() - timedelta(minutes=10),
        heartbeat_at=stale_heartbeat(),
    )
    job = await load_job(fixture.job_id)
    await register_stopped_worker(job.executor_id)

    decision = await inspect(fixture, driver)

    assert decision.state == "recovery_required"
    assert decision.terminal_state == "failed"
    assert decision.reason_code == "runtime_absent"
    assert decision.proof_source == "runtime_inspection"
    assert decision.runtime_state == "absent"
    assert decision.liveness == "stopped"
    assert decision.exit_code is None
    assert decision.observed_finished_at is None
    assert decision.release_proof is not None
    assert driver.created == []
    assert driver.started == []


@pytest.mark.asyncio
async def test_inspect_absent_runtime_with_live_executor_is_ambiguous(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id="job-container",
        create_requested_at=utc_now() - timedelta(minutes=10),
        heartbeat_at=utc_now(),
    )

    decision = await inspect(fixture, driver)

    assert decision.terminal_state is None
    assert decision.reason_code == "executor_live"
    assert decision.proof_source == "none"
    assert decision.runtime_state == "absent"
    assert decision.liveness == "alive"
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_inspect_absent_runtime_without_checkpoint_is_ambiguous(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id=None,
        create_requested_at=None,
        start_requested_at=None,
        heartbeat_at=stale_heartbeat(),
    )

    decision = await inspect(fixture, driver)

    assert decision.terminal_state is None
    assert decision.reason_code == "runtime_unverifiable"
    assert decision.proof_source == "none"
    assert decision.runtime_state == "absent"
    assert decision.liveness == "ambiguous"


@pytest.mark.asyncio
async def test_inspect_exited_runtime_is_reconcilable(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id="job-container",
        heartbeat_at=stale_heartbeat(),
        started_at=now - timedelta(minutes=10),
        deadline_at=now + timedelta(minutes=10),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="exited",
        exit_code=0,
        started_at=now - timedelta(minutes=2),
        finished_at=now - timedelta(minutes=1),
    )

    decision = await inspect(fixture, driver)

    assert decision.state == "recovery_required"
    assert decision.terminal_state == "succeeded"
    assert decision.reason_code == "exit_zero"
    assert decision.proof_source == "runtime_inspection"
    assert decision.runtime_state == "present"
    assert decision.exit_code == 0
    assert decision.observed_started_at is not None
    assert decision.observed_finished_at is not None
    assert (await load_job(fixture.job_id)).state == "recovery_required"
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_inspect_exited_runtime_without_exit_code_is_ambiguous(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id="job-container",
        heartbeat_at=stale_heartbeat(),
        started_at=now - timedelta(minutes=10),
        deadline_at=now + timedelta(minutes=10),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="exited",
        exit_code=None,
        started_at=now - timedelta(minutes=2),
        finished_at=now - timedelta(minutes=1),
    )

    decision = await inspect(fixture, driver)

    assert decision.terminal_state is None
    assert decision.reason_code == "runtime_unverifiable"
    assert decision.runtime_state == "present"
    assert decision.exit_code is None


@pytest.mark.asyncio
async def test_inspect_identity_mismatch_is_ambiguous(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id="job-container",
        heartbeat_at=stale_heartbeat(),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="exited",
        exit_code=0,
        labels={"nukelab.job.fence": str(uuid.uuid4())},
        started_at=now - timedelta(minutes=2),
        finished_at=now - timedelta(minutes=1),
    )

    decision = await inspect(fixture, driver)

    assert decision.terminal_state is None
    assert decision.reason_code == "runtime_unverifiable"
    assert decision.proof_source == "none"
    assert decision.runtime_state == "ambiguous"


@pytest.mark.asyncio
async def test_inspect_unavailable_daemon_is_ambiguous(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id="job-container",
        create_requested_at=utc_now() - timedelta(minutes=10),
        heartbeat_at=stale_heartbeat(),
    )

    async def unavailable(container_id):
        raise RuntimeError("daemon unavailable")

    driver.get_container_info = unavailable

    decision = await inspect(fixture, driver)

    assert decision.terminal_state is None
    assert decision.reason_code == "runtime_unverifiable"
    assert decision.proof_source == "none"
    assert decision.runtime_state == "ambiguous"


@pytest.mark.asyncio
async def test_inspect_does_not_adopt_an_unrecorded_container_id(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id=None,
        heartbeat_at=stale_heartbeat(),
        started_at=now - timedelta(minutes=10),
        deadline_at=now + timedelta(minutes=10),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="exited",
        exit_code=0,
        started_at=now - timedelta(minutes=2),
        finished_at=now - timedelta(minutes=1),
    )

    decision = await inspect(fixture, driver)

    assert decision.terminal_state is None
    assert decision.reason_code == "runtime_unverifiable"
    job = await load_job(fixture.job_id)
    assert job.container_id is None
    assert job.state == "recovery_required"
    assert driver.deleted == []


def test_reconcile_decision_contract_rejects_unsafe_codes_and_states():
    from app.services.batch_job_reconciliation import BatchJobReconcileDecision

    base = {
        "job_id": uuid.uuid4(),
        "state": "running",
        "terminal_state": None,
        "reason_code": "runtime_running",
        "proof_source": "none",
        "exit_code": None,
        "runtime_state": "present",
        "liveness": "ambiguous",
    }
    assert BatchJobReconcileDecision(**base).reason_code == "runtime_running"
    for changes in (
        {"state": "Bad State"},
        {"reason_code": "Bad Code"},
        {"proof_source": "Bad Code"},
        {"terminal_state": "queued"},
        {"runtime_state": "unknown"},
        {"liveness": "unknown"},
        {"terminal_state": "failed"},
        {"release_proof": object()},
    ):
        with pytest.raises(ValueError):
            BatchJobReconcileDecision(**{**base, **changes})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cursor_value",
    [
        "not-json",
        "[]",
        '{"version": 2, "created_at": "2026-01-01T00:00:00", "id": "' + str(uuid.uuid4()) + '"}',
        '{"version": 1, "created_at": "2026-01-01T00:00:00", "id": "not-a-uuid"}',
    ],
)
async def test_scan_ignores_a_malformed_durable_cursor(db_session, cursor_value):
    async with db_session.begin():
        setting = await db_session.get(SystemSetting, "batch_jobs_recovery_scan_cursor")
        if setting is None:
            db_session.add(
                SystemSetting(
                    key="batch_jobs_recovery_scan_cursor",
                    value=cursor_value,
                    updated_at=utc_now(),
                )
            )
        else:
            setting.value = cursor_value
            setting.updated_at = utc_now()
    report = await BatchJobReconciliationService(db_session, make_driver()).scan(limit=5)
    assert report.scanned == 0


@pytest.mark.asyncio
async def test_scan_accepts_an_aware_durable_cursor(db_session):
    import json
    from datetime import UTC

    value = json.dumps(
        {
            "version": 1,
            "created_at": utc_now().replace(tzinfo=UTC).isoformat(),
            "id": str(uuid.uuid4()),
        }
    )
    async with db_session.begin():
        setting = await db_session.get(SystemSetting, "batch_jobs_recovery_scan_cursor")
        if setting is None:
            db_session.add(
                SystemSetting(
                    key="batch_jobs_recovery_scan_cursor",
                    value=value,
                    updated_at=utc_now(),
                )
            )
        else:
            setting.value = value
            setting.updated_at = utc_now()

    report = await BatchJobReconciliationService(db_session, make_driver()).scan()
    assert report.scanned == 0


@pytest.mark.asyncio
async def test_scan_requires_a_clean_session_but_rolls_back_open_transactions(
    committed_admitted_job,
):
    from app.models.batch_job import BatchJob

    fixture = committed_admitted_job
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
            await BatchJobReconciliationService(db, make_driver()).scan(limit=1)
        await db.rollback()

    await set_job(
        fixture.job_id,
        state="running",
        container_id="job-container",
        heartbeat_at=utc_now() - timedelta(days=1),
    )
    fixture.driver.add_job_container(
        await load_job(fixture.job_id),
        container_id="job-container",
        status="running",
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        await db.execute(select(BatchJob.id).limit(1))
        assert db.in_transaction()
        report = await BatchJobReconciliationService(db, make_driver()).scan(limit=1)
    assert report.scanned >= 1


@pytest.mark.asyncio
async def test_inspect_classifies_missing_terminal_and_unreservable_rows(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        missing = await BatchJobReconciliationService(db, driver).inspect(uuid.uuid4())
    assert missing.state == "unknown"
    assert missing.reason_code == "job_not_found"

    await set_job(fixture.job_id, state="succeeded", outcome_code="succeeded")
    terminal = await inspect(fixture, driver)
    assert terminal.state == "succeeded"
    assert terminal.reason_code == "job_terminal"

    await set_job(fixture.job_id, state="queued", reservation_active=False)
    inactive = await inspect(fixture, driver)
    assert inactive.state == "queued"
    assert inactive.reason_code == "job_not_reconcilable"


@pytest.mark.asyncio
async def test_inspect_absent_checkpoint_with_ambiguous_executor_is_retained(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    await set_job(
        fixture.job_id,
        state="recovery_required",
        create_requested_at=utc_now() - timedelta(minutes=5),
        container_id=None,
        executor_id=None,
        heartbeat_at=stale_heartbeat(),
    )

    decision = await inspect(fixture, fixture.driver)

    assert decision.terminal_state is None
    assert decision.reason_code == "runtime_unverifiable"
    assert decision.runtime_state == "absent"
    assert decision.liveness == "ambiguous"


@pytest.mark.asyncio
async def test_inspect_distinguishes_created_and_unexpected_runtime_states(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        container_id="job-container",
        heartbeat_at=stale_heartbeat(),
    )
    driver.add_job_container(editor, container_id="job-container", status="created")

    created = await inspect(fixture, driver)
    assert created.reason_code == "runtime_not_started"
    assert created.runtime_state == "present"

    driver.containers["job-container"]["State"].update({"Status": "paused", "Running": False})
    paused = await inspect(fixture, driver)
    assert paused.terminal_state is None
    assert paused.reason_code == "runtime_unverifiable"
    assert paused.runtime_state == "present"


@pytest.mark.asyncio
async def test_scan_without_candidates_keeps_the_rotation_cursor(db_session):
    async with db_session.begin():
        setting = await db_session.get(SystemSetting, "batch_jobs_recovery_scan_cursor")
        if setting is not None:
            await db_session.delete(setting)

    report = await BatchJobReconciliationService(db_session, make_driver()).scan()
    assert report.scanned == 0
    assert await db_session.get(SystemSetting, "batch_jobs_recovery_scan_cursor") is None


@pytest.mark.asyncio
async def test_scan_counts_observation_errors_and_continues(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await stale_running(driver, fixture)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobReconciliationService(db, driver)

        async def broken(_job_id, **_kwargs):
            raise RuntimeError("observation deferred")

        service.monitor.observe_job = broken
        report = await service.scan(limit=5)
    assert report.scanned >= 1
    assert report.errors >= 1
    assert report.observed == 0


@pytest.mark.asyncio
async def test_scan_counts_cleanup_errors_and_continues(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="failed",
        outcome_code="failed",
        finished_at=utc_now(),
        reservation_active=False,
        cleanup_state="pending",
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobReconciliationService(db, driver)
        service.monitor.observe_job = lambda *args, **kwargs: _empty_observation(fixture)
        service.finalizer.cleanup = _broken_cleanup
        report = await service.scan(limit=5)
    assert report.cleanup_retried >= 1
    assert report.errors >= 1


async def _empty_observation(fixture):
    from app.services.batch_job_monitor import JobObservation

    return JobObservation(job_id=fixture.job_id, action="retained")


async def _broken_cleanup(_job_id):
    raise RuntimeError("cleanup deferred")


@pytest.mark.asyncio
async def test_scan_survives_cursor_persistence_failure(committed_admitted_job, monkeypatch):
    fixture = committed_admitted_job
    driver = fixture.driver
    await stale_running(driver, fixture)
    import app.services.batch_job_reconciliation as reconciliation

    def broken(_cursor):
        raise RuntimeError("cursor encode failed")

    monkeypatch.setattr(reconciliation, "_encode_cursor", broken)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        report = await BatchJobReconciliationService(db, driver).scan(limit=5)
    assert report.scanned >= 1
