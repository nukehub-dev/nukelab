# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Batch job runtime checkpoints: create, start, adoption and cancellation."""

import asyncio
import copy
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.container.driver import ContainerDriver, ContainerDriverError, ImmutableToolchainCacheError
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob, BatchJobGroup
from app.models.environment_revision import EnvironmentRevision
from app.models.environment_template import EnvironmentTemplate
from app.models.resource_quota import ResourceQuota
from app.models.server_plan import ServerPlan
from app.models.user import User
from app.models.volume import Volume
from app.models.volume_operation import VolumeOperation
from app.models.worker_heartbeat import WorkerHeartbeat
from app.schemas.batch_job import BatchJobSubmitRequest
from app.services.batch_job_admission_service import BatchJobAdmissionService, JobAdmission
from app.services.batch_job_finalizer import BatchJobFinalizer, JobReleaseProof
from app.services.batch_job_monitor import BatchJobMonitorService
from app.services.batch_job_reconciliation import BatchJobReconciliationService
from app.services.batch_job_runtime import (
    BatchJobRuntimeService,
    RuntimeEvidence,
    capture_tail,
    classify_exit,
    container_status,
    executor_liveness,
    sanitize_environment,
    validate_job_container,
)
from app.services.batch_job_service import BatchJobService
from tests.conftest import test_engine
from tests.services.test_batch_job_admission import (
    IMAGE_ID,
    TOOLCHAIN_ID,
    _make_resources,
)

JOB_IMAGE_ID = IMAGE_ID
TOOLCHAIN_IMAGE_ID = TOOLCHAIN_ID


def make_driver(*, toolchain=False, runtime_identity=None, toolchain_identity=None):
    return BatchJobDriver(
        toolchain=toolchain,
        runtime_identity=runtime_identity,
        toolchain_identity=toolchain_identity,
    )


def runtime_identity():
    return {
        "requested_reference": "approved:latest",
        "local_id": JOB_IMAGE_ID,
        "repository_digests": [],
        "os": "linux",
        "architecture": "amd64",
        "registry_verified": False,
    }


def toolchain_identity():
    return {
        "requested_reference": "toolchain:latest",
        "local_id": TOOLCHAIN_IMAGE_ID,
        "repository_digests": [],
        "os": "linux",
        "architecture": "amd64",
        "registry_verified": False,
    }


def iso(value):
    return None if value is None else value.replace(tzinfo=None).isoformat() + "Z"


def container_info(
    *,
    job_id,
    fencing_token,
    container_name=None,
    container_id="job-container",
    status="running",
    exit_code=None,
    oom_killed=False,
    started_at=None,
    finished_at=None,
    image=JOB_IMAGE_ID,
    labels=None,
):
    label_set = {
        "nukelab.managed": "true",
        "nukelab.workload": "job",
        "nukelab.job.id": str(job_id),
        "nukelab.job.fence": str(fencing_token),
    }
    if labels:
        label_set.update(labels)
    state = {
        "Status": status,
        "Running": status == "running",
        "StartedAt": iso(started_at) if started_at else "0001-01-01T00:00:00Z",
        "FinishedAt": iso(finished_at) if finished_at else "0001-01-01T00:00:00Z",
        "ExitCode": exit_code,
        "OOMKilled": oom_killed,
    }
    return {
        "Id": container_id,
        "Name": f"/{container_name or f'nukelab-job-{job_id}'}",
        "Image": image,
        "Config": {"Labels": label_set},
        "State": state,
    }


class BatchJobDriver:
    """Fake daemon implementing the admission and headless batch methods."""

    immutable_toolchain_cache_name = staticmethod(ContainerDriver.immutable_toolchain_cache_name)

    def __init__(
        self,
        *,
        toolchain=False,
        runtime_identity=None,
        toolchain_identity=None,
    ):
        self.toolchain = toolchain
        self.runtime_identity = runtime_identity or globals()["runtime_identity"]()
        self.toolchain_identity = toolchain_identity or globals()["toolchain_identity"]()
        self.containers: dict[str, dict] = {}
        self.names: dict[str, str] = {}
        self.created: list[dict] = []
        self.started: list[str] = []
        self.stopped: list[tuple[str, int]] = []
        self.deleted: list[tuple[str, bool]] = []
        self.prepared: list[dict] = []
        self.toolchain_calls: list[tuple[str, str, list[str]]] = []
        self.image_env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root"}
        self.image_env_by_image: dict[str, dict[str, str]] = {}
        self.image_env_calls: list[str] = []
        self.logs = "job output"
        self.log_error: BaseException | None = None
        self.prepare_error: BaseException | None = None
        self.toolchain_error: BaseException | None = None
        self.volume_missing = False
        self.volume_error: BaseException | None = None
        self.create_side_effect = None
        self.start_side_effect = None
        self.stop_side_effect = None
        self.delete_side_effect = None
        self.on_create = None
        self.on_start = None
        self._counter = 0

    async def image_exists(self, image):
        return True

    async def resolve_image(self, image):
        if self.toolchain and image == self.toolchain_identity["local_id"]:
            return copy.deepcopy(self.toolchain_identity)
        if image == self.runtime_identity["local_id"]:
            return copy.deepcopy(self.runtime_identity)
        raise AssertionError(f"unexpected image resolution: {image}")

    async def pull_image(self, image):
        raise AssertionError("immutable admission must never pull a mutable tag")

    async def get_volume(self, name):
        if self.volume_error is not None:
            raise self.volume_error
        return None if self.volume_missing else {"Name": name}

    async def prepare_batch_volume(self, *, name, image, volume, labels, timeout_seconds=30):
        self.prepared.append(
            {
                "name": name,
                "image": image,
                "volume": volume,
                "labels": labels,
                "timeout_seconds": timeout_seconds,
            }
        )
        if self.prepare_error is not None:
            raise self.prepare_error

    async def prepare_immutable_toolchain_volume(self, image, cache_name, mount_paths):
        self.toolchain_calls.append((image, cache_name, list(mount_paths)))
        if self.toolchain_error is not None:
            raise self.toolchain_error
        return {
            "mounts": list(mount_paths),
            "env": {"TOOLCHAIN_ENV": "enabled", "PATH_EXTRA": "${PATH}"},
            "env_prepend": {"PATH": "/opt/nuke/bin"},
        }

    async def get_image_env(self, image):
        self.image_env_calls.append(image)
        return dict(self.image_env_by_image.get(image, self.image_env))

    async def create_batch_container(
        self,
        *,
        name,
        image,
        argv,
        mounts,
        labels,
        limits,
        env,
        workdir="/work",
        timeout_seconds=None,
        input_mounts=None,
    ):
        if self.on_create is not None:
            await self.on_create()
        if self.create_side_effect is not None:
            result = self.create_side_effect
            if callable(result):
                result = await result()
            if isinstance(result, BaseException):
                raise result
        self._counter += 1
        container_id = f"created-{self._counter}"
        self.created.append(
            {
                "name": name,
                "image": image,
                "argv": list(argv),
                "mounts": copy.deepcopy(mounts),
                "input_mounts": copy.deepcopy(input_mounts or []),
                "labels": dict(labels),
                "limits": copy.deepcopy(limits),
                "env": dict(env),
                "workdir": workdir,
                "timeout_seconds": timeout_seconds,
            }
        )
        self.names[name] = container_id
        self.containers[container_id] = container_info(
            job_id=labels["nukelab.job.id"],
            fencing_token=labels["nukelab.job.fence"],
            container_name=name,
            container_id=container_id,
            status="created",
            image=image,
        )
        return container_id

    async def get_container_by_name(self, name):
        return self.names.get(name)

    async def get_container_info(self, container_id):
        info = self.containers.get(container_id)
        if info is None:
            resolved = self.names.get(container_id)
            info = self.containers.get(resolved) if resolved else None
        if info is None:
            raise ContainerDriverError("not found", status=404)
        return copy.deepcopy(info)

    async def list_containers(self, filters=None, *, all=False):
        infos = list(self.containers.values())
        wanted: list[str] = []
        if isinstance(filters, dict):
            raw = filters.get("label")
            if isinstance(raw, str):
                wanted = [raw]
            elif isinstance(raw, list):
                wanted = [value for value in raw if isinstance(value, str)]
        if wanted:

            def matches(info):
                labels = info.get("Config", {}).get("Labels", {})
                for item in wanted:
                    key, _, expected = item.partition("=")
                    if key not in labels:
                        return False
                    if expected and labels[key] != expected:
                        return False
                return True

            infos = [info for info in infos if matches(info)]
        return [copy.deepcopy(info) for info in infos]

    async def start_container(self, container_id):
        if self.on_start is not None:
            await self.on_start()
        if self.start_side_effect is not None:
            result = self.start_side_effect
            if callable(result):
                result = await result()
            if isinstance(result, BaseException):
                raise result
        self.started.append(container_id)
        info = self.containers[container_id]
        info["State"].update(
            {
                "Status": "running",
                "Running": True,
                "StartedAt": iso(utc_now()),
            }
        )

    async def stop_container(self, container_id, timeout=30):
        self.stopped.append((container_id, timeout))
        if self.stop_side_effect is not None:
            result = self.stop_side_effect
            if callable(result):
                result = await result()
            if isinstance(result, BaseException):
                raise result
        info = self.containers.get(container_id)
        if info is None:
            raise ContainerDriverError("not found", status=404)
        if not info["State"]["Running"]:
            raise ContainerDriverError("not modified", status=304)
        info["State"].update(
            {
                "Status": "exited",
                "Running": False,
                "ExitCode": 143,
                "FinishedAt": iso(utc_now()),
            }
        )

    async def delete_container(self, container_id, force=True):
        self.deleted.append((container_id, force))
        if self.delete_side_effect is not None:
            result = self.delete_side_effect
            if callable(result):
                result = await result()
            if isinstance(result, BaseException):
                raise result
        info = self.containers.pop(container_id, None)
        if info is None:
            raise ContainerDriverError("not found", status=404)
        name = info["Name"].lstrip("/")
        self.names.pop(name, None)

    async def get_container_logs(self, container_id, tail=100, **kwargs):
        if self.log_error is not None:
            raise self.log_error
        return self.logs

    def add_job_container(self, job, **changes):
        container_id = changes.pop("container_id", "job-container")
        info = container_info(
            job_id=job.id,
            fencing_token=job.fencing_token,
            container_name=job.container_name,
            container_id=container_id,
            **changes,
        )
        self.containers[container_id] = info
        if job.container_name:
            self.names[job.container_name] = container_id
        return container_id

    def add_prep_helper(
        self, job_id, *, container_id="prep-helper", status="exited", fence=None, volume_name=None
    ):
        info = container_info(
            job_id=job_id,
            fencing_token=uuid.uuid4(),
            container_name=f"nukelab-job-prep-{job_id}",
            container_id=container_id,
            status=status,
            labels={
                "nukelab.batch.prep": str(job_id),
            },
        )
        info["Config"]["Labels"] = {
            "nukelab.managed": "true",
            "nukelab.batch.prep": str(job_id),
            "nukelab.job.fence": str(fence),
        }
        info["Mounts"] = [
            {
                "Type": "volume",
                "Name": volume_name,
                "Destination": "/work",
                "RW": True,
            }
        ]
        self.containers[container_id] = info
        self.names[f"nukelab-job-prep-{job_id}"] = container_id
        return container_id


