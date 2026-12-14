# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Declared job outputs: submission freeze, fingerprinting and terminal evidence."""

import uuid
from dataclasses import replace
from datetime import timedelta

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.schemas.batch_job import BatchJobSubmitRequest
from app.services.batch_job_finalizer import BatchJobFinalizer, JobReleaseProof
from app.services.batch_job_service import BatchJobService, JobError
from app.services.credit_hold_service import CreditHoldError
from app.services.job_output_evidence import (
    collect_output_evidence,
    validate_declared_outputs,
)
from tests.conftest import test_engine
from tests.services.test_batch_job_runtime import (
    committed_admitted_job as committed_admitted_job,
)
from tests.services.test_batch_job_runtime import load_job, set_job
from tests.services.test_batch_job_service import make_resources, submit_request


@pytest.fixture
def enabled_jobs(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    return settings


@pytest.mark.parametrize(
    "outputs",
    [
        ["/work/out.json"],
        ["../out.json"],
        ["results/../out.json"],
        ["./out.json"],
        ["results/"],
        ["results//out.json"],
        ["a\\b.json"],
        ["C:/out.json"],
        [""],
        [" out.json"],
        ["bad\x01name.json"],
        ["x" * 1025],
        [f"f{index}.txt" for index in range(51)],
        [123],
        "results/out.json",
    ],
)
def test_declared_output_validation_rejects_unsafe_paths(outputs):
    with pytest.raises(ValueError):
        validate_declared_outputs(outputs)


def test_declared_output_validation_normalizes_and_dedupes():
    assert validate_declared_outputs(None) == []
    assert validate_declared_outputs([]) == []
    assert validate_declared_outputs(["a/out.json", "b.csv", "a/out.json"]) == [
        "a/out.json",
        "b.csv",
    ]


def test_submit_schema_rejects_traversal_outputs():
    with pytest.raises(ValidationError):
        BatchJobSubmitRequest(
            name="x",
            revision_id=uuid.uuid4(),
            plan_id=uuid.uuid4(),
            volume_id=uuid.uuid4(),
            argv=["true"],
            outputs=["../escape.json"],
        )


@pytest.mark.asyncio
async def test_submit_freezes_outputs_and_fingerprints_them(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    service = BatchJobService(db_session)
    request = submit_request(
        revision, plan, volume, outputs=["results/out.json", "summary.csv", "results/out.json"]
    )

    detail = await service.submit(test_user, "outputs-key", request)

    assert detail.declared_outputs == ["results/out.json", "summary.csv"]
    assert detail.output_evidence == []
    stored = await db_session.get(BatchJob, detail.id, populate_existing=True)
    assert stored.declared_outputs == ["results/out.json", "summary.csv"]
    assert stored.output_evidence is None

    replay = await service.submit(test_user, "outputs-key", request)
    assert replay.replayed is True
    assert replay.id == detail.id

    with pytest.raises(JobError) as conflict:
        await service.submit(
            test_user,
            "outputs-key",
            submit_request(revision, plan, volume, outputs=["other.json"]),
        )
    assert conflict.value.code == "idempotency_conflict"


@pytest.mark.asyncio
async def test_submit_without_outputs_defaults_to_empty_declaration(
    db_session, test_user, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    detail = await BatchJobService(db_session).submit(
        test_user, "no-outputs-key", submit_request(revision, plan, volume)
    )
    assert detail.declared_outputs == []
    assert detail.output_evidence == []


@pytest.mark.asyncio
async def test_clone_preserves_declared_outputs(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    service = BatchJobService(db_session)
    source = await service.submit(
        test_user,
        "clone-source-key",
        submit_request(revision, plan, volume, outputs=["results/out.json"]),
    )

    cloned = await service.clone(test_user, source.id)

    assert cloned.id != source.id
    assert cloned.declared_outputs == ["results/out.json"]


def test_collect_output_evidence_reports_missing_and_directories(tmp_path):
    base = tmp_path / "vol" / "_data"
    (base / "results").mkdir(parents=True)
    (base / "results" / "out.json").write_bytes(b"12345")
    (base / "adir").mkdir()

    evidence = collect_output_evidence(
        "vol",
        ["results/out.json", "missing.json", "adir"],
        storage_root=tmp_path,
    )

    assert evidence == [
        {"path": "results/out.json", "exists": True, "size_bytes": 5},
        {"path": "missing.json", "exists": False, "size_bytes": None},
        {"path": "adir", "exists": False, "size_bytes": None},
    ]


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


@pytest.mark.asyncio
async def test_verified_finalize_records_declared_output_evidence(
    committed_admitted_job, tmp_path, monkeypatch
):
    fixture = committed_admitted_job
    declared = ["results/out.json", "missing.json"]
    await set_job(fixture.job_id, declared_outputs=declared)
    base = tmp_path / fixture.volume_name / "_data" / "results"
    base.mkdir(parents=True)
    (base / "out.json").write_bytes(b"evidence-bytes")
    monkeypatch.setenv("VOLUME_STORAGE_PATH", str(tmp_path))

    job = await load_job(fixture.job_id)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, fixture.driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            proof=no_runtime_proof(job),
        )

    assert result.applied is True
    released = await load_job(fixture.job_id)
    assert released.output_evidence == [
        {"path": "results/out.json", "exists": True, "size_bytes": len(b"evidence-bytes")},
        {"path": "missing.json", "exists": False, "size_bytes": None},
    ]

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        detail = await BatchJobService(db).detail(released, replayed=False)
    assert detail.declared_outputs == declared
    assert detail.output_evidence[0].exists is True
    assert detail.output_evidence[0].size_bytes == len(b"evidence-bytes")
    assert detail.output_evidence[1].exists is False
    assert detail.output_evidence[1].size_bytes is None


@pytest.mark.asyncio
async def test_legacy_finalize_records_declared_output_evidence(
    committed_admitted_job, tmp_path, monkeypatch
):
    fixture = committed_admitted_job
    await set_job(fixture.job_id, declared_outputs=["out.txt"])
    base = tmp_path / fixture.volume_name / "_data"
    base.mkdir(parents=True)
    (base / "out.txt").write_bytes(b"legacy")
    monkeypatch.setenv("VOLUME_STORAGE_PATH", str(tmp_path))

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, fixture.driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            executor_terminated=True,
        )

    assert result.applied is True
    released = await load_job(fixture.job_id)
    assert released.output_evidence == [
        {"path": "out.txt", "exists": True, "size_bytes": len(b"legacy")}
    ]


@pytest.mark.asyncio
async def test_rejected_proof_does_not_record_output_evidence(
    committed_admitted_job, tmp_path, monkeypatch
):
    fixture = committed_admitted_job
    await set_job(fixture.job_id, declared_outputs=["out.txt"])
    base = tmp_path / fixture.volume_name / "_data"
    base.mkdir(parents=True)
    (base / "out.txt").write_bytes(b"stale proof output")
    monkeypatch.setenv("VOLUME_STORAGE_PATH", str(tmp_path))
    job = await load_job(fixture.job_id)
    stale = replace(no_runtime_proof(job), observed_at=utc_now() - timedelta(hours=1))

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, fixture.driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof=stale,
        )

    assert result.error == "proof_rejected"
    retained = await load_job(fixture.job_id)
    assert retained.state == "starting"
    assert retained.output_evidence is None


@pytest.mark.asyncio
async def test_untrusted_settlement_recovery_does_not_record_outputs(
    committed_admitted_job, tmp_path, monkeypatch
):
    fixture = committed_admitted_job
    await set_job(fixture.job_id, declared_outputs=["out.txt"])
    base = tmp_path / fixture.volume_name / "_data"
    base.mkdir(parents=True)
    (base / "out.txt").write_bytes(b"unproven")
    monkeypatch.setenv("VOLUME_STORAGE_PATH", str(tmp_path))
    job = await load_job(fixture.job_id)

    async def untrusted(*args, **kwargs):
        raise CreditHoldError("settlement_evidence_untrusted")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, fixture.driver)
        monkeypatch.setattr(finalizer.admission, "_settle_billing", untrusted)
        result = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof=no_runtime_proof(job),
        )

    assert result.error == "settlement_evidence_untrusted"
    retained = await load_job(fixture.job_id)
    assert retained.state == "recovery_required"
    assert retained.reservation_active is True
    assert retained.output_evidence is None
