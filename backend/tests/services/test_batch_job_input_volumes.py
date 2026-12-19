# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Multi-volume batch jobs: read-only inputs beside the single /work output."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError
from sqlalchemy import func, select

from app.config import settings
from app.container.driver import ContainerDriverError
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.models.job_schedule import JobSchedule
from app.models.shared_workspace import SharedWorkspace, WorkspaceMember
from app.models.user import User
from app.models.volume import Volume
from app.models.volume_operation import VolumeOperation
from app.models.workspace_volume import WorkspaceVolume
from app.schemas.batch_job import (
    BatchJobCloneRequest,
    BatchJobSubmitRequest,
    BatchJobSweepRequest,
    JobScheduleCreateRequest,
)
from app.services.batch_job_admission_service import BatchJobAdmissionService
from app.services.batch_job_finalizer import BatchJobFinalizer
from app.services.batch_job_service import BatchJobService, JobError
from app.services.job_schedule_service import JobScheduleService
from tests.services.test_batch_job_admission import (
    _make_resources as make_admission_resources,
)
from tests.services.test_batch_job_admission import admission_driver
from tests.services.test_batch_job_service import make_resources, submit_request


@pytest.fixture(autouse=True)
def input_volume_settings(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_max_active_per_owner", 10)
    monkeypatch.setattr(settings, "batch_jobs_max_active_fleet", 10)


async def make_volume(
    db, owner, *, visibility="private", status="active", display_name="input-data"
):
    volume = Volume(
        name=f"input-vol-{uuid.uuid4().hex[:12]}",
        display_name=display_name,
        owner_id=owner.id,
        visibility=visibility,
        status=status,
        max_size_bytes=1024**3,
    )
    db.add(volume)
    await db.flush()
    return volume


async def make_plain_user(db, marker):
    user = User(
        username=f"input-{marker}-{uuid.uuid4().hex[:8]}",
        email=f"input-{marker}-{uuid.uuid4().hex[:8]}@example.test",
        password_hash="unused",
        role="user",
        is_active=True,
        is_verified=True,
        nuke_balance=100,
    )
    db.add(user)
    await db.flush()
    return user


async def share_to_workspace(
    db, *, volume, owner, member, member_role="read_only", volume_role="read_write"
):
    workspace = SharedWorkspace(name=f"shared-{uuid.uuid4().hex[:8]}", owner_id=owner.id)
    db.add(workspace)
    await db.flush()
    db.add(
        WorkspaceMember(
            workspace_id=workspace.id,
            user_id=member.id,
            role=member_role,
        )
    )
    db.add(
        WorkspaceVolume(
            workspace_id=workspace.id,
            volume_id=volume.id,
            role=volume_role,
            added_by=owner.id,
        )
    )
    await db.flush()
    return workspace


def input_request(volume, *, mount_path="inputs/dataset"):
    return {"volume_id": volume.id, "mount_path": mount_path}


# ── Schema and submission validation ────────────────────────────────────────


@pytest.mark.parametrize(
    "mount_path",
    [
        "dataset",
        "/inputs/dataset",
        "inputs/",
        "inputs/Dataset",
        "inputs/data set",
        "inputs/../secret",
        "inputs/a/b",
        "work/output",
        "",
    ],
)
def test_mount_path_must_be_one_inputs_slug(mount_path):
    with pytest.raises(ValidationError):
        BatchJobSubmitRequest(
            name="bad path",
            revision_id=uuid.uuid4(),
            plan_id=uuid.uuid4(),
            volume_id=uuid.uuid4(),
            argv=["python"],
            input_volumes=[{"volume_id": uuid.uuid4(), "mount_path": mount_path}],
        )


def test_more_than_four_input_volumes_are_rejected_by_the_schema():
    with pytest.raises(ValidationError):
        BatchJobSubmitRequest(
            name="too many",
            revision_id=uuid.uuid4(),
            plan_id=uuid.uuid4(),
            volume_id=uuid.uuid4(),
            argv=["python"],
            input_volumes=[
                {"volume_id": uuid.uuid4(), "mount_path": f"inputs/input-{index}"}
                for index in range(5)
            ],
        )


@pytest.mark.asyncio
async def test_submit_rejects_duplicate_mount_paths(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    first = await make_volume(db_session, test_user)
    second = await make_volume(db_session, test_user)
    await db_session.commit()
    request = submit_request(
        revision,
        plan,
        volume,
        input_volumes=[input_request(first), input_request(second)],
    )
    with pytest.raises(JobError) as exc_info:
        await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)
    assert exc_info.value.code == "invalid_request"
    assert exc_info.value.field == "input_volumes"


@pytest.mark.asyncio
async def test_submit_rejects_the_same_volume_twice(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    first = await make_volume(db_session, test_user)
    await db_session.commit()
    request = submit_request(
        revision,
        plan,
        volume,
        input_volumes=[
            input_request(first, mount_path="inputs/one"),
            input_request(first, mount_path="inputs/two"),
        ],
    )
    with pytest.raises(JobError) as exc_info:
        await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)
    assert exc_info.value.code == "invalid_request"
    assert exc_info.value.field == "input_volumes"


@pytest.mark.asyncio
async def test_submit_rejects_the_output_volume_as_an_input(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    request = submit_request(
        revision,
        plan,
        volume,
        input_volumes=[input_request(volume)],
    )
    with pytest.raises(JobError) as exc_info:
        await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)
    assert exc_info.value.code == "invalid_request"
    assert exc_info.value.field == "input_volumes"


@pytest.mark.asyncio
async def test_submit_freezes_owned_private_input_and_shows_it_on_detail(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    source = await make_volume(db_session, test_user)
    await db_session.commit()
    request = submit_request(revision, plan, volume, input_volumes=[input_request(source)])

    detail = await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)

    assert detail.volume.id == volume.id
    assert len(detail.input_volumes) == 1
    frozen = detail.input_volumes[0]
    assert frozen.volume_id == source.id
    assert frozen.mount_path == "inputs/dataset"
    assert frozen.display_name == "input-data"
    assert frozen.visibility == "private"
    assert frozen.available is True
    job = await db_session.get(BatchJob, detail.id, populate_existing=True)
    assert job.input_volumes[0]["volume_id"] == str(source.id)
    assert job.input_volumes[0]["access"] == "owner_private"
    assert job.input_volumes[0]["name"] == source.name


# ── Authorization: owner-private and workspace-readable inputs ──────────────


@pytest.mark.asyncio
async def test_workspace_read_only_member_may_mount_a_shared_input(
    db_session, test_user, admin_user
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    shared = await make_volume(db_session, admin_user, visibility="workspace")
    await share_to_workspace(
        db_session,
        volume=shared,
        owner=admin_user,
        member=test_user,
        member_role="read_only",
        volume_role="read_write",
    )
    await db_session.commit()
    request = submit_request(revision, plan, volume, input_volumes=[input_request(shared)])

    detail = await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)

    assert detail.input_volumes[0].volume_id == shared.id
    assert detail.input_volumes[0].visibility == "workspace"
    assert detail.input_volumes[0].available is True
    job = await db_session.get(BatchJob, detail.id, populate_existing=True)
    assert job.input_volumes[0]["access"] == "workspace"


@pytest.mark.asyncio
async def test_non_member_is_denied_a_foreign_input(db_session, admin_user):
    actor = await make_plain_user(db_session, "outsider")
    _, revision, plan, volume = await make_resources(db_session, actor)
    foreign = await make_volume(db_session, admin_user)
    await db_session.commit()
    request = submit_request(revision, plan, volume, input_volumes=[input_request(foreign)])

    with pytest.raises(JobError) as exc_info:
        await BatchJobService(db_session).submit(actor, uuid.uuid4().hex, request)
    assert exc_info.value.code == "volume_unavailable"
    assert exc_info.value.status_code == 422
    assert exc_info.value.field == "input_volumes"


@pytest.mark.asyncio
async def test_public_volume_alone_is_not_a_job_input(db_session, admin_user):
    actor = await make_plain_user(db_session, "public")
    _, revision, plan, volume = await make_resources(db_session, actor)
    public = await make_volume(db_session, admin_user, visibility="public")
    await db_session.commit()
    request = submit_request(revision, plan, volume, input_volumes=[input_request(public)])

    with pytest.raises(JobError) as exc_info:
        await BatchJobService(db_session).submit(actor, uuid.uuid4().hex, request)
    assert exc_info.value.code == "volume_unavailable"


# ── Clone and sweep carry the same mounts ───────────────────────────────────


@pytest.mark.asyncio
async def test_clone_carries_input_volumes(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    source = await make_volume(db_session, test_user)
    await db_session.commit()
    service = BatchJobService(db_session)
    original = await service.submit(
        test_user,
        uuid.uuid4().hex,
        submit_request(revision, plan, volume, input_volumes=[input_request(source)]),
    )

    cloned = await service.clone(
        test_user,
        original.id,
        BatchJobCloneRequest(),
        idempotency_key=uuid.uuid4().hex,
    )

    assert cloned.id != original.id
    assert [(entry.volume_id, entry.mount_path) for entry in cloned.input_volumes] == [
        (source.id, "inputs/dataset")
    ]


@pytest.mark.asyncio
async def test_sweep_members_share_the_same_input_volumes(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    source = await make_volume(db_session, test_user)
    await db_session.commit()
    group = await BatchJobService(db_session).submit_sweep(
        test_user,
        uuid.uuid4().hex,
        BatchJobSweepRequest(
            revision_id=revision.id,
            plan_id=plan.id,
            volume_id=volume.id,
            parameters=[["python", "a.py"], ["python", "b.py"]],
            input_volumes=[input_request(source)],
        ),
    )
    assert group.total == 2
    service = BatchJobService(db_session)
    for child in group.children:
        detail = await service.get(test_user, child.id)
        assert [(entry.volume_id, entry.mount_path) for entry in detail.input_volumes] == [
            (source.id, "inputs/dataset")
        ]


# ── Admission: all-or-nothing guards, revocation, terminal release ──────────


async def submit_admission_job(db, user):
    resources = await make_admission_resources(db, user)
    source = Volume(
        name=f"admission-input-{uuid.uuid4().hex[:12]}",
        display_name="Admission input",
        owner_id=user.id,
        visibility="private",
        max_size_bytes=1024**3,
        status="active",
    )
    db.add(source)
    await db.flush()
    request = BatchJobSubmitRequest(
        name="Multi-volume admission job",
        revision_id=resources.revision.id,
        plan_id=resources.plan.id,
        volume_id=resources.volume.id,
        argv=["python", "-c", "print('ok')"],
        max_runtime_seconds=600,
        input_volumes=[input_request(source)],
    )
    detail = await BatchJobService(db).submit(user, uuid.uuid4().hex, request)
    await db.commit()
    return SimpleNamespace(detail=detail, resources=resources, source=source)


@pytest.mark.asyncio
async def test_admission_guards_every_mounted_volume_and_terminal_releases_all(
    db_session, test_user
):
    fixture = await submit_admission_job(db_session, test_user)
    driver = admission_driver()
    admission = await BatchJobAdmissionService(db_session, driver).admit(
        fixture.detail.id, executor_id=uuid.uuid4()
    )
    assert admission is not None
    assert admission.input_volumes[0]["target"] == "/inputs/dataset"
    assert admission.input_volumes[0]["volume_name"] == fixture.source.name

    guards = (
        await db_session.scalars(
            select(VolumeOperation).where(VolumeOperation.operation_id == fixture.detail.id)
        )
    ).all()
    assert {row.volume_id for row in guards} == {fixture.resources.volume.id, fixture.source.id}
    assert all(row.kind == "job_writer" and row.state == "reserved" for row in guards)

    job = await db_session.get(BatchJob, fixture.detail.id, populate_existing=True)
    output_volume_id = fixture.resources.volume.id
    source_volume_id = fixture.source.id
    fencing_token = job.fencing_token
    assert job.input_volumes[0]["guard_fencing_token"] == str(
        next(row.fencing_token for row in guards if row.volume_id == fixture.source.id)
    )

    fake_driver = SimpleNamespace(
        get_container_by_name=AsyncMock(return_value=None),
        get_container_info=AsyncMock(side_effect=ContainerDriverError("not found", status=404)),
        delete_container=AsyncMock(),
        list_containers=AsyncMock(return_value=[]),
    )
    result = await BatchJobFinalizer(db_session, fake_driver).finalize(
        fixture.detail.id,
        fencing_token=fencing_token,
        state="succeeded",
        outcome_code="succeeded",
        executor_terminated=True,
    )
    assert result.error is None
    assert result.applied is True
    released = (
        await db_session.scalars(
            select(VolumeOperation).where(VolumeOperation.operation_id == fixture.detail.id)
        )
    ).all()
    assert {row.volume_id for row in released} == {output_volume_id, source_volume_id}
    assert all(row.state == "succeeded" for row in released)


@pytest.mark.asyncio
async def test_busy_input_leaves_the_job_queued_with_no_guard_leaked(db_session, test_user):
    fixture = await submit_admission_job(db_session, test_user)
    db_session.add(
        VolumeOperation(
            operation_id=uuid.uuid4(),
            volume_id=fixture.source.id,
            owner_id=test_user.id,
            kind="writer",
            state="reserved",
            fencing_token=uuid.uuid4(),
        )
    )
    await db_session.commit()

    admission = await BatchJobAdmissionService(db_session, admission_driver()).admit(
        fixture.detail.id, executor_id=uuid.uuid4()
    )

    assert admission is None
    job = await db_session.get(BatchJob, fixture.detail.id, populate_existing=True)
    assert job.state == "queued"
    assert job.reason_code == "volume_busy"
    leaked = await db_session.scalar(
        select(func.count())
        .select_from(VolumeOperation)
        .where(VolumeOperation.operation_id == fixture.detail.id)
    )
    assert leaked == 0


@pytest.mark.asyncio
async def test_revoked_workspace_input_fails_admission_with_volume_unavailable(
    db_session, test_user, admin_user
):
    resources = await make_admission_resources(db_session, test_user)
    shared = Volume(
        name=f"admission-shared-{uuid.uuid4().hex[:12]}",
        display_name="Shared admission input",
        owner_id=admin_user.id,
        visibility="workspace",
        max_size_bytes=1024**3,
        status="active",
    )
    db_session.add(shared)
    await db_session.flush()
    workspace = await share_to_workspace(
        db_session, volume=shared, owner=admin_user, member=test_user
    )
    request = BatchJobSubmitRequest(
        name="Shared input admission job",
        revision_id=resources.revision.id,
        plan_id=resources.plan.id,
        volume_id=resources.volume.id,
        argv=["python", "-c", "print('ok')"],
        max_runtime_seconds=600,
        input_volumes=[input_request(shared)],
    )
    detail = await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)
    await db_session.commit()

    member = await db_session.scalar(
        select(WorkspaceMember).where(WorkspaceMember.workspace_id == workspace.id)
    )
    await db_session.delete(member)
    await db_session.commit()

    admission = await BatchJobAdmissionService(db_session, admission_driver()).admit(
        detail.id, executor_id=uuid.uuid4()
    )
    assert admission is None
    job = await db_session.get(BatchJob, detail.id, populate_existing=True)
    assert job.state == "failed"
    assert job.reason_code == "volume_unavailable"
    guards = await db_session.scalar(
        select(func.count())
        .select_from(VolumeOperation)
        .where(VolumeOperation.operation_id == detail.id)
    )
    assert guards == 0


@pytest.mark.asyncio
async def test_job_schedule_freezes_and_fires_input_volumes(db_session, test_user):
    resources = await make_admission_resources(db_session, test_user)
    source = await make_volume(db_session, test_user)
    await db_session.commit()
    service = JobScheduleService(db_session)
    schedule = await service.create_schedule(
        test_user,
        JobScheduleCreateRequest(
            name="Nightly multivol",
            cron_expression="0 3 * * *",
            timezone="UTC",
            revision_id=resources.revision.id,
            plan_id=resources.plan.id,
            volume_id=resources.volume.id,
            argv=["python", "/work/check.py"],
            max_runtime_seconds=600,
            input_volumes=[input_request(source)],
        ),
    )
    assert schedule.to_dict()["input_volumes"] == [
        {"volume_id": str(source.id), "mount_path": "inputs/dataset"}
    ]
    schedule.next_run_at = utc_now()
    await db_session.commit()

    result = await service.execute_schedule(schedule)

    assert result["success"] is True
    job = await db_session.get(BatchJob, uuid.UUID(result["job_id"]), populate_existing=True)
    assert [(entry["volume_id"], entry["mount_path"]) for entry in job.input_volumes] == [
        (str(source.id), "inputs/dataset")
    ]
    stored = await db_session.get(JobSchedule, schedule.id, populate_existing=True)
    assert stored is not None


# -- parse_input_volumes / frozen_input_volumes pure-function contracts --------


class TestParseInputVolumes:
    def test_none_and_empty_parse_to_empty(self):
        from app.services.job_input_volumes import parse_input_volumes

        assert parse_input_volumes(None) == []
        assert parse_input_volumes([]) == []

    def test_mount_target_prefixes_slash(self):
        from app.services.job_input_volumes import input_mount_target

        assert input_mount_target("inputs/data") == "/inputs/data"

    def test_non_list_rejected(self):
        from app.services.job_input_volumes import parse_input_volumes

        with pytest.raises(ValueError, match="must be a list"):
            parse_input_volumes({"volume_id": str(uuid.uuid4()), "mount_path": "inputs/x"})

    def test_too_many_rejected(self):
        from app.services.job_input_volumes import MAX_INPUT_VOLUMES, parse_input_volumes

        entries = [
            {"volume_id": str(uuid.uuid4()), "mount_path": f"inputs/v{i}"}
            for i in range(MAX_INPUT_VOLUMES + 1)
        ]
        with pytest.raises(ValueError, match="too many input volumes"):
            parse_input_volumes(entries)

    def test_invalid_uuid_string_rejected(self):
        from app.services.job_input_volumes import parse_input_volumes

        with pytest.raises(ValueError, match="invalid input volume id"):
            parse_input_volumes([{"volume_id": "not-a-uuid", "mount_path": "inputs/x"}])

    def test_non_uuid_volume_id_rejected(self):
        from app.services.job_input_volumes import parse_input_volumes

        with pytest.raises(ValueError, match="invalid input volume id"):
            parse_input_volumes([{"volume_id": 12345, "mount_path": "inputs/x"}])
        with pytest.raises(ValueError, match="invalid input volume id"):
            parse_input_volumes([{"mount_path": "inputs/x"}])

    @pytest.mark.parametrize(
        "mount_path",
        [
            "/inputs/x",
            "inputs/",
            "inputs/-bad",
            "inputs/UPPER",
            "inputs/a/b",
            "other/x",
            "",
            None,
            42,
        ],
    )
    def test_invalid_mount_paths_rejected(self, mount_path):
        from app.services.job_input_volumes import parse_input_volumes

        with pytest.raises(ValueError, match="invalid input mount path"):
            parse_input_volumes([{"volume_id": str(uuid.uuid4()), "mount_path": mount_path}])

    def test_string_uuid_and_object_entries_normalize(self):
        from app.services.job_input_volumes import parse_input_volumes

        first, second = uuid.uuid4(), uuid.uuid4()
        parsed = parse_input_volumes(
            [
                {"volume_id": str(first), "mount_path": "inputs/one"},
                SimpleNamespace(volume_id=second, mount_path="inputs/two"),
            ]
        )
        assert parsed == [
            {"volume_id": first, "mount_path": "inputs/one"},
            {"volume_id": second, "mount_path": "inputs/two"},
        ]

    def test_frozen_returns_empty_for_malformed_rows(self):
        from app.services.job_input_volumes import frozen_input_volumes

        assert frozen_input_volumes("garbage") == []
        assert frozen_input_volumes([{"volume_id": "bad", "mount_path": "inputs/x"}]) == []
        good = frozen_input_volumes([{"volume_id": str(uuid.uuid4()), "mount_path": "inputs/ok"}])
        assert len(good) == 1 and good[0]["mount_path"] == "inputs/ok"
        # Output-volume collision in a frozen row also collapses to [] here;
        # admission revalidation (parse_input_volumes) is what fails the job.
        output_id = uuid.uuid4()
        assert (
            frozen_input_volumes(
                [{"volume_id": str(output_id), "mount_path": "inputs/x"}],
                output_volume_id=output_id,
            )
            == []
        )