@pytest.fixture(autouse=True)
def batch_settings(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", False)
    monkeypatch.setattr(settings, "batch_jobs_max_active_fleet", 5)
    monkeypatch.setattr(settings, "batch_jobs_max_active_per_owner", 10)


async def cleanup_owner(owner_id):
    async with AsyncSession(test_engine) as cleanup, cleanup.begin():
        await cleanup.execute(delete(VolumeOperation).where(VolumeOperation.owner_id == owner_id))
        await cleanup.execute(delete(BatchJob).where(BatchJob.user_id == owner_id))
        await cleanup.execute(delete(BatchJobGroup).where(BatchJobGroup.user_id == owner_id))
        await cleanup.execute(delete(Volume).where(Volume.owner_id == owner_id))
        await cleanup.execute(delete(ResourceQuota).where(ResourceQuota.user_id == owner_id))
        await cleanup.execute(
            delete(EnvironmentRevision).where(
                EnvironmentRevision.template_id.in_(
                    select(EnvironmentTemplate.id).where(
                        EnvironmentTemplate.slug.like("admission-env-%")
                    )
                )
            )
        )
        await cleanup.execute(
            delete(EnvironmentTemplate).where(EnvironmentTemplate.slug.like("admission-env-%"))
        )
        await cleanup.execute(delete(ServerPlan).where(ServerPlan.slug.like("admission-plan-%")))
        await cleanup.execute(delete(User).where(User.id == owner_id))


async def create_queued_job(
    *, toolchain=False, argv=None, max_runtime_seconds=600, with_input_volume=False
):
    marker = uuid.uuid4().hex
    owner_id = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
        owner = User(
            id=owner_id,
            username=f"runtime-{marker}",
            email=f"runtime-{marker}@example.test",
            role="user",
            is_active=True,
            is_verified=True,
            nuke_balance=100,
        )
        db.add(owner)
        await db.flush()
        resources = await _make_resources(db, owner, toolchain=toolchain)
        input_volume = None
        if with_input_volume:
            input_volume = Volume(
                name=f"runtime-input-{marker[:12]}",
                display_name="Runtime input",
                owner_id=owner.id,
                visibility="private",
                max_size_bytes=1024**3,
                status="active",
            )
            db.add(input_volume)
            await db.flush()
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, owner_id)
        previous_submission = settings.batch_jobs_submission_enabled
        settings.batch_jobs_submission_enabled = True
        try:
            detail = await BatchJobService(db).submit(
                owner,
                uuid.uuid4().hex,
                BatchJobSubmitRequest(
                    name=f"runtime-{marker}",
                    revision_id=resources.revision.id,
                    plan_id=resources.plan.id,
                    volume_id=resources.volume.id,
                    argv=argv or ["python", "-c", "print('ok')"],
                    max_runtime_seconds=max_runtime_seconds,
                    input_volumes=(
                        [{"volume_id": input_volume.id, "mount_path": "inputs/dataset"}]
                        if input_volume is not None
                        else []
                    ),
                ),
            )
        finally:
            settings.batch_jobs_submission_enabled = previous_submission
    return SimpleNamespace(
        job_id=detail.id,
        owner_id=owner_id,
        plan_id=resources.plan.id,
        revision_id=resources.revision.id,
        template_id=resources.template.id,
        volume_id=resources.volume.id,
        volume_name=resources.volume.name,
        input_volume_id=input_volume.id if input_volume is not None else None,
        input_volume_name=input_volume.name if input_volume is not None else None,
        resources=resources,
    )


async def admit_job(fixture, driver):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        admission = await BatchJobAdmissionService(db, driver).admit(
            fixture.job_id, executor_id=uuid.uuid4()
        )
    assert isinstance(admission, JobAdmission)
    return admission


async def load_job(job_id):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        return await db.get(BatchJob, job_id, populate_existing=True)


