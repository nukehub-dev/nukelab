# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Batch job finalizer: release-proof rechecks and idempotent container cleanup."""

import uuid
from dataclasses import replace
from datetime import timedelta

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.container.driver import ContainerDriverError
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.services.batch_job_admission_service import JobAdmissionError
from app.services.batch_job_finalizer import BatchJobFinalizer, JobReleaseProof
from tests.conftest import test_engine
from tests.services.test_batch_job_runtime import (
    committed_admitted_job as committed_admitted_job,
)
from tests.services.test_batch_job_runtime import (
    committed_queued_job as committed_queued_job,
)
from tests.services.test_batch_job_runtime import (
    load_job,
    make_driver,
    set_job,
    volume_operation,
)


async def terminal_job(fixture, *, cleanup_state="pending", **values):
    now = utc_now()
    values.setdefault("container_id", None)
    values.setdefault("cleanup_attempts", 0)
    return await set_job(
        fixture.job_id,
        state="failed",
        outcome_code="failed",
        reason_code="nonzero_exit",
        finished_at=now,
        result_recorded_at=now,
        reservation_active=False,
        cleanup_state=cleanup_state,
        **values,
    )


async def cleanup(fixture, driver):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        return await BatchJobFinalizer(db, driver).cleanup(fixture.job_id)


@pytest.mark.asyncio
async def test_cleanup_resolves_and_removes_the_recorded_container_name(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await terminal_job(fixture, container_id=None)
    driver.add_job_container(editor, container_id="named-runtime", status="exited", exit_code=1)

    result = await cleanup(fixture, driver)

    assert result.state == "complete"
    assert result.attempts == 1
    assert result.retained is False
    assert driver.deleted == [("named-runtime", False)]
    job = await load_job(fixture.job_id)
    assert job.cleanup_state == "complete"
    assert job.cleanup_attempts == 1
    assert job.last_cleanup_at is not None


@pytest.mark.asyncio
async def test_cleanup_treats_a_strictly_absent_name_as_already_removed(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, container_id=None)

    result = await cleanup(fixture, driver)

    assert result.state == "complete"
    assert driver.deleted == []
    job = await load_job(fixture.job_id)
    assert job.cleanup_state == "complete"
    assert job.cleanup_attempts == 1


@pytest.mark.asyncio
async def test_cleanup_without_identity_or_name_is_a_noop_completion(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, container_id=None, container_name=None)

    result = await cleanup(fixture, driver)

    assert result.state == "complete"
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_cleanup_retains_the_row_when_name_lookup_fails(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, container_id=None)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("daemon unavailable")

    driver.get_container_by_name = unavailable

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert result.retained is True
    assert driver.deleted == []
    job = await load_job(fixture.job_id)
    assert job.cleanup_state == "pending"
    assert job.cleanup_attempts == 1


@pytest.mark.asyncio
async def test_cleanup_retains_the_row_when_strict_name_inspection_fails(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, container_id=None)

    async def unavailable(_identifier):
        raise RuntimeError("daemon unavailable")

    driver.get_container_info = unavailable

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert result.retained is True
    assert driver.deleted == []
    job = await load_job(fixture.job_id)
    assert job.cleanup_attempts == 1


@pytest.mark.asyncio
async def test_cleanup_never_removes_a_colliding_name_with_foreign_labels(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await terminal_job(fixture, container_id=None)
    driver.add_job_container(
        editor,
        container_id="foreign-runtime",
        status="exited",
        labels={"nukelab.job.fence": str(uuid.uuid4())},
    )

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert result.retained is True
    assert driver.deleted == []
    assert "foreign-runtime" in driver.containers


@pytest.mark.asyncio
@pytest.mark.parametrize("helper_status", ["exited", "running"])
async def test_cleanup_removes_an_exact_orphaned_preparation_helper(
    committed_admitted_job, helper_status
):
    fixture = committed_admitted_job
    driver = fixture.driver
    job = await terminal_job(
        fixture, container_id=None, container_name=None, prepare_requested_at=utc_now()
    )
    await register_worker(job.executor_id, state="stopped", heartbeat_at=utc_now())
    helper_id = driver.add_prep_helper(
        fixture.job_id,
        status=helper_status,
        fence=job.fencing_token,
        volume_name=fixture.volume_name,
    )

    result = await cleanup(fixture, driver)

    assert result.state == "complete"
    assert driver.deleted == [(helper_id, False)]
    assert helper_id not in driver.containers
    assert bool(driver.stopped) == (helper_status == "running")


@pytest.mark.asyncio
async def test_cleanup_leaves_a_foreign_helper_alone(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, container_id=None, container_name=None)
    foreign = driver.add_prep_helper(fixture.job_id)
    driver.containers[foreign]["Config"]["Labels"]["nukelab.batch.prep"] = str(uuid.uuid4())

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert driver.deleted == []
    assert foreign in driver.containers


@pytest.mark.asyncio
async def test_cleanup_leaves_an_uninspectable_helper_alone(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, container_id=None, container_name=None)
    foreign = driver.add_prep_helper(fixture.job_id)
    inspect = driver.get_container_info

    async def unavailable(identifier):
        if identifier == foreign:
            raise RuntimeError("helper unavailable")
        return await inspect(identifier)

    driver.get_container_info = unavailable

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert driver.deleted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delete_error",
    [ContainerDriverError("helper busy", status=409), RuntimeError("helper unavailable")],
)
async def test_cleanup_keeps_a_helper_without_delete_proof(committed_admitted_job, delete_error):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, container_id=None, container_name=None)
    helper_id = driver.add_prep_helper(fixture.job_id, status="exited")
    driver.delete_side_effect = delete_error

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert helper_id in driver.containers


