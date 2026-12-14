# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Secret delivery ordering, adopt guard, and pre-start pin failures."""

import base64
import io
import tarfile
import uuid
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.models.user import User
from app.models.worker_heartbeat import WorkerHeartbeat
from app.models.workload_secret import (
    USE_DELIVERED,
    USE_FAILED,
    USE_STAGED,
    BatchJobSecretUse,
    WorkloadSecret,
)
from app.schemas.batch_job import BatchJobSubmitRequest
from app.services.batch_job_admission_service import BatchJobAdmissionService, JobAdmission
from app.services.batch_job_runtime import BatchJobRuntimeService
from app.services.batch_job_service import BatchJobService
from app.services.workload_secret_service import WorkloadSecretService
from tests.conftest import test_engine
from tests.services.test_batch_job_admission import _make_resources
from tests.services.test_batch_job_runtime import BatchJobDriver, cleanup_owner, load_job

SENTINEL = "runtime-delivery-sentinel-7f3a"
KEY = base64.b64encode(b"R" * 32).decode()


@pytest.fixture(autouse=True)
def runtime_secret_settings(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", False)
    monkeypatch.setattr(settings, "batch_jobs_max_active_fleet", 5)
    monkeypatch.setattr(settings, "batch_jobs_max_active_per_owner", 10)
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", True)
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", f"rt1:{KEY}")
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)


@pytest.fixture
def runtime_worker(monkeypatch):
    executor_id = uuid.uuid4()
    monkeypatch.setattr("app.services.batch_job_runtime.current_executor_id", lambda: executor_id)
    monkeypatch.setattr("app.services.batch_job_finalizer.current_executor_id", lambda: executor_id)
    return executor_id


def recording_driver():
    driver = BatchJobDriver()
    events: list[tuple] = []

    async def put_batch_secret(container_id, data):
        events.append(("put", container_id, bytes(data)))

    original_start = driver.start_container

    async def start_container(container_id):
        events.append(("start", container_id))
        await original_start(container_id)

    driver.put_batch_secret = put_batch_secret
    driver.start_container = start_container
    return driver, events


async def create_secret_job(*, admit=True):
    marker = uuid.uuid4().hex
    owner_id = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
        owner = User(
            id=owner_id,
            username=f"secret-runtime-{marker}",
            email=f"secret-runtime-{marker}@example.test",
            role="user",
            is_active=True,
            is_verified=True,
            nuke_balance=100,
        )
        db.add(owner)
        await db.flush()
        resources = await _make_resources(db, owner)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, owner_id)
        secret = await WorkloadSecretService(db).create_secret(
            owner, name="runtime-secret", value=SENTINEL, environment_template_id=None
        )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, owner_id)
        detail = await BatchJobService(db).submit(
            owner,
            uuid.uuid4().hex,
            BatchJobSubmitRequest(
                name=f"secret-runtime-{marker}",
                revision_id=resources.revision.id,
                plan_id=resources.plan.id,
                volume_id=resources.volume.id,
                argv=["python", "-c", "print('ok')"],
                max_runtime_seconds=600,
                secret_id=secret.id,
            ),
        )
    fixture = SimpleNamespace(
        job_id=detail.id,
        owner_id=owner_id,
        secret_id=secret.id,
        resources=resources,
    )
    if admit:
        driver, events = recording_driver()
        fixture.events = events
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            admission = await BatchJobAdmissionService(db, driver).admit(
                fixture.job_id, executor_id=uuid.uuid4()
            )
        assert isinstance(admission, JobAdmission), "fixture job must admit"
        fixture.driver = driver
        fixture.admission = admission
    return fixture


@pytest_asyncio.fixture
async def admitted_secret_job(runtime_worker):
    fixture = await create_secret_job()
    try:
        yield fixture
    finally:
        await cleanup_owner(fixture.owner_id)


async def set_secret_status(secret_id, action):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        secret = await db.get(WorkloadSecret, secret_id)
        owner = await db.get(User, secret.owner_id)
        service = WorkloadSecretService(db)
        if action == "revoke":
            await service.revoke_secret(owner, secret.id)
        else:
            await service.rotate_secret(owner, secret.id, value="rotated-runtime-value")


async def load_use(job_id):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        return await db.scalar(select(BatchJobSecretUse).where(BatchJobSecretUse.job_id == job_id))