async def set_job(job_id, **values):
    async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
        job = await db.scalar(
            select(BatchJob)
            .where(BatchJob.id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        for key, value in values.items():
            setattr(job, key, value)
        return job


async def volume_operation(job_id):
    async with AsyncSession(test_engine) as db:
        return await db.scalar(
            select(VolumeOperation).where(VolumeOperation.operation_id == job_id)
        )


@pytest_asyncio.fixture
async def committed_queued_job():
    fixture = await create_queued_job()
    try:
        yield fixture
    finally:
        await cleanup_owner(fixture.owner_id)


@pytest_asyncio.fixture
async def committed_admitted_job():
    fixture = await create_queued_job()
    driver = make_driver()
    admission = await admit_job(fixture, driver)
    fixture.driver = driver
    fixture.admission = admission
    try:
        yield fixture
    finally:
        await cleanup_owner(fixture.owner_id)


@pytest_asyncio.fixture
async def committed_toolchain_job(runtime_worker):
    fixture = await create_queued_job(toolchain=True)
    driver = make_driver(toolchain=True)
    admission = await admit_job(fixture, driver)
    fixture.driver = driver
    fixture.admission = admission
    try:
        yield fixture
    finally:
        await cleanup_owner(fixture.owner_id)


class RuntimeHarness:
    def __init__(self, db, driver):
        self.db = db
        self.driver = driver
        self.service = BatchJobRuntimeService(db, driver)


@pytest.fixture
def runtime_worker(monkeypatch):
    executor_id = uuid.uuid4()
    monkeypatch.setattr("app.services.batch_job_runtime.current_executor_id", lambda: executor_id)
    monkeypatch.setattr("app.services.batch_job_finalizer.current_executor_id", lambda: executor_id)
    return executor_id


@pytest_asyncio.fixture
async def runtime_harness(committed_admitted_job, runtime_worker):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        yield RuntimeHarness(db, committed_admitted_job.driver), committed_admitted_job


@pytest.mark.asyncio
async def test_start_persists_both_checkpoints_before_runtime_calls(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver
    observed = {}

    async def on_create():
        job = await load_job(fixture.job_id)
        observed["create_requested_at"] = job.create_requested_at
        observed["start_before_create"] = job.start_requested_at

    async def on_start():
        job = await load_job(fixture.job_id)
        observed["start_requested_at"] = job.start_requested_at

    driver.on_create = on_create
    driver.on_start = on_start

    result = await harness.service.start(fixture.job_id)

    assert result.action == "running"
    assert observed["create_requested_at"] is not None
    assert observed["start_before_create"] is None
    assert observed["start_requested_at"] is not None
    assert len(driver.created) == 1
    assert driver.started == ["created-1"]
    assert driver.prepared[0]["name"] == f"nukelab-job-prep-{fixture.job_id}"
    assert driver.prepared[0]["volume"] == fixture.volume_name

    job = await load_job(fixture.job_id)
    assert job.state == "running"
    assert job.reservation_active is True
    assert job.container_id == "created-1"
    assert job.started_at is not None
    assert job.deadline_at is not None
    assert job.start_observed_at is not None
    assert job.heartbeat_at is not None

    created = driver.created[0]
    assert created["name"] == f"nukelab-job-{fixture.job_id}"
    assert created["image"] == JOB_IMAGE_ID
    assert created["argv"] == ["python", "-c", "print('ok')"]
    assert created["workdir"] == "/work"
    assert created["timeout_seconds"] == 600
    assert created["mounts"] == [
        {
            "Type": "volume",
            "Source": fixture.volume_name,
            "Target": "/work",
            "ReadOnly": False,
        }
    ]
    assert created["labels"] == {
        "nukelab.managed": "true",
        "nukelab.workload": "job",
        "nukelab.job.id": str(fixture.job_id),
        "nukelab.job.fence": str(fixture.admission.fencing_token),
    }
    assert created["limits"]["memory_bytes"] == 1024 * 1024**2
    assert created["env"]["NUKELAB_JOB_ID"] == str(fixture.job_id)
    assert created["env"]["NUKELAB_JOB_NAME"] == job.name
    assert created["env"]["NUKELAB_USER_ID"] == str(fixture.owner_id)
    assert created["env"]["NUKELAB_CPU_COUNT"] == "1"
    assert created["env"]["OMP_NUM_THREADS"] == "1"
    assert created["env"]["PRIVATE_VALUE"] == "must-not-leak"


@pytest.mark.asyncio
async def test_runtime_mounts_input_volumes_read_only(runtime_worker):
    fixture = await create_queued_job(with_input_volume=True)
    driver = make_driver()
    try:
        admission = await admit_job(fixture, driver)
        assert admission.input_volumes == [
            {
                "volume_id": fixture.input_volume_id,
                "volume_name": fixture.input_volume_name,
                "display_name": "Runtime input",
                "mount_path": "inputs/dataset",
                "target": "/inputs/dataset",
                "visibility": "private",
                "fencing_token": admission.input_volumes[0]["fencing_token"],
            }
        ]
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)
        assert result.action == "running"
        created = driver.created[0]
        assert created["mounts"] == [
            {
                "Type": "volume",
                "Source": fixture.volume_name,
                "Target": "/work",
                "ReadOnly": False,
            }
        ]
        assert created["input_mounts"] == [
            {
                "Type": "volume",
                "Source": fixture.input_volume_name,
                "Target": "/inputs/dataset",
                "ReadOnly": True,
            }
        ]
    finally:
        await cleanup_owner(fixture.owner_id)


@pytest.mark.asyncio
async def test_duplicate_start_never_creates_or_starts_twice(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver
    first = await harness.service.start(fixture.job_id)
    second = await harness.service.start(fixture.job_id)
    assert first.action == "running"
    assert second.action in ("running", "noop")
    assert len(driver.created) == 1
    assert driver.started == ["created-1"]


@pytest.mark.asyncio
async def test_duplicate_start_claims_preparation_before_runtime_io(
    committed_toolchain_job, monkeypatch
):
    import asyncio

    fixture = committed_toolchain_job
    driver = fixture.driver
    executor_id = uuid.uuid4()
    monkeypatch.setattr("app.services.batch_job_runtime.current_executor_id", lambda: executor_id)

    entered = asyncio.Event()
    release = asyncio.Event()
    original_prepare = driver.prepare_batch_volume

    async def gated_prepare(**kwargs):
        entered.set()
        await release.wait()
        return await original_prepare(**kwargs)

    driver.prepare_batch_volume = gated_prepare

    async with (
        AsyncSession(test_engine, expire_on_commit=False) as first_db,
        AsyncSession(test_engine, expire_on_commit=False) as second_db,
    ):
        first = asyncio.create_task(BatchJobRuntimeService(first_db, driver).start(fixture.job_id))
        await asyncio.wait_for(entered.wait(), timeout=5)
        second = await asyncio.wait_for(
            BatchJobRuntimeService(second_db, driver).start(fixture.job_id), timeout=5
        )
        release.set()
        first_result = await asyncio.wait_for(first, timeout=10)

    assert first_result.action == "running"
    assert second.action == "deferred"
    assert len(driver.toolchain_calls) == 1
    assert len(driver.prepared) == 1
    assert len(driver.created) == 1
    assert len(driver.started) == 1
    job = await load_job(fixture.job_id)
    assert job.state == "running"
    assert job.reservation_active is True


@pytest.mark.asyncio
async def test_cancel_before_start_releases_cancelled_without_create(
    runtime_harness,
):
    harness, fixture = runtime_harness
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, fixture.owner_id)
        cancelled = await BatchJobService(db).cancel(owner, fixture.job_id)
    assert cancelled.state == "cancelling"

    result = await harness.service.start(fixture.job_id)

    assert result.action == "cancelled"
    assert harness.driver.created == []
    assert harness.driver.started == []
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.outcome_code == "cancelled"
    assert job.reason_code == "request_cancelled"
    assert job.proof_class == "control_plane"
    assert job.reservation_active is False
    guard = await volume_operation(fixture.job_id)
    assert guard.state == "failed"


@pytest.mark.asyncio
async def test_create_409_adopts_matching_named_container(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver
    adopted_id = "adopted-container"
    driver.create_side_effect = ContainerDriverError("name exists", status=409)
    driver.add_job_container(
        SimpleNamespace(
            id=fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            container_name=f"nukelab-job-{fixture.job_id}",
        ),
        container_id=adopted_id,
        status="created",
    )

    result = await harness.service.start(fixture.job_id)

    assert result.action == "running"
    assert driver.started == [adopted_id]
    job = await load_job(fixture.job_id)
    assert job.container_id == adopted_id
    assert job.state == "running"


@pytest.mark.asyncio
async def test_lost_create_response_requires_recovery(runtime_harness):
    harness, fixture = runtime_harness
    harness.driver.create_side_effect = TimeoutError()

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert job.create_requested_at is not None
    guard = await volume_operation(fixture.job_id)
    assert guard.state == "reserved"


@pytest.mark.asyncio
async def test_lost_start_response_adopts_running_container(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def start_then_fail():
        driver.containers["created-1"]["State"].update(
            {
                "Status": "running",
                "Running": True,
                "StartedAt": iso(utc_now()),
            }
        )
        return ContainerDriverError("gateway timeout", status=504)

    driver.start_side_effect = start_then_fail

    result = await harness.service.start(fixture.job_id)

    assert result.action == "running"
    job = await load_job(fixture.job_id)
    assert job.state == "running"
    assert job.container_id == "created-1"


@pytest.mark.asyncio
async def test_uncertain_start_without_running_container_retains_guard(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver
    driver.start_side_effect = ContainerDriverError("engine unavailable", status=503)

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    guard = await volume_operation(fixture.job_id)
    assert guard.state == "reserved"


@pytest.mark.asyncio
async def test_volume_prepare_failure_is_terminal(runtime_harness):
    harness, fixture = runtime_harness
    harness.driver.prepare_error = ContainerDriverError("batch_volume_prepare_failed")

    result = await harness.service.start(fixture.job_id)

    assert result.action == "failed"
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reason_code == "volume_unavailable"
    assert job.proof_class == "control_plane"
    assert job.reservation_active is False
    assert harness.driver.created == []


@pytest.mark.asyncio
async def test_volume_prepare_unknown_requires_recovery(runtime_harness):
    harness, fixture = runtime_harness
    harness.driver.prepare_error = ContainerDriverError("batch_volume_prepare_unknown")

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert harness.driver.created == []


@pytest.mark.asyncio
async def test_missing_work_volume_fails_before_create(runtime_harness):
    harness, fixture = runtime_harness
    harness.driver.volume_missing = True

    result = await harness.service.start(fixture.job_id)

    assert result.action == "failed"
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reason_code == "volume_unavailable"
    assert harness.driver.created == []


@pytest.mark.asyncio
async def test_toolchain_is_prepared_and_mounted_read_only(committed_toolchain_job):
    driver = committed_toolchain_job.driver
    driver.image_env_by_image = {
        JOB_IMAGE_ID: {"PATH": "/runtime/bin", "RUNTIME_ONLY": "runtime"},
        TOOLCHAIN_IMAGE_ID: {"PATH": "/toolchain/bin", "TOOLCHAIN_ONLY": "toolchain"},
    }
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        result = await service.start(committed_toolchain_job.job_id)

    assert result.action == "running"
    assert len(driver.toolchain_calls) == 1
    image, cache_name, mounts = driver.toolchain_calls[0]
    assert image == TOOLCHAIN_IMAGE_ID
    assert mounts == ["/opt/nuke"]
    created = driver.created[0]
    assert created["mounts"][1] == {
        "Type": "volume",
        "Source": cache_name,
        "Target": "/opt/nuke",
        "ReadOnly": True,
    }
    assert created["env"]["TOOLCHAIN_ENV"] == "enabled"
    assert created["env"]["NUKE_DIR"] == "/opt/nuke"
    # Manifest defaults expand against the toolchain image, not the runtime.
    assert created["env"]["PATH"] == "/opt/nuke/bin:/toolchain/bin"
    assert created["env"]["PATH_EXTRA"] == "/opt/nuke/bin:/toolchain/bin"
    assert driver.image_env_calls == [TOOLCHAIN_IMAGE_ID]


@pytest.mark.asyncio
async def test_persisted_start_request_prevents_restart(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver
    await set_job(
        fixture.job_id,
        state="starting",
        create_requested_at=utc_now(),
        start_requested_at=utc_now(),
        heartbeat_at=utc_now() - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
    )
    driver.add_job_container(
        SimpleNamespace(
            id=fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            container_name=f"nukelab-job-{fixture.job_id}",
        ),
        container_id="existing-container",
        status="created",
    )

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    assert driver.started == []
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"


@pytest.mark.asyncio
async def test_executor_unconfirmed_retains_reservation_and_guard(committed_admitted_job):
    fixture = committed_admitted_job
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, fixture.driver)
        result = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            executor_terminated=False,
        )
    assert result.executor_unconfirmed is True
    job = await load_job(fixture.job_id)
    assert job.state == "starting"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_repeated_terminal_release_is_idempotent(committed_admitted_job):
    fixture = committed_admitted_job
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, fixture.driver)
        first = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            executor_terminated=True,
            log_state="available",
            log_text="first result",
        )
        second = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            executor_terminated=True,
            log_state="available",
            log_text="second result",
        )
    assert first.applied is True
    assert second.already_terminal is True
    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.exit_code == 0
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "succeeded"
    from app.models.batch_job import BatchJobLog

    async with AsyncSession(test_engine) as db:
        payload = await db.get(BatchJobLog, fixture.job_id)
    assert payload.text == "first result"


def test_sanitize_environment_drops_platform_and_fixed_keys():
    environment = sanitize_environment(
        {
            "environment_variables": {
                "SAFE": "value",
                "HOME": "/root",
                "NUKELAB_AUTH_ENABLED": "true",
                "JWT_SECRET": "secret",
                "DATABASE_URL": "postgres://secret",
                "invalid-key": "value",
                "NOT_A_STRING": 3,
            }
        }
    )
    assert environment == {"SAFE": "value"}


def test_capture_tail_counts_bytes_and_truncates_safely(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_log_tail_bytes", 8)
    capture = capture_tail("abcdefghij")
    assert capture.state == "truncated"
    assert capture.truncated is True
    assert capture.size_bytes == 10
    assert capture.text == "cdefghij"

    malformed = capture_tail("\udcffabcdefghij")
    assert malformed.state == "truncated"
    assert malformed.size_bytes > 8


def test_container_status_and_identity_validation():
    job = SimpleNamespace(
        job_id=uuid.uuid4(),
        fencing_token=uuid.uuid4(),
        container_name="nukelab-job-example",
        runtime_identity={"local_id": JOB_IMAGE_ID},
    )
    info = container_info(
        job_id=job.job_id,
        fencing_token=job.fencing_token,
        container_name=job.container_name,
        status="created",
    )
    assert container_status(info) == "created"
    assert validate_job_container(job, info) is None
    assert (
        validate_job_container(job, container_info(job_id=job.job_id, fencing_token=uuid.uuid4()))
        == "identity_mismatch"
    )


async def register_worker(
    executor_id,
    *,
    state="stopped",
    heartbeat_at=None,
    container_id=None,
    container_started_at=None,
    single_process_container=False,
):
    if executor_id is None:
        return
    async with AsyncSession(test_engine) as db, db.begin():
        db.add(
            WorkerHeartbeat(
                executor_id=executor_id,
                hostname="runtime-test",
                pid=1,
                schema_version="test",
                state=state,
                heartbeat_at=heartbeat_at or utc_now(),
                container_id=container_id,
                container_started_at=container_started_at,
                single_process_container=single_process_container,
            )
        )


async def service_snapshot(service, job_id):
    snapshot = await service.load(job_id)
    assert snapshot is not None
    return snapshot


@pytest.mark.asyncio
async def test_cancel_after_unresolved_start_request_retains_created_object(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=now,
        create_requested_at=now - timedelta(seconds=10),
        start_requested_at=now - timedelta(seconds=5),
        container_id="created-only",
    )
    driver.add_job_container(editor, container_id="created-only", status="created")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.resolve_unstarted(snapshot, cancelled=True)

    assert result.action == "recovery_required"
    assert not driver.deleted
    assert not driver.started
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_created_object_deletion_conflict_retains_reservation(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=now,
        create_requested_at=now - timedelta(seconds=10),
        start_requested_at=now - timedelta(seconds=5),
        container_id="created-only",
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    driver.delete_side_effect = ContainerDriverError("container busy", status=409)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.resolve_unstarted(snapshot, cancelled=True)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert job.container_id == "created-only"
    assert (await volume_operation(fixture.job_id)).state == "reserved"
    assert driver.started == []


@pytest.mark.asyncio
async def test_created_object_identity_mismatch_retains_reservation(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=now,
        create_requested_at=now - timedelta(seconds=10),
        container_id="created-only",
    )
    driver.add_job_container(
        editor,
        container_id="created-only",
        status="created",
        labels={"nukelab.job.fence": str(uuid.uuid4())},
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.resolve_unstarted(snapshot, cancelled=True)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"
    assert driver.deleted == []


@pytest.mark.asyncio
async def test_daemon_unavailable_retains_reservation(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=now,
        create_requested_at=now - timedelta(seconds=10),
        container_id="created-only",
    )

    async def unavailable(*args, **kwargs):
        raise RuntimeError("daemon unavailable")

    driver.get_container_info = unavailable
    driver.get_container_by_name = unavailable
    driver.list_containers = unavailable

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.resolve_unstarted(snapshot, cancelled=True)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_surviving_preparation_helper_retains_reservation(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=now,
        create_requested_at=now - timedelta(seconds=10),
        container_id="created-only",
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    driver.add_prep_helper(fixture.job_id, status="exited")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.resolve_unstarted(snapshot, cancelled=True)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_start_failure_after_create_removes_object_and_journals_zero_usage(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        create_requested_at=now - timedelta(seconds=10),
        container_id="created-only",
        executor_id=uuid.uuid4(),
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    await register_worker(editor.executor_id)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.resolve_unstarted(snapshot)

    assert result.action == "failed"
    assert driver.started == []
    assert driver.deleted[0] == ("created-only", False)
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reason_code == "runtime_unverifiable"
    assert job.started_at is None
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
async def test_live_owning_executor_settles_cancel_claimed_before_create(
    runtime_harness, monkeypatch
):
    harness, fixture = runtime_harness
    driver = harness.driver
    executor_id = uuid.uuid4()
    await register_worker(executor_id, state="running")
    monkeypatch.setattr("app.services.batch_job_runtime.current_executor_id", lambda: executor_id)
    monkeypatch.setattr("app.services.batch_job_finalizer.current_executor_id", lambda: executor_id)
    original_prepare = harness.service._prepare

    async def prepare_then_cancel(snapshot):
        result = await original_prepare(snapshot)
        await set_job(
            fixture.job_id,
            state="cancelling",
            stop_requested_at=utc_now(),
        )
        return result

    monkeypatch.setattr(harness.service, "_prepare", prepare_then_cancel)
    result = await harness.service.start(fixture.job_id)

    assert result.action == "cancelled"
    assert driver.created == []
    assert driver.started == []
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.started_at is None
    assert job.reservation_active is False
    assert job.charged_credits == 0
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
async def test_live_owning_executor_settles_definitive_start_failure(runtime_harness, monkeypatch):
    harness, fixture = runtime_harness
    driver = harness.driver
    executor_id = uuid.uuid4()
    await register_worker(executor_id, state="running")
    monkeypatch.setattr("app.services.batch_job_runtime.current_executor_id", lambda: executor_id)
    monkeypatch.setattr("app.services.batch_job_finalizer.current_executor_id", lambda: executor_id)
    driver.start_side_effect = ContainerDriverError("missing", status=404)

    result = await harness.service.start(fixture.job_id)

    assert result.action == "failed"
    assert len(driver.created) == 1
    assert driver.started == []
    assert driver.deleted[0][1] is False
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reason_code == "runtime_unverifiable"
    assert job.started_at is None
    assert job.reservation_active is False
    assert job.charged_credits == 0
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_field", ["container_id", "executor_id", "start_requested_at"])
async def test_claim_change_between_inspect_and_finalize_retains_reservation(
    committed_admitted_job,
    changed_field,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        create_requested_at=now - timedelta(minutes=10),
        container_id="job-container",
        executor_id=uuid.uuid4(),
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
        reservation_active=True,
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
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        proof = await service.build_release_proof(
            snapshot,
            kind="exited",
            exit_code=0,
            finished_at=now - timedelta(minutes=1),
        )
        assert proof is not None

    changes = {
        "container_id": "replaced-container",
        "executor_id": uuid.uuid4(),
        "start_requested_at": utc_now(),
    }
    await set_job(fixture.job_id, **{changed_field: changes[changed_field]})

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        finalizer = BatchJobFinalizer(db, driver)
        result = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            proof=proof,
        )

    assert result.error == "proof_rejected"
    assert driver.deleted == []
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_stale_release_proof_is_rejected(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        create_requested_at=now - timedelta(minutes=10),
        container_id="job-container",
        executor_id=uuid.uuid4(),
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
        reservation_active=True,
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
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        proof = await service.build_release_proof(
            snapshot,
            kind="exited",
            exit_code=0,
            finished_at=now - timedelta(minutes=1),
        )
        assert proof is not None
        stale = replace(
            proof,
            observed_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
        )
        result = await BatchJobFinalizer(db, driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            proof=stale,
        )

    assert result.error == "proof_rejected"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_proved_release_applies_exactly_once(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="recovery_required",
        reason_code="runtime_unverifiable",
        create_requested_at=now - timedelta(minutes=10),
        container_id="job-container",
        executor_id=uuid.uuid4(),
        heartbeat_at=now - timedelta(seconds=settings.batch_jobs_heartbeat_stale_seconds + 5),
        reservation_active=True,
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
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        proof = await service.build_release_proof(
            snapshot,
            kind="exited",
            exit_code=0,
            finished_at=now - timedelta(minutes=1),
        )
        assert proof is not None
        finalizer = BatchJobFinalizer(db, driver)
        first = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            proof=proof,
        )
        second = await finalizer.finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="succeeded",
            outcome_code="succeeded",
            proof_class="runtime",
            exit_code=0,
            proof=proof,
        )

    assert first.applied is True
    assert second.already_terminal is True
    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "succeeded"
    assert driver.deleted == [("job-container", False)]


@pytest.mark.asyncio
async def test_concurrent_cancel_during_preparation_never_creates(
    committed_admitted_job,
):
    import asyncio

    fixture = committed_admitted_job
    driver = fixture.driver
    entered = asyncio.Event()
    release = asyncio.Event()
    original_prepare = driver.prepare_batch_volume

    async def gated_prepare(**kwargs):
        entered.set()
        await release.wait()
        return await original_prepare(**kwargs)

    driver.prepare_batch_volume = gated_prepare

    async with AsyncSession(test_engine, expire_on_commit=False) as first_db:
        task = asyncio.create_task(BatchJobRuntimeService(first_db, driver).start(fixture.job_id))
        await asyncio.wait_for(entered.wait(), timeout=5)
        async with AsyncSession(test_engine, expire_on_commit=False) as cancel_db:
            owner = await cancel_db.get(User, fixture.owner_id)
            cancelled = await BatchJobService(cancel_db).cancel(owner, fixture.job_id)
        assert cancelled.state == "cancelling"
        release.set()
        result = await asyncio.wait_for(task, timeout=10)

    assert result.action == "cancelled"
    assert driver.created == []
    assert driver.started == []
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.started_at is None
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


def test_release_proof_contract_rejects_incomplete_evidence():
    now = utc_now()
    base = {
        "observed_at": now,
        "container_id": None,
        "create_requested_at": None,
        "start_requested_at": None,
        "executor_id": None,
        "heartbeat_at": None,
        "stop_requested_at": None,
        "helper_absent": True,
    }
    with pytest.raises(ValueError):
        JobReleaseProof(kind="unknown", **base)
    with pytest.raises(ValueError):
        JobReleaseProof(kind="no_runtime", **{**base, "liveness": "unknown"})
    with pytest.raises(ValueError):
        JobReleaseProof(kind="no_runtime", **{**base, "observed_at": "now"})
    with pytest.raises(ValueError):
        JobReleaseProof(kind="no_runtime", **{**base, "helper_absent": False})
    with pytest.raises(ValueError):
        JobReleaseProof(kind="no_runtime", **{**base, "create_requested_at": now})
    with pytest.raises(ValueError):
        JobReleaseProof(kind="removed", **base)
    with pytest.raises(ValueError):
        JobReleaseProof(kind="removed", **{**base, "container_id": "job"})
    with pytest.raises(ValueError):
        JobReleaseProof(kind="exited", **base)
    with pytest.raises(ValueError):
        JobReleaseProof(kind="exited", **{**base, "container_id": "job", "exit_code": 0})
    with pytest.raises(ValueError):
        JobReleaseProof(kind="absent", **base)
    with pytest.raises(ValueError):
        JobReleaseProof(
            kind="absent",
            **{**base, "create_requested_at": now, "liveness": "ambiguous"},
        )
    with pytest.raises(ValueError):
        JobReleaseProof(
            kind="absent",
            **{**base, "create_requested_at": now, "claim_owned": True},
        )
    owned = JobReleaseProof(
        kind="absent",
        **{
            **base,
            "create_requested_at": now,
            "executor_id": uuid.uuid4(),
            "claim_owned": True,
        },
    )
    assert owned.claim_owned is True
    removed = JobReleaseProof(
        kind="removed",
        **{**base, "container_id": "job", "stop_applied": True},
    )
    assert removed.kind == "removed"
    exited = JobReleaseProof(
        kind="exited",
        **{
            **base,
            "container_id": "job",
            "exit_code": 0,
            "finished_at": now,
        },
    )
    assert exited.exit_code == 0


@pytest.mark.asyncio
async def test_executor_liveness_uses_process_registry_and_incarnation(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, fixture.driver)
        snapshot = await service_snapshot(service, fixture.job_id)

        unknown = replace(
            snapshot,
            executor_id=uuid.uuid4(),
            heartbeat_at=utc_now() - timedelta(days=1),
        )
        assert await executor_liveness(db, unknown) == "ambiguous"

        alive_executor = uuid.uuid4()
        await register_worker(alive_executor, state="running", heartbeat_at=utc_now())
        alive = replace(unknown, executor_id=alive_executor)
        assert await executor_liveness(db, alive) == "alive"

        stopped_executor = uuid.uuid4()
        await register_worker(stopped_executor, state="stopped", heartbeat_at=utc_now())
        stopped = replace(unknown, executor_id=stopped_executor)
        assert await executor_liveness(db, stopped) == "stopped"

        stale_executor = uuid.uuid4()
        await register_worker(
            stale_executor,
            state="running",
            heartbeat_at=utc_now() - timedelta(seconds=settings.worker_heartbeat_stale_seconds + 5),
        )
        stale = replace(unknown, executor_id=stale_executor)
        assert await executor_liveness(db, stale) == "ambiguous"


@pytest.mark.asyncio
async def test_executor_liveness_uses_worker_container_incarnation(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    now = utc_now()
    stale_at = now - timedelta(seconds=settings.worker_heartbeat_stale_seconds + 5)
    executor = uuid.uuid4()
    await register_worker(
        executor,
        state="running",
        heartbeat_at=stale_at,
        container_id="worker-1",
        container_started_at="2026-11-29T00:00:00Z",
        single_process_container=True,
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = replace(
            await service_snapshot(service, fixture.job_id),
            executor_id=executor,
            heartbeat_at=stale_at,
        )

        # The worker container is gone: the stale row is resolved as stopped.
        assert await executor_liveness(db, snapshot, driver=driver) == "stopped"

        # Same live container incarnation: still ambiguous, not stopped.
        driver.containers["worker-1"] = {
            "Id": "worker-1",
            "State": {
                "Running": True,
                "StartedAt": "2026-11-29T00:00:00Z",
            },
        }
        assert await executor_liveness(db, snapshot, driver=driver) == "ambiguous"

        # The worker container restarted with a new incarnation: stopped.
        driver.containers["worker-1"]["State"]["StartedAt"] = "2026-11-29T01:00:00Z"
        assert await executor_liveness(db, snapshot, driver=driver) == "stopped"

        # A fresh successor on the same incarnation also proves replacement.
        driver.containers["worker-1"]["State"]["StartedAt"] = "2026-11-29T00:00:00Z"
        await register_worker(
            uuid.uuid4(),
            state="running",
            heartbeat_at=utc_now(),
            container_id="worker-1",
            container_started_at="2026-11-29T00:00:00Z",
            single_process_container=True,
        )
        assert await executor_liveness(db, snapshot, driver=driver) == "stopped"

        # Multi-process API executors stay ambiguous even with a stale row.
        api_executor = uuid.uuid4()
        await register_worker(
            api_executor,
            state="running",
            heartbeat_at=stale_at,
            container_id="api-1",
            container_started_at="2026-11-29T00:00:00Z",
            single_process_container=False,
        )
        driver.containers["api-1"] = {
            "Id": "api-1",
            "State": {
                "Running": True,
                "StartedAt": "2026-11-29T00:00:00Z",
            },
        }
        api_snapshot = replace(snapshot, executor_id=api_executor)
        assert await executor_liveness(db, api_snapshot, driver=driver) == "ambiguous"


@pytest.mark.asyncio
async def test_cancellation_observer_does_not_take_over_the_claim(
    committed_admitted_job, monkeypatch
):
    fixture = committed_admitted_job
    driver = fixture.driver
    new_executor = uuid.uuid4()
    monkeypatch.setattr(
        "app.services.batch_job_runtime.current_executor_id",
        lambda: new_executor,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, fixture.owner_id)
        cancelled = await BatchJobService(db).cancel(owner, fixture.job_id)
        assert cancelled.state == "cancelling"
        result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)

    assert result.action == "cancelled"
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.executor_id != new_executor
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


def test_release_proof_time_normalization_and_helper_contract():
    from app.services.batch_job_finalizer import _as_naive_utc

    aware = datetime(2026, 1, 1, 12, tzinfo=UTC)
    assert _as_naive_utc(aware) == datetime(2026, 1, 1, 12)
    assert _as_naive_utc(None) is None


def test_classify_exit_precedence_and_forced_timestamp_cutoffs():
    now = utc_now()
    snapshot = SimpleNamespace(
        started_at=now - timedelta(minutes=5),
        deadline_at=now - timedelta(minutes=1),
        stop_requested_at=now - timedelta(minutes=2),
        max_runtime_seconds=600,
    )
    running = {"State": {"Status": "running", "Running": True}}

    oom = {
        "State": {
            "Status": "exited",
            "ExitCode": 0,
            "OOMKilled": True,
            "StartedAt": iso(now - timedelta(minutes=5)),
            "FinishedAt": iso(now),
        }
    }
    assert classify_exit(snapshot, oom, forced=None) == (
        "failed",
        "failed",
        "oom_killed",
        0,
        now - timedelta(minutes=5),
        now,
    )

    no_cutoff = SimpleNamespace(
        started_at=now - timedelta(minutes=5),
        deadline_at=None,
        stop_requested_at=None,
        max_runtime_seconds=600,
    )
    timed = classify_exit(
        no_cutoff,
        {**running, "State": {**running["State"], "ExitCode": 143}},
        forced="deadline",
        stop_applied=True,
    )
    assert timed[0:3] == ("timed_out", "timed_out", "job_deadline_exceeded")
    cancelled = classify_exit(
        no_cutoff,
        {**running, "State": {**running["State"], "ExitCode": 143}},
        forced="cancel",
        stop_applied=True,
    )
    assert cancelled[0:3] == ("cancelled", "cancelled", "request_cancelled")

    late = classify_exit(
        snapshot,
        {
            "State": {
                "Status": "exited",
                "ExitCode": 0,
                "StartedAt": iso(now - timedelta(minutes=5)),
                "FinishedAt": iso(now),
            }
        },
        forced="deadline",
        stop_applied=True,
    )
    assert late[0:3] == ("timed_out", "timed_out", "job_deadline_exceeded")
    late_cancel = classify_exit(
        snapshot,
        {
            "State": {
                "Status": "exited",
                "ExitCode": 0,
                "StartedAt": iso(now - timedelta(minutes=5)),
                "FinishedAt": iso(now),
            }
        },
        forced="cancel",
        stop_applied=True,
    )
    assert late_cancel[0:3] == ("cancelled", "cancelled", "request_cancelled")

    early = classify_exit(
        snapshot,
        {
            "State": {
                "Status": "exited",
                "ExitCode": 0,
                "StartedAt": iso(now - timedelta(minutes=5)),
                "FinishedAt": iso(now - timedelta(minutes=3)),
            }
        },
        forced="deadline",
        stop_applied=True,
    )
    assert early[0] == "succeeded"

    unknown = classify_exit(snapshot, running, forced=None)
    assert unknown[0:3] == ("failed", "runtime_unverifiable", "runtime_unverifiable")


def test_container_status_classifies_dead_unexpected_and_unknown_states():
    assert container_status({"State": {}}) == "unknown"
    assert container_status({"State": {"Status": "dead"}}) == "exited"
    assert container_status({"State": {"Status": "paused"}}) == "paused"
    assert container_status({"State": {"Status": "created"}}) == "created"
    assert (
        container_status(
            {
                "State": {
                    "Status": "exited",
                    "FinishedAt": "2026-01-01T00:00:00Z",
                }
            }
        )
        == "exited"
    )


def test_validate_job_container_rejects_identity_image_and_name_drift():
    job = SimpleNamespace(
        job_id=uuid.uuid4(),
        fencing_token=uuid.uuid4(),
        container_name="nukelab-job-example",
        runtime_identity={"local_id": JOB_IMAGE_ID},
    )
    base = container_info(
        job_id=job.job_id,
        fencing_token=job.fencing_token,
        container_name=job.container_name,
        status="running",
    )
    assert validate_job_container(job, base) is None

    wrong_job = copy.deepcopy(base)
    wrong_job["Config"]["Labels"]["nukelab.job.id"] = str(uuid.uuid4())
    assert validate_job_container(job, wrong_job) == "identity_mismatch"

    wrong_workload = copy.deepcopy(base)
    wrong_workload["Config"]["Labels"]["nukelab.workload"] = "server"
    assert validate_job_container(job, wrong_workload) == "identity_mismatch"

    wrong_image = copy.deepcopy(base)
    wrong_image["Image"] = "sha256:" + "f" * 64
    assert validate_job_container(job, wrong_image) == "identity_mismatch"

    wrong_name = copy.deepcopy(base)
    wrong_name["Name"] = "/nukelab-job-somebody-else"
    assert validate_job_container(job, wrong_name) == "identity_mismatch"


@pytest.mark.asyncio
async def test_start_reports_missing_not_active_and_unusable_runtime_identity(
    committed_admitted_job,
    runtime_worker,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        missing = await service.start(uuid.uuid4())
        assert missing.detail == "job_not_found"

    await set_job(fixture.job_id, reservation_active=False)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        inactive = await BatchJobRuntimeService(db, driver).start(fixture.job_id)
    assert inactive.detail == "not_active"

    await set_job(
        fixture.job_id,
        reservation_active=True,
        state="starting",
        runtime_identity={},
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)
    assert result.action == "failed"
    job = await load_job(fixture.job_id)
    assert job.reason_code == "runtime_unverifiable"
    assert job.proof_class == "control_plane"
    assert job.reservation_active is False
    assert driver.created == []


@pytest.mark.asyncio
async def test_start_without_a_selected_volume_fails_before_create(
    committed_admitted_job,
    runtime_worker,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(fixture.job_id, volume_id=None)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)

    assert result.action == "failed"
    job = await load_job(fixture.job_id)
    assert job.reason_code == "volume_unavailable"
    assert job.proof_class == "control_plane"
    assert driver.created == []


@pytest.mark.asyncio
async def test_volume_inspection_error_retains_recovery(runtime_harness):
    harness, fixture = runtime_harness
    harness.driver.volume_error = RuntimeError("volume backend unavailable")

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert harness.driver.created == []


@pytest.mark.asyncio
async def test_toolchain_without_mounts_falls_back_to_the_approved_root(
    committed_toolchain_job,
):
    fixture = committed_toolchain_job
    driver = fixture.driver
    job = await load_job(fixture.job_id)
    snapshot = copy.deepcopy(job.revision_snapshot)
    snapshot["toolchain_mounts"] = []
    snapshot["configuration"] = {
        key: value for key, value in snapshot["configuration"].items() if key != "tool_mounts"
    }
    await set_job(fixture.job_id, revision_snapshot=snapshot)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)

    assert result.action == "running"
    assert driver.toolchain_calls[0][2] == ["/opt/nuke"]
    assert driver.created[0]["mounts"][1]["Target"] == "/opt/nuke"


@pytest.mark.parametrize(
    "mutation,expected_action,expected_state,expected_reason",
    [
        ("identity_not_dict", "failed", "failed", "artifact_missing"),
        ("identity_without_image", "failed", "failed", "artifact_missing"),
        ("mount_not_string", "failed", "failed", "artifact_missing"),
        ("manifest_mount_mismatch", "failed", "failed", "artifact_missing"),
        ("cache_name_error", "failed", "failed", "artifact_missing"),
        ("prepare_unknown", "recovery_required", "recovery_required", None),
        ("prepare_failed", "failed", "failed", "artifact_missing"),
        ("prepare_deferred", "recovery_required", "recovery_required", None),
    ],
)
async def test_toolchain_contract_failures_are_terminal_or_retained(
    committed_toolchain_job,
    mutation,
    expected_action,
    expected_state,
    expected_reason,
):
    fixture = committed_toolchain_job
    driver = fixture.driver
    job = await load_job(fixture.job_id)
    snapshot = copy.deepcopy(job.revision_snapshot)
    if mutation == "identity_not_dict":
        snapshot["toolchain_identity"] = "invalid"
        await set_job(fixture.job_id, revision_snapshot=snapshot)
    elif mutation == "identity_without_image":
        snapshot["toolchain_identity"] = {"local_id": "ignored"}
        await set_job(fixture.job_id, revision_snapshot=snapshot)
    elif mutation == "mount_not_string":
        snapshot["toolchain_mounts"] = [7]
        await set_job(fixture.job_id, revision_snapshot=snapshot)
    elif mutation == "manifest_mount_mismatch":

        async def mismatched(image, cache_name, mounts):
            return {"mounts": ["/outside-approved-root"]}

        driver.prepare_immutable_toolchain_volume = mismatched
    elif mutation == "cache_name_error":

        def broken_cache(identity, mounts):
            raise ImmutableToolchainCacheError("toolchain_cache_conflict")

        driver.immutable_toolchain_cache_name = broken_cache
    elif mutation == "prepare_unknown":
        driver.toolchain_error = ImmutableToolchainCacheError(
            "toolchain_cache_unknown", outcome_unknown=True
        )
    elif mutation == "prepare_failed":
        driver.toolchain_error = ImmutableToolchainCacheError("toolchain_cache_mismatch")
    elif mutation == "prepare_deferred":
        driver.toolchain_error = RuntimeError("toolchain daemon unavailable")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)

    assert result.action == expected_action
    updated = await load_job(fixture.job_id)
    assert updated.state == expected_state
    if expected_reason is not None:
        assert updated.reason_code == expected_reason
    assert driver.created == []


@pytest.mark.asyncio
async def test_toolchain_manifest_environment_is_sanitized(committed_toolchain_job):
    fixture = committed_toolchain_job
    driver = fixture.driver

    async def manifest(image, cache_name, mounts):
        return {
            "mounts": list(mounts),
            "env_prepend": {
                "PATH": "/opt/nuke/bin",
                "HOME": "/fixed",
                "JWT_SECRET": "secret",
                "NOT_A_STRING": 5,
            },
            "env": {
                "TOOLCHAIN_ENV": "enabled",
                "PATH_REF": "${PATH}",
                "DATABASE_URL": "postgres://secret",
                "bad-key": "value",
                "NOT_A_STRING": 7,
            },
        }

    async def unavailable(_image):
        raise RuntimeError("image inspect unavailable")

    driver.prepare_immutable_toolchain_volume = manifest
    driver.get_image_env = unavailable

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)

    assert result.action == "running"
    env = driver.created[0]["env"]
    assert env["PATH"] == "/opt/nuke/bin"
    assert env["TOOLCHAIN_ENV"] == "enabled"
    assert env["PATH_REF"] == "/opt/nuke/bin"
    assert "HOME" not in env
    assert "JWT_SECRET" not in env
    assert "DATABASE_URL" not in env
    assert "bad-key" not in env
    assert "NOT_A_STRING" not in env


@pytest.mark.parametrize(
    "create_result,expected_action,expected_state,expected_reason",
    [
        (RuntimeError("create deferred"), "recovery_required", "recovery_required", None),
        (
            ContainerDriverError("Invalid batch job request: argv", status=400),
            "failed",
            "failed",
            "runtime_unverifiable",
        ),
        (
            ContainerDriverError("engine unavailable", status=500),
            "recovery_required",
            "recovery_required",
            None,
        ),
    ],
)
async def test_create_outcomes_never_issue_a_second_create(
    runtime_harness, create_result, expected_action, expected_state, expected_reason
):
    harness, fixture = runtime_harness
    driver = harness.driver
    driver.create_side_effect = create_result

    result = await harness.service.start(fixture.job_id)

    assert result.action == expected_action
    updated = await load_job(fixture.job_id)
    assert updated.state == expected_state
    if expected_reason is not None:
        assert updated.reason_code == expected_reason
    assert driver.started == []


@pytest.mark.asyncio
async def test_create_without_an_identity_requires_recovery(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def empty_identity(**kwargs):
        return ""

    driver.create_batch_container = empty_identity
    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"
    assert driver.started == []


@pytest.mark.asyncio
async def test_persisted_container_identity_failure_retains_recovery(runtime_harness, monkeypatch):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def unavailable(*args, **kwargs):
        raise RuntimeError("journal write deferred")

    monkeypatch.setattr(harness.service, "persist_container_id", unavailable)
    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"
    assert driver.started == []


@pytest.mark.asyncio
async def test_fenced_out_container_identity_is_a_noop(runtime_harness, monkeypatch):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def fenced_out(*args, **kwargs):
        return None

    monkeypatch.setattr(harness.service, "persist_container_id", fenced_out)
    result = await harness.service.start(fixture.job_id)

    assert result.action == "noop"
    assert result.detail == "fenced_out"
    assert driver.started == []


@pytest.mark.asyncio
async def test_cancel_landing_during_create_removes_the_exact_object(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def cancel_while_creating():
        await set_job(
            fixture.job_id,
            state="cancelling",
            stop_requested_at=utc_now(),
        )

    driver.on_create = cancel_while_creating

    result = await harness.service.start(fixture.job_id)

    assert result.action == "cancelled"
    assert driver.created and driver.started == []
    assert driver.deleted[0] == ("created-1", False)
    job = await load_job(fixture.job_id)
    assert job.state == "cancelled"
    assert job.reservation_active is False
    assert (await volume_operation(fixture.job_id)).state == "failed"


@pytest.mark.asyncio
async def test_start_created_contract_rejects_missing_inactive_and_unknown_identity(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        assert (await service.start_created(uuid.uuid4(), "created-1")).detail == "job_not_found"

    await set_job(fixture.job_id, start_requested_at=utc_now())
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        blocked = await BatchJobRuntimeService(db, driver).start_created(
            fixture.job_id, "created-1"
        )
    assert blocked.detail == "not_startable"

    await set_job(fixture.job_id, start_requested_at=None, container_id="created-1")
    driver.add_job_container(
        SimpleNamespace(
            id=fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            container_name=f"nukelab-job-{fixture.job_id}",
        ),
        container_id="created-1",
        status="created",
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        mismatch = await BatchJobRuntimeService(db, driver).start_created(
            fixture.job_id, "different-container"
        )
    assert mismatch.action == "recovery_required"
    assert driver.started == []


@pytest.mark.asyncio
async def test_persist_container_id_rejects_identity_replacement(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)

        missing = await service.persist_container_id(replace(snapshot, job_id=uuid.uuid4()), "a")
        assert missing is None

        first = await service.persist_container_id(snapshot, "container-a")
        assert first is not None and first.container_id == "container-a"
        assert first.heartbeat_at is not None

        conflict = await service.persist_container_id(snapshot, "container-b")
        assert conflict is None

        replaced = await service.persist_container_id(
            snapshot, "container-b", touch_heartbeat=False
        )
        assert replaced is None

        await set_job(fixture.job_id, state="succeeded")
        terminal = await service.persist_container_id(snapshot, "container-c")
        assert terminal is None
    job = await load_job(fixture.job_id)
    assert job.container_id == "container-a"


@pytest.mark.asyncio
async def test_start_timeout_with_absent_runtime_retains_protection(
    runtime_harness,
):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def remove_then_timeout():
        driver.containers.clear()
        driver.names.clear()
        raise TimeoutError()

    driver.start_side_effect = remove_then_timeout
    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_start_304_observes_the_actual_exited_runtime(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def exit_before_304():
        info = driver.containers["created-1"]
        info["State"].update(
            {
                "Status": "exited",
                "Running": False,
                "ExitCode": 0,
                "FinishedAt": iso(utc_now()),
            }
        )
        return ContainerDriverError("not modified", status=304)

    driver.start_side_effect = exit_before_304
    result = await harness.service.start(fixture.job_id)

    assert result.action == "succeeded"
    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.exit_code == 0


@pytest.mark.asyncio
async def test_start_validation_failure_removes_the_created_object(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver
    driver.start_side_effect = ContainerDriverError(
        "Invalid batch job request: forbidden mount", status=400
    )

    result = await harness.service.start(fixture.job_id)

    assert result.action == "failed"
    # The runtime removes the exact created object; terminal cleanup replays it.
    assert driver.deleted == [("created-1", False), ("created-1", False)]
    job = await load_job(fixture.job_id)
    assert job.state == "failed"
    assert job.reason_code == "runtime_unverifiable"
    assert job.reservation_active is False


@pytest.mark.asyncio
async def test_start_404_with_a_running_runtime_is_adopted(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def running_before_404():
        driver.containers["created-1"]["State"].update(
            {"Status": "running", "Running": True, "StartedAt": iso(utc_now())}
        )
        return ContainerDriverError("missing", status=404)

    driver.start_side_effect = running_before_404
    result = await harness.service.start(fixture.job_id)

    assert result.action == "running"
    assert driver.started == []
    assert (await load_job(fixture.job_id)).state == "running"


@pytest.mark.asyncio
async def test_start_404_with_an_exited_runtime_records_the_exit(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def exited_before_404():
        info = driver.containers["created-1"]
        info["State"].update(
            {
                "Status": "exited",
                "Running": False,
                "ExitCode": 0,
                "FinishedAt": iso(utc_now()),
            }
        )
        return ContainerDriverError("missing", status=404)

    driver.start_side_effect = exited_before_404
    result = await harness.service.start(fixture.job_id)

    assert result.action == "succeeded"
    job = await load_job(fixture.job_id)
    assert job.state == "succeeded"
    assert job.exit_code == 0


@pytest.mark.asyncio
async def test_start_unknown_driver_error_uses_running_evidence(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver

    async def running_then_drop():
        driver.containers["created-1"]["State"].update(
            {"Status": "running", "Running": True, "StartedAt": iso(utc_now())}
        )
        raise RuntimeError("transport reset")

    driver.start_side_effect = running_then_drop
    result = await harness.service.start(fixture.job_id)

    assert result.action == "running"
    job = await load_job(fixture.job_id)
    assert job.state == "running"
    assert job.container_id == "created-1"


@pytest.mark.parametrize(
    "delete_error",
    [ContainerDriverError("runtime busy", status=409), RuntimeError("daemon unavailable")],
)
async def test_created_object_removal_failure_retains_recovery(runtime_harness, delete_error):
    harness, fixture = runtime_harness
    driver = harness.driver
    driver.start_side_effect = ContainerDriverError("missing", status=404)
    driver.delete_side_effect = delete_error

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True
    assert driver.started == []


@pytest.mark.asyncio
async def test_unresolved_create_claim_is_never_absence_proof(runtime_harness):
    harness, fixture = runtime_harness
    await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=utc_now(),
        create_requested_at=utc_now(),
    )

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True


@pytest.mark.asyncio
async def test_settled_create_with_ambiguous_executor_stays_retained(runtime_harness):
    harness, fixture = runtime_harness
    await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=utc_now(),
        create_requested_at=utc_now()
        - timedelta(seconds=settings.batch_jobs_stop_timeout_seconds + 5),
        executor_id=None,
    )

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"


@pytest.mark.asyncio
async def test_cancel_removes_a_name_only_created_container(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=utc_now(),
        create_requested_at=utc_now()
        - timedelta(seconds=settings.batch_jobs_stop_timeout_seconds + 5),
        container_id=None,
    )
    driver.add_job_container(editor, container_id="created-only", status="created")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)

    assert result.action == "cancelled"
    # The runtime removes the exact created object; terminal cleanup replays it.
    assert driver.deleted == [("created-only", False), ("created-only", False)]
    job = await load_job(fixture.job_id)
    assert job.container_id == "created-only"
    assert job.state == "cancelled"
    assert job.reservation_active is False


@pytest.mark.asyncio
async def test_cancel_conflicting_identity_retains_recovery(runtime_harness):
    harness, fixture = runtime_harness
    driver = harness.driver
    editor = await set_job(
        fixture.job_id,
        state="running",
        stop_requested_at=utc_now(),
        container_id="paused-runtime",
    )
    driver.add_job_container(editor, container_id="paused-runtime", status="paused")

    result = await harness.service.start(fixture.job_id)

    assert result.action == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"


@pytest.mark.asyncio
async def test_cancel_created_removal_error_retains_recovery(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=utc_now(),
        create_requested_at=utc_now()
        - timedelta(seconds=settings.batch_jobs_stop_timeout_seconds + 5),
        container_id="created-only",
    )
    driver.add_job_container(editor, container_id="created-only", status="created")
    driver.delete_side_effect = RuntimeError("daemon unavailable")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobRuntimeService(db, driver).start(fixture.job_id)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True


async def cancelling_runtime(fixture, driver, **info):
    now = utc_now()
    editor = await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=now,
        container_id="job-container",
        started_at=now - timedelta(minutes=1),
        deadline_at=now + timedelta(minutes=5),
    )
    info.setdefault("status", "running")
    info.setdefault("started_at", now - timedelta(minutes=1))
    driver.add_job_container(editor, container_id="job-container", **info)
    return editor


@pytest.mark.asyncio
async def test_stop_404_after_absent_runtime_retains_protection(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    await cancelling_runtime(fixture, driver)

    async def remove_then_missing(_container_id, timeout=30):
        driver.containers.clear()
        driver.names.clear()
        raise ContainerDriverError("missing", status=404)

    driver.stop_container = remove_then_missing
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.stop_and_finalize(snapshot, "job-container", forced="cancel")

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.asyncio
async def test_successful_stop_with_an_absent_runtime_retains_protection(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    await cancelling_runtime(fixture, driver)

    async def remove(_container_id, timeout=30):
        driver.containers.clear()
        driver.names.clear()

    driver.stop_container = remove
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.stop_and_finalize(snapshot, "job-container", forced="deadline")

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active
    assert (await volume_operation(fixture.job_id)).state == "reserved"


@pytest.mark.parametrize(
    "stop_error",
    [ContainerDriverError("engine unavailable", status=503), RuntimeError("transport reset")],
)
async def test_stop_failure_retains_recovery(committed_admitted_job, stop_error):
    fixture = committed_admitted_job
    driver = fixture.driver
    await cancelling_runtime(fixture, driver)
    driver.stop_side_effect = stop_error

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.stop_and_finalize(snapshot, "job-container", forced="cancel")

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True


@pytest.mark.asyncio
async def test_stop_that_leaves_the_runtime_running_retains_recovery(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    await cancelling_runtime(fixture, driver)

    async def noop(_container_id, timeout=30):
        return None

    driver.stop_container = noop
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.stop_and_finalize(snapshot, "job-container", forced="cancel")

    assert result.action == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"


@pytest.mark.asyncio
async def test_finalize_exit_records_a_missing_container_identity(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="running",
        container_id=None,
        started_at=utc_now() - timedelta(minutes=1),
    )
    driver.add_job_container(
        editor,
        container_id="observed-runtime",
        status="exited",
        exit_code=0,
        started_at=utc_now() - timedelta(minutes=1),
        finished_at=utc_now(),
    )

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        info = await driver.get_container_info("observed-runtime")
        result = await service.finalize_exit(snapshot, info)

    assert result.action == "succeeded"
    job = await load_job(fixture.job_id)
    assert job.container_id == "observed-runtime"
    assert job.state == "succeeded"
    assert job.exit_code == 0


@pytest.mark.asyncio
async def test_finalize_exit_rejects_untrusted_exit_evidence(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="running",
        container_id="job-container",
    )
    driver.add_job_container(editor, container_id="job-container", status="exited", exit_code="7")

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        info = await driver.get_container_info("job-container")
        result = await service.finalize_exit(snapshot, info)

    assert result.action == "recovery_required"
    job = await load_job(fixture.job_id)
    assert job.state == "recovery_required"
    assert job.reservation_active is True


@pytest.mark.asyncio
async def test_persist_running_requires_an_active_fenced_row(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        missing = await service.persist_running(
            replace(snapshot, job_id=uuid.uuid4()),
            {"State": {"Status": "running", "Running": True}},
        )
        assert missing.action == "noop"

    await set_job(fixture.job_id, state="succeeded")
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        terminal = await BatchJobRuntimeService(db, driver).persist_running(
            snapshot,
            {"State": {"Status": "running", "Running": True}},
        )
    assert terminal.action == "noop"


@pytest.mark.asyncio
async def test_persist_running_honours_a_cancel_that_lands_during_the_write(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(
        fixture.job_id,
        state="cancelling",
        stop_requested_at=utc_now(),
        container_id=None,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        result = await service.persist_running(
            snapshot,
            {
                "State": {
                    "Status": "running",
                    "Running": True,
                    "StartedAt": iso(utc_now()),
                }
            },
        )

    assert result.action == "recovery_required"
    assert (await load_job(fixture.job_id)).state == "recovery_required"


@pytest.mark.asyncio
async def test_lookup_container_never_treats_errors_as_absence(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="running",
        container_id="recorded-runtime",
        container_name=f"nukelab-job-{fixture.job_id}",
    )
    driver.add_job_container(editor, container_id="recorded-runtime", status="running")
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)

        async def unavailable(_name):
            raise RuntimeError("name lookup unavailable")

        driver.get_container_by_name = unavailable
        assert (await service.lookup_container(snapshot)).status == "unavailable"

        async def different_name(name):
            return "other-runtime"

        driver.get_container_by_name = different_name
        assert (await service.lookup_container(snapshot)).status == "mismatch"


@pytest.mark.asyncio
async def test_lookup_container_resolves_name_only_identities_strictly(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="running",
        container_id=None,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        assert (await service.lookup_container(snapshot)).status == "missing"

        lookup = driver.get_container_info

        async def unavailable(_name):
            raise RuntimeError("name lookup unavailable")

        driver.get_container_info = unavailable
        assert (await service.lookup_container(snapshot)).status == "unavailable"

        driver.get_container_info = lookup
        container_id = driver.add_job_container(editor, status="running")
        driver.containers[container_id]["Config"]["Labels"]["nukelab.job.fence"] = str(uuid.uuid4())
        assert (await service.lookup_container(snapshot)).status == "mismatch"

        driver.containers[container_id]["Config"]["Labels"]["nukelab.job.fence"] = str(
            editor.fencing_token
        )
        assert (await service.lookup_container(snapshot)).container_id == container_id


@pytest.mark.asyncio
async def test_lookup_container_resolves_a_strictly_inspected_name(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    editor = await set_job(
        fixture.job_id,
        state="running",
        container_id=None,
        container_name=f"nukelab-job-{fixture.job_id}",
    )
    valid = container_info(
        job_id=fixture.job_id,
        fencing_token=fixture.admission.fencing_token,
        container_name=editor.container_name,
        container_id="strict-runtime",
        status="running",
    )

    async def no_name(_name):
        return None

    async def strict(identifier):
        if identifier == editor.container_name:
            return copy.deepcopy(valid)
        raise AssertionError("a strict name inspection should resolve identity directly")

    driver.get_container_by_name = no_name
    driver.get_container_info = strict
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        lookup = await service.lookup_container(snapshot)

    assert lookup.status == "found"
    assert lookup.container_id == "strict-runtime"


@pytest.mark.asyncio
async def test_helper_state_reports_present_absent_and_unknown(committed_admitted_job):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)

        assert await service.helper_state(snapshot) == "absent"

        helper_id = driver.add_prep_helper(
            fixture.job_id, fence=snapshot.fencing_token, volume_name=fixture.volume_name
        )
        assert await service.helper_state(snapshot) == "present"

        async def listed_empty(*args, **kwargs):
            return []

        driver.list_containers = listed_empty
        inspect = driver.get_container_info

        async def unavailable(identifier):
            if identifier == f"nukelab-job-prep-{fixture.job_id}":
                raise RuntimeError("helper unavailable")
            return await inspect(identifier)

        driver.get_container_info = unavailable
        assert await service.helper_state(snapshot) == "unknown"

        async def absent(identifier):
            if identifier == f"nukelab-job-prep-{fixture.job_id}":
                raise ContainerDriverError("missing", status=404)
            return await inspect(identifier)

        driver.get_container_info = absent
        assert await service.helper_state(snapshot) == "absent"

        driver.containers[helper_id]["Config"]["Labels"].pop("nukelab.batch.prep")
        driver.get_container_info = inspect
        assert await service.helper_state(snapshot) == "unknown"

        list_containers = driver.list_containers

        async def listed_unavailable(*args, **kwargs):
            raise RuntimeError("list unavailable")

        driver.list_containers = listed_unavailable
        driver.containers[helper_id]["Config"]["Labels"]["nukelab.batch.prep"] = str(fixture.job_id)
        assert await service.helper_state(snapshot) == "unknown"
        driver.list_containers = list_containers


@pytest.mark.asyncio
async def test_inspect_evidence_distinguishes_unavailable_and_labelled_conflicts(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)

        async def list_unavailable(*args, **kwargs):
            raise RuntimeError("daemon unavailable")

        driver.list_containers = list_unavailable
        evidence = await service.inspect_evidence(snapshot)
        assert evidence.state == "unavailable"

        async def info_unavailable(_identifier):
            raise RuntimeError("daemon unavailable")

        driver.get_container_info = info_unavailable
        helper = driver.add_prep_helper(fixture.job_id)
        driver.containers[helper]["Config"]["Labels"]["nukelab.batch.prep"] = str(fixture.job_id)
        driver.names[f"nukelab-job-prep-{fixture.job_id}"] = helper
        evidence = await service.inspect_evidence(snapshot)
        assert evidence.state == "unavailable"
        assert evidence.helper == "unknown"


@pytest.mark.asyncio
async def test_inspect_evidence_flags_a_labelled_runtime_without_an_identity(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    await set_job(fixture.job_id, container_id=None, container_name=None)
    driver.containers["orphan-runtime"] = container_info(
        job_id=fixture.job_id,
        fencing_token=fixture.admission.fencing_token,
        container_name="unrelated-name",
        container_id="orphan-runtime",
        status="running",
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        evidence = await service.inspect_evidence(snapshot)

    assert evidence.state == "conflict"
    assert evidence.helper == "absent"


@pytest.mark.asyncio
async def test_build_release_proof_rejects_incomplete_runtime_evidence(
    committed_admitted_job,
):
    fixture = committed_admitted_job
    driver = fixture.driver
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)

        assert (
            await service.build_release_proof(
                snapshot,
                kind="no_runtime",
                evidence=RuntimeEvidence("absent", helper="present"),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                snapshot,
                kind="no_runtime",
                evidence=RuntimeEvidence("present", container_id="x", info={}, helper="absent"),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                replace(snapshot, create_requested_at=utc_now()),
                kind="no_runtime",
                evidence=RuntimeEvidence("absent", helper="absent"),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                snapshot,
                kind="removed",
                evidence=RuntimeEvidence("absent", helper="absent"),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                snapshot,
                kind="exited",
                evidence=RuntimeEvidence("absent", helper="absent"),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                replace(snapshot, container_id="recorded"),
                kind="exited",
                evidence=RuntimeEvidence("present", container_id="other", info={}, helper="absent"),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                replace(snapshot, container_id="recorded"),
                kind="exited",
                evidence=RuntimeEvidence(
                    "present",
                    container_id="recorded",
                    info=container_info(
                        job_id=fixture.job_id,
                        fencing_token=fixture.admission.fencing_token,
                        container_id="recorded",
                        status="running",
                    ),
                    helper="absent",
                ),
            )
            is None
        )
        exited_without_evidence = container_info(
            job_id=fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            container_id="recorded",
            status="exited",
            exit_code=None,
        )
        assert (
            await service.build_release_proof(
                replace(snapshot, container_id="recorded"),
                kind="exited",
                evidence=RuntimeEvidence(
                    "present",
                    container_id="recorded",
                    info=exited_without_evidence,
                    helper="absent",
                ),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                replace(snapshot, container_id="recorded"),
                kind="exited",
                exit_code=3,
                evidence=RuntimeEvidence(
                    "present",
                    container_id="recorded",
                    info=container_info(
                        job_id=fixture.job_id,
                        fencing_token=fixture.admission.fencing_token,
                        container_id="recorded",
                        status="exited",
                        exit_code=0,
                        finished_at=utc_now(),
                    ),
                    helper="absent",
                ),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                snapshot,
                kind="absent",
                evidence=RuntimeEvidence("present", container_id="x", info={}, helper="absent"),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                snapshot,
                kind="absent",
                evidence=RuntimeEvidence("absent", helper="absent"),
            )
            is None
        )
        assert (
            await service.build_release_proof(
                replace(snapshot, create_requested_at=utc_now()),
                kind="absent",
                evidence=RuntimeEvidence("absent", helper="absent"),
            )
            is None
        )


@pytest.mark.asyncio
async def test_build_release_proof_marks_an_owned_claim(committed_admitted_job, monkeypatch):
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
    monkeypatch.setattr("app.services.batch_job_runtime.current_executor_id", lambda: executor_id)
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        service = BatchJobRuntimeService(db, driver)
        snapshot = await service_snapshot(service, fixture.job_id)
        proof = await service.build_release_proof(
            snapshot,
            kind="absent",
            evidence=RuntimeEvidence("absent", helper="absent"),
            witness=True,
        )

    assert proof is not None
    assert proof.claim_owned is True
    assert proof.executor_id == executor_id


@pytest.mark.asyncio
async def test_mark_recovery_handoff_failure_still_returns_recovery_result(
    runtime_harness, monkeypatch
):
    harness, fixture = runtime_harness
    snapshot = await harness.service.load(fixture.job_id)

    async def unavailable(*args, **kwargs):
        raise RuntimeError("admission unavailable")

    monkeypatch.setattr(harness.service, "_locked_job", unavailable)
    result = await harness.service.mark_recovery(snapshot, reason="runtime_unverifiable")

    assert result.action == "recovery_required"
    assert result.detail == "runtime_unverifiable"


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds_old", [1, 3600])
async def test_monitor_and_admin_retain_unresolved_daemon_create(runtime_harness, seconds_old):
    harness, fixture = runtime_harness
    observed = asyncio.Event()
    allow_create = asyncio.Event()
    executor = uuid.uuid4()
    await register_worker(executor, state="stopped", heartbeat_at=utc_now())
    job = await set_job(
        fixture.job_id,
        state="recovery_required",
        prepare_requested_at=utc_now() - timedelta(seconds=seconds_old + 1),
        prepared_at=utc_now() - timedelta(seconds=seconds_old + 1),
        create_requested_at=utc_now() - timedelta(seconds=seconds_old),
        executor_id=executor,
    )

    async def delayed_create():
        observed.set()
        await allow_create.wait()
        harness.driver.add_job_container(job, status="created")

    daemon = asyncio.create_task(delayed_create())
    try:
        await observed.wait()
        admin = BatchJobReconciliationService(harness.db, harness.driver)
        decision = await admin.inspect(job.id)
        assert decision.release_proof is None
        monitor = BatchJobMonitorService(harness.db, harness.driver)
        result = await monitor.observe_job(job.id, allow_recovery=True)
        assert result.action == "retained"
        assert (await load_job(job.id)).reservation_active
        assert (await volume_operation(job.id)).state == "reserved"
    finally:
        allow_create.set()
        await daemon


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["created", "running", "exited"])
@pytest.mark.parametrize("matches", [True, False])
async def test_recover_preparation_helper_before_releasing_job(runtime_harness, status, matches):
    harness, fixture = runtime_harness
    executor = uuid.uuid4()
    await register_worker(executor, state="stopped", heartbeat_at=utc_now())
    job = await set_job(
        fixture.job_id,
        state="recovery_required",
        prepare_requested_at=utc_now(),
        executor_id=executor,
    )
    helper = harness.driver.add_prep_helper(
        job.id,
        status=status,
        fence=job.fencing_token,
        volume_name=fixture.volume_name if matches else "other-volume",
    )

    monitor = BatchJobMonitorService(harness.db, harness.driver)
    result = await monitor.observe_job(job.id, allow_recovery=True)
    current = await load_job(job.id)
    if matches:
        assert result.action == "failed"
        assert harness.driver.deleted == [(helper, False)]
        assert bool(harness.driver.stopped) == (status == "running")
        assert current.prepared_at is not None
        assert current.reservation_active is False
        assert (await volume_operation(job.id)).state == "failed"
    else:
        assert result.action == "recovery_required"
        assert harness.driver.deleted == []
        assert harness.driver.stopped == []
        assert current.prepared_at is None
        assert current.reservation_active


@pytest.mark.asyncio
async def test_healthy_poll_uses_one_daemon_inspect(runtime_harness, monkeypatch):
    harness, fixture = runtime_harness
    result = await harness.service.start(fixture.job_id)
    assert result.action == "running"
    original = harness.driver.get_container_info
    seen = []

    async def count_calls(identifier):
        seen.append(identifier)
        return await original(identifier)

    monkeypatch.setattr(harness.driver, "get_container_info", count_calls)
    monitor = BatchJobMonitorService(harness.db, harness.driver)
    result = await monitor.observe_job(fixture.job_id)
    assert result.action == "running"
    assert seen == [result.container_id]


@pytest.mark.asyncio
async def test_orphan_helper_removal_conflict_preserves_the_guard_until_retry(runtime_harness):
    harness, fixture = runtime_harness
    executor = uuid.uuid4()
    await register_worker(executor, state="stopped")
    job = await set_job(
        fixture.job_id,
        state="recovery_required",
        prepare_requested_at=utc_now(),
        executor_id=executor,
    )
    helper = harness.driver.add_prep_helper(
        job.id, fence=job.fencing_token, volume_name=fixture.volume_name
    )
    harness.driver.delete_side_effect = ContainerDriverError("helper busy", status=409)
    monitor = BatchJobMonitorService(harness.db, harness.driver)

    retained = await monitor.observe_job(job.id, allow_recovery=True)

    assert retained.action == "recovery_required"
    assert helper in harness.driver.containers
    assert (await load_job(job.id)).reservation_active
    assert (await volume_operation(job.id)).state == "reserved"

    harness.driver.delete_side_effect = None
    proved = await monitor.observe_job(job.id, allow_recovery=True)
    replay = await monitor.observe_job(job.id, allow_recovery=True)

    assert proved.action == "failed"
    assert replay.action == "noop"
    assert helper not in harness.driver.containers
    assert (await load_job(job.id)).reservation_active is False
    assert (await volume_operation(job.id)).state == "failed"


@pytest.mark.parametrize(
    ("exit_code", "seconds_after_start", "oom", "expected"),
    [
        (0, 1, False, ("succeeded", None)),
        (124, 1, False, ("failed", "nonzero_exit")),
        (137, 1, False, ("failed", "nonzero_exit")),
        (124, 6, False, ("failed", "runtime_unverifiable")),
        (137, 6, False, ("failed", "runtime_unverifiable")),
        (137, 6, True, ("failed", "oom_killed")),
    ],
)
def test_watchdog_outcome_with_controller_unavailable(
    exit_code, seconds_after_start, oom, expected
):
    now = utc_now()
    snapshot = SimpleNamespace(
        started_at=now,
        deadline_at=now + timedelta(seconds=5),
        max_runtime_seconds=5,
    )
    info = {
        "State": {
            "ExitCode": exit_code,
            "OOMKilled": oom,
            "StartedAt": iso(now),
            "FinishedAt": iso(now + timedelta(seconds=seconds_after_start)),
        }
    }
    state, _outcome, reason, *_times = classify_exit(snapshot, info, forced=None)
    assert (state, reason) == expected