@pytest.mark.asyncio
async def test_cleanup_reports_missing_and_non_terminal_rows_without_mutation(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        missing = await BatchJobFinalizer(db, driver).cleanup(uuid.uuid4())
    assert missing.state == "missing"
    assert missing.attempts == 0

    pending = await cleanup(fixture, driver)
    assert pending.state == "pending"
    assert pending.attempts == 0
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_cleanup_completion_is_idempotent(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, cleanup_state="complete", cleanup_attempts=3)

    result = await cleanup(fixture, driver)

    assert result.state == "complete"
    assert result.attempts == 3
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_cleanup_rechecks_the_terminal_state_after_removal(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await terminal_job(fixture, container_id="job-container")
    driver.add_job_container(editor, container_id="job-container", status="exited", exit_code=1)

    async def reactivate():
        await set_job(fixture.job_id, state="running", reservation_active=True)

    driver.delete_side_effect = reactivate

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    # Attribute the pending result to the outcome rather than a failed removal.
    assert result.retained is False
    job = await load_job(fixture.job_id)
    assert job.cleanup_state == "pending"
    # A row that is no longer terminal is reported before an attempt is counted.
    assert job.cleanup_attempts == 0


@pytest.mark.asyncio
async def test_cleanup_rejects_a_container_identity_changed_after_removal(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await terminal_job(fixture, container_id="job-container")
    driver.add_job_container(editor, container_id="job-container", status="exited", exit_code=1)

    async def replace_identity():
        await set_job(fixture.job_id, container_id="replacement-runtime")

    driver.delete_side_effect = replace_identity

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert result.retained is True
    job = await load_job(fixture.job_id)
    assert job.container_id == "replacement-runtime"
    # A later identity is reported before an attempt is counted.
    assert job.cleanup_attempts == 0


@pytest.mark.asyncio
async def test_finalize_keeps_the_terminal_result_when_cleanup_raises(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, driver)

        async def broken_cleanup(_job_id):
            raise RuntimeError("cleanup unavailable")

        finalizer.cleanup = broken_cleanup
        result = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            executor_terminated=True,
        )

    assert result.applied is True
    assert result.cleanup is None
    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.reservation_active is False


@pytest.mark.asyncio
async def test_verified_release_rejects_a_missing_job(committed_admitted_job):
    fixture = committed_admitted_job
    proof = JobReleaseProof(
        kind="no_runtime",
        observed_at=utc_now(),
        container_id=None,
        create_requested_at=None,
        start_requested_at=None,
        executor_id=None,
        heartbeat_at=None,
        stop_requested_at=None,
        helper_absent=True,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, fixture.driver).finalize(
            uuid.uuid4(),
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            proof=proof,
        )
    assert result.applied is False
    assert result.error == "job_not_found"


@pytest.mark.asyncio
async def test_verified_release_rejects_a_stale_fence_before_releasing(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    proof = JobReleaseProof(
        kind="no_runtime",
        observed_at=utc_now(),
        container_id=None,
        create_requested_at=None,
        start_requested_at=None,
        executor_id=None,
        heartbeat_at=None,
        stop_requested_at=None,
        helper_absent=True,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, fixture.driver).finalize(
            fixture.job_id,
            fencing_token=uuid.uuid4(),
            state="failed",
            outcome_code="failed",
            proof=proof,
        )
    assert result.error == "operation_conflict"
    job = await load_job(fixture.job_id)
    assert job.state == "starting"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_verified_release_rejects_an_invalid_terminal_operation(committed_admitted_job):
    fixture = committed_admitted_job
    proof = JobReleaseProof(
        kind="no_runtime",
        observed_at=utc_now(),
        container_id=None,
        create_requested_at=None,
        start_requested_at=None,
        executor_id=None,
        heartbeat_at=None,
        stop_requested_at=None,
        helper_absent=True,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        with pytest.raises(JobAdmissionError, match="invalid_operation"):
            await BatchJobFinalizer(db, fixture.driver).finalize(
                fixture.job_id,
                fencing_token=fixture.admission.fencing_token,
                state="starting",
                outcome_code="succeeded",
                proof=proof,
            )


@pytest.mark.asyncio
async def test_legacy_release_maps_conflict_and_missing_rows(committed_admitted_job):
    fixture = committed_admitted_job
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, fixture.driver)
        conflict = await finalizer.finalize(
            fixture.job_id,
            fencing_token=uuid.uuid4(),
            state="failed",
            outcome_code="failed",
        )
        assert conflict.error == "operation_conflict"
        missing = await finalizer.finalize(
            uuid.uuid4(),
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
        )
        assert missing.error == "job_not_found"
    job = await load_job(fixture.job_id)
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_cleanup_retains_when_strict_name_inspection_is_a_driver_error(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    await terminal_job(fixture, container_id=None)

    async def unavailable(_identifier):
        raise ContainerDriverError("engine unavailable", status=503)

    driver.get_container_info = unavailable

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert result.retained is True
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_cleanup_retains_an_unresolved_name_identifier(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await terminal_job(fixture, container_id=None)

    async def unresolved(_identifier):
        return {"Name": f"/{editor.container_name}"}

    driver.get_container_info = unresolved

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert result.retained is True
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_cleanup_retains_when_resolved_container_inspection_fails(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await terminal_job(fixture, container_id=None)
    driver.names[editor.container_name] = "ghost-runtime"

    async def unavailable(_identifier):
        raise RuntimeError("daemon unavailable")

    driver.get_container_info = unavailable

    result = await cleanup(fixture, driver)

    assert result.state == "pending"
    assert result.retained is True
    assert driver.deleted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "delete_error,expected_state,expected_retained",
    [
        (ContainerDriverError("not found", status=404), "complete", False),
        (ContainerDriverError("runtime busy", status=409), "pending", True),
        (RuntimeError("daemon unavailable"), "pending", True),
    ],
)
async def test_cleanup_records_runtime_delete_errors_as_retries(
    committed_admitted_job, delete_error, expected_state, expected_retained
):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await terminal_job(fixture, container_id="job-container")
    driver.add_job_container(editor, container_id="job-container", status="exited", exit_code=1)
    driver.delete_side_effect = delete_error

    result = await cleanup(fixture, driver)

    assert result.state == expected_state
    assert result.retained is expected_retained
    assert result.attempts == 1
    job = await load_job(fixture.job_id)
    assert job.cleanup_state == expected_state
    assert job.cleanup_attempts == 1


def no_runtime_proof(job, **changes):
    values = {
        "kind": "no_runtime",
        "observed_at": utc_now(),
        "container_id": None,
        "create_requested_at": None,
        "start_requested_at": None,
        "executor_id": job.executor_id,
        "heartbeat_at": job.heartbeat_at,
        "stop_requested_at": None,
        "helper_absent": True,
        "state": job.state,
        "fencing_token": job.fencing_token,
        "prepare_requested_at": job.prepare_requested_at,
        "prepared_at": job.prepared_at,
        "started_at": job.started_at,
        "start_observed_at": job.start_observed_at,
        "state_changed_at": job.state_changed_at,
        "container_name": job.container_name,
        "volume_id": job.volume_id,
        "volume_fencing_token": job.volume_fencing_token,
        "volume_operation_id": job.volume_operation_id,
        "deadline_at": job.deadline_at,
    }
    values.update(changes)
    return JobReleaseProof(**values)


def absent_proof(job, **changes):
    values = {
        "kind": "absent",
        "observed_at": utc_now(),
        "container_id": job.container_id,
        "create_requested_at": job.create_requested_at,
        "start_requested_at": job.start_requested_at,
        "executor_id": job.executor_id,
        "heartbeat_at": job.heartbeat_at,
        "stop_requested_at": job.stop_requested_at,
        "helper_absent": True,
        "state": job.state,
        "fencing_token": job.fencing_token,
        "prepare_requested_at": job.prepare_requested_at,
        "prepared_at": job.prepared_at,
        "started_at": job.started_at,
        "start_observed_at": job.start_observed_at,
        "state_changed_at": job.state_changed_at,
        "container_name": job.container_name,
        "volume_id": job.volume_id,
        "volume_fencing_token": job.volume_fencing_token,
        "volume_operation_id": job.volume_operation_id,
        "deadline_at": job.deadline_at,
        "liveness": "stopped",
    }
    values.update(changes)
    return JobReleaseProof(**values)


@pytest.mark.asyncio
async def test_verified_release_applies_the_result_log_and_guard_once(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    job = await load_job(fixture.job_id)
    observed = {**job.runtime_identity, "container_id": "observed-runtime"}
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            started_at=utc_now(),
            log_text="bounded output",
            observed_runtime_identity=observed,
            proof=no_runtime_proof(job),
        )

    assert result.applied is True
    assert result.already_terminal is False
    released = await load_job(fixture.job_id)
    assert released.state == "succeeded"
    assert released.outcome_code == "succeeded"
    assert released.reason_code is None
    assert released.exit_code == 0
    assert released.finished_at is not None
    assert released.runtime_identity == observed
    assert released.result_recorded_at is not None
    assert released.reservation_active is False
    assert released.log_state == "available"
    assert released.log_size_bytes == len("bounded output")
    assert (await volume_operation(fixture.job_id)).state == "succeeded"


@pytest.mark.asyncio
async def test_verified_release_requires_an_active_reservation(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(fixture.job_id, reservation_active=False)
    job = await load_job(fixture.job_id)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            proof=no_runtime_proof(job),
        )

    assert result.error == "proof_rejected"
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_verified_release_rejects_a_queued_row_even_with_matching_evidence(
    committed_queued_job,
):
    fixture = committed_queued_job
    driver = make_driver()
    await set_job(fixture.job_id, state="queued", reservation_active=True)
    job = await load_job(fixture.job_id)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, driver).finalize(
            fixture.job_id,
            fencing_token=job.fencing_token,
            state="failed",
            outcome_code="failed",
            proof=no_runtime_proof(job),
        )

    assert result.error == "proof_rejected"
    assert (await load_job(fixture.job_id)).state == "queued"


@pytest.mark.asyncio
async def test_verified_release_rejects_checkpoint_and_executor_drift(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        create_requested_at=utc_now() - timedelta(minutes=5),
        heartbeat_at=utc_now() - timedelta(minutes=5),
    )
    job = await load_job(fixture.job_id)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, driver)
        for proof in (
            absent_proof(job, create_requested_at=utc_now()),
            absent_proof(job, start_requested_at=utc_now()),
            absent_proof(job, executor_id=uuid.uuid4()),
        ):
            result = await finalizer.finalize(
                fixture.job_id,
                fencing_token=fixture.admission.fencing_token,
                state="failed",
                outcome_code="failed",
                proof=proof,
            )
            assert result.error == "proof_rejected"
    unchanged = await load_job(fixture.job_id)
    assert unchanged.state == "starting"
    assert unchanged.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_absent_release_rejects_unresolved_create_without_an_executor(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="recovery_required",
        create_requested_at=utc_now() - timedelta(minutes=5),
        executor_id=None,
        heartbeat_at=utc_now() - timedelta(minutes=5),
    )
    job = await load_job(fixture.job_id)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            reason_code="runtime_unverifiable",
            proof=absent_proof(job),
        )

    assert result.error == "proof_rejected"
    released = await load_job(fixture.job_id)
    assert released.state == "recovery_required"
    assert released.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_absent_release_rejects_another_processes_owned_claim(
    committed_admitted_job, monkeypatch
):
    fixture = committed_admitted_job
    driver = fixture.driver
    executor_id = uuid.uuid4()
    await set_job(
        fixture.job_id,
        state="recovery_required",
        create_requested_at=utc_now() - timedelta(minutes=5),
        executor_id=executor_id,
        heartbeat_at=utc_now() - timedelta(minutes=5),
    )
    job = await load_job(fixture.job_id)
    monkeypatch.setattr("app.services.batch_job_finalizer.current_executor_id", lambda: None)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            proof=absent_proof(job, claim_owned=True),
        )

    assert result.error == "proof_rejected"
    assert (await load_job(fixture.job_id)).reservation_active is True


@pytest.mark.asyncio
async def test_executor_unconfirmed_handoff_failure_still_returns_retained(
    committed_admitted_job, monkeypatch
):
    fixture = committed_admitted_job
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, fixture.driver)

        async def unavailable(*args, **kwargs):
            raise RuntimeError("admission unavailable")

        monkeypatch.setattr(finalizer.admission, "mark_recovery_required", unavailable)
        result = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            executor_terminated=False,
        )
    assert result.executor_unconfirmed is True
    job = await load_job(fixture.job_id)
    assert job.reservation_active is True