@pytest.mark.asyncio
async def test_delivery_put_archive_once_before_start(admitted_secret_job):
    fixture = admitted_secret_job
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, fixture.driver).start(fixture.job_id)

    assert result.action == "running"
    kinds = [kind for kind, *_ in fixture.events]
    assert kinds == ["put", "start"]
    put_container, tar_bytes = fixture.events[0][1], fixture.events[0][2]
    assert put_container
    with tarfile.open(fileobj=io.BytesIO(tar_bytes), mode="r:") as archive:
        assert archive.getnames() == ["secret"]
        assert archive.extractfile("secret").read() == SENTINEL.encode()

    # Plaintext never enters argv, env, or labels of the created container.
    created = fixture.driver.created[0]
    assert SENTINEL not in " ".join(created["argv"])
    assert SENTINEL not in " ".join(f"{k}={v}" for k, v in created["env"].items())
    assert SENTINEL not in " ".join(created["labels"].values())

    use = await load_use(fixture.job_id)
    assert use.state == USE_DELIVERED
    assert use.staged_at is not None


@pytest.mark.asyncio
async def test_revoked_after_admission_blocks_start_without_container(admitted_secret_job):
    fixture = admitted_secret_job
    await set_secret_status(fixture.secret_id, "revoke")
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, fixture.driver).start(fixture.job_id)

    job = await load_job(fixture.job_id)
    assert result.action == "failed"
    assert job.state == "failed"
    assert job.reason_code == "secret_unavailable"
    assert fixture.driver.created == []
    assert fixture.events == []
    use = await load_use(fixture.job_id)
    assert use.state == USE_FAILED
    assert use.cleaned_at is not None


@pytest.mark.asyncio
async def test_revocation_during_create_blocks_delivery_before_start(admitted_secret_job):
    fixture = admitted_secret_job

    async def revoke_on_create():
        await set_secret_status(fixture.secret_id, "revoke")

    fixture.driver.on_create = revoke_on_create
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, fixture.driver).start(fixture.job_id)

    job = await load_job(fixture.job_id)
    assert result.action in ("failed", "recovery_required")
    assert fixture.events == [], "no put_archive and no start may happen after revocation"
    assert fixture.driver.started == []
    assert fixture.driver.deleted, "the created unstarted container must be removed"
    use = await load_use(fixture.job_id)
    assert use.state == USE_FAILED
    if result.action == "failed":
        assert job.reason_code == "secret_unavailable"


@pytest.mark.asyncio
async def test_rotated_queued_job_fails_at_admission(runtime_worker):
    fixture = await create_secret_job(admit=False)
    try:
        await set_secret_status(fixture.secret_id, "rotate")
        driver, events = recording_driver()
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            admission = await BatchJobAdmissionService(db, driver).admit(
                fixture.job_id, executor_id=uuid.uuid4()
            )
        assert admission is None
        job = await load_job(fixture.job_id)
        assert job.state == "failed"
        assert job.reason_code == "secret_unavailable"
        assert driver.created == [] and events == []
        use = await load_use(fixture.job_id)
        assert use.state == USE_FAILED
    finally:
        await cleanup_owner(fixture.owner_id)


async def stage_crashed_created_container(fixture, *, staged: bool):
    """Simulate a worker that died around delivery of a created container."""
    dead_executor = uuid.uuid4()
    container_name = f"nukelab-job-{fixture.job_id}"
    async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
        db.add(
            WorkerHeartbeat(
                executor_id=dead_executor,
                hostname="dead-worker",
                pid=4242,
                schema_version="test",
                state="stopped",
                heartbeat_at=utc_now(),
            )
        )
        job = await db.get(BatchJob, fixture.job_id)
        job.container_id = "created-1"
        job.container_name = container_name
        job.create_requested_at = utc_now()
        job.executor_id = dead_executor
        if staged:
            use = await db.scalar(
                select(BatchJobSecretUse).where(BatchJobSecretUse.job_id == fixture.job_id)
            )
            use.state = USE_STAGED
            use.staged_at = utc_now()
    fixture.driver.add_job_container(
        SimpleNamespace(
            id=fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            container_name=container_name,
        ),
        container_id="created-1",
        status="created",
    )
    return dead_executor


@pytest.mark.asyncio
async def test_adopt_never_restages_staged_secret(admitted_secret_job):
    fixture = admitted_secret_job
    await stage_crashed_created_container(fixture, staged=True)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, fixture.driver).start_created(
            fixture.job_id, "created-1"
        )

    assert result.action == "running"
    kinds = [kind for kind, *_ in fixture.events]
    assert kinds == ["start"], "adopted container must not be re-staged"
    assert fixture.driver.started == ["created-1"]


@pytest.mark.asyncio
async def test_adopt_delivers_never_staged_secret_once(admitted_secret_job):
    fixture = admitted_secret_job
    await stage_crashed_created_container(fixture, staged=False)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, fixture.driver).start_created(
            fixture.job_id, "created-1"
        )

    assert result.action == "running"
    kinds = [kind for kind, *_ in fixture.events]
    assert kinds == ["put", "start"]
    use = await load_use(fixture.job_id)
    assert use.state == USE_DELIVERED