@pytest.mark.asyncio
async def test_proof_rejection_handoff_failure_still_retains_the_row(
    committed_admitted_job, monkeypatch
):
    fixture = committed_admitted_job
    driver = fixture.driver
    job = await load_job(fixture.job_id)
    stale = replace(no_runtime_proof(job), observed_at=utc_now() - timedelta(hours=1))
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, driver)

        async def unavailable(*args, **kwargs):
            raise RuntimeError("admission unavailable")

        monkeypatch.setattr(finalizer.admission, "mark_recovery_required", unavailable)
        result = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            proof=stale,
        )
    assert result.error == "proof_rejected"
    retained = await load_job(fixture.job_id)
    assert retained.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_verified_release_rejects_a_dirty_session(committed_admitted_job):
    fixture = committed_admitted_job
    job = await load_job(fixture.job_id)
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
            await BatchJobFinalizer(db, fixture.driver).finalize(
                fixture.job_id,
                fencing_token=fixture.admission.fencing_token,
                state="failed",
                outcome_code="failed",
                proof=no_runtime_proof(job),
            )


async def register_worker(executor_id, *, state, heartbeat_at):
    from app.models.worker_heartbeat import WorkerHeartbeat

    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            WorkerHeartbeat(
                executor_id=executor_id,
                hostname="finalizer-test",
                pid=1,
                schema_version="test",
                state=state,
                heartbeat_at=heartbeat_at,
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "worker_state,worker_heartbeat,accepted",
    [
        (None, None, False),
        ("stopped", "fresh", True),
        ("running", "stale", True),
        ("running", "fresh", False),
    ],
)
async def test_absent_release_rechecks_the_process_registry(
    committed_admitted_job, worker_state, worker_heartbeat, accepted
):
    fixture = committed_admitted_job
    driver = fixture.driver
    executor_id = uuid.uuid4()
    await set_job(
        fixture.job_id,
        state="recovery_required",
        prepare_requested_at=utc_now() - timedelta(minutes=6),
        prepared_at=utc_now() - timedelta(minutes=5),
        executor_id=executor_id,
        heartbeat_at=utc_now() - timedelta(minutes=5),
    )
    if worker_state is not None:
        heartbeat = (
            utc_now()
            if worker_heartbeat == "fresh"
            else utc_now() - timedelta(seconds=settings.worker_heartbeat_stale_seconds + 60)
        )
        await register_worker(executor_id, state=worker_state, heartbeat_at=heartbeat)
    job = await load_job(fixture.job_id)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            proof=absent_proof(job),
        )

    row = await load_job(fixture.job_id)
    if accepted:
        assert result.applied is True
        assert row.state == "failed"
        assert row.reservation_active is False
    else:
        assert result.error == "proof_rejected"
        assert row.reservation_active is True
        assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_terminal_row_with_a_live_reservation_is_released_once(
    committed_admitted_job,
):
    from app.services.batch_job_runtime import BatchJobRuntimeService

    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        create_requested_at=now - timedelta(minutes=10),
        container_id="job-container",
        executor_id=uuid.uuid4(),
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
    )
    driver.add_job_container(
        editor,
        container_id="job-container",
        status="exited",
        exit_code=0,
        started_at=now - timedelta(minutes=2),
        finished_at=now - timedelta(minutes=1),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        runtime = BatchJobRuntimeService(db, driver)
        snapshot = await runtime.load(fixture.job_id)
        proof = await runtime.build_release_proof(
            snapshot,
            kind="exited",
            exit_code=0,
            finished_at=now - timedelta(minutes=1),
        )
        assert proof is not None
        await db.rollback()

    await set_job(fixture.job_id, state="failed", outcome_code="failed", reason_code="nonzero_exit")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, driver)
        rejected = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            proof=proof,
        )
        assert rejected.error == "proof_rejected"
        assert (await load_job(fixture.job_id)).reservation_active is True

        runtime = BatchJobRuntimeService(db, driver)
        snapshot = await runtime.load(fixture.job_id)
        proof = await runtime.build_release_proof(snapshot, kind="exited")
        assert proof is not None
        result = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            proof=proof,
        )

    assert result.applied is False
    assert result.already_terminal is True
    released = await load_job(fixture.job_id)
    assert released.state == "failed"
    assert released.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"
    assert driver.deleted == [("job-container", False)]


@pytest.mark.asyncio
async def test_legacy_release_surfaces_an_invalid_terminal_operation(committed_admitted_job):
    fixture = committed_admitted_job
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        with pytest.raises(JobAdmissionError, match="invalid_operation"):
            await BatchJobFinalizer(db, fixture.driver).finalize(
                fixture.job_id,
                fencing_token=fixture.admission.fencing_token,
                state="starting",
                outcome_code="succeeded",
            )
    job = await load_job(fixture.job_id)
    assert job.state == "starting"
    assert job.reservation_active is True
