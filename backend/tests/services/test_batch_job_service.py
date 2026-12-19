# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Batch job submission, idempotency, limits, listing and log contracts."""

import asyncio
import json
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.db.base import Base
from app.models.batch_job import BatchJob, BatchJobLog
from app.models.batch_job_template import BatchJobTemplate
from app.models.credit_hold import CreditHold
from app.models.environment_revision import EnvironmentRevision
from app.models.environment_template import EnvironmentTemplate
from app.models.server_plan import ServerPlan
from app.models.user import User
from app.models.volume import Volume
from app.schemas.batch_job import BatchJobSubmitRequest
from app.services.batch_job_service import BatchJobService, JobError
from app.services.credit_hold_service import HELD
from tests.conftest import test_engine

IMAGE_REFERENCE = "registry.example.test/pilot@sha256:" + "b" * 64


async def make_environment(
    db,
    *,
    name="Batch env",
    is_public=True,
    is_active=True,
    revoked=False,
    with_environment_variables=True,
):
    template = EnvironmentTemplate(
        name=f"{name} {uuid.uuid4().hex[:8]}",
        slug=f"batch-env-{uuid.uuid4().hex[:8]}",
        image="registry.example.test/pilot:1",
        is_public=is_public,
        is_active=is_active,
    )
    db.add(template)
    await db.flush()
    configuration = {"image": template.image}
    if with_environment_variables:
        configuration["environment_variables"] = {"PILOT_TOKEN": "must-not-leak"}
    revision = EnvironmentRevision(
        template_id=template.id,
        fingerprint=uuid.uuid4().hex * 2,
        template_fingerprint=uuid.uuid4().hex * 2,
        portable_fingerprint=None,
        configuration=configuration,
        runtime_identity={
            "requested_reference": template.image,
            "local_id": "sha256:" + "a" * 64,
            "repository_digests": [],
            "os": "linux",
            "architecture": "amd64",
            "registry_verified": True,
            "verified_reference": IMAGE_REFERENCE,
        },
        revoked=revoked,
    )
    db.add(revision)
    await db.flush()
    return template, revision


async def make_plan(db, *, cost_per_hour=0, gpu_limit=0, is_public=True, visible_to_roles=None):
    plan = ServerPlan(
        name=f"Batch plan {uuid.uuid4().hex[:8]}",
        slug=f"batch-plan-{uuid.uuid4().hex[:8]}",
        cpu_limit=1.5,
        memory_limit="2g",
        disk_limit="10g",
        gpu_limit=gpu_limit,
        cost_per_hour=cost_per_hour,
        allow_batch_jobs=True,
        is_active=True,
        is_public=is_public,
        visible_to_roles=["user"] if visible_to_roles is None else visible_to_roles,
    )
    db.add(plan)
    await db.flush()
    return plan


async def make_volume(db, owner, *, status="active", visibility="private"):
    volume = Volume(
        name=f"batch-vol-{uuid.uuid4().hex[:8]}",
        display_name="pilot-data",
        owner_id=owner.id,
        visibility=visibility,
        status=status,
    )
    db.add(volume)
    await db.flush()
    return volume


async def make_resources(db, user, **plan_kwargs):
    template, revision = await make_environment(db)
    plan = await make_plan(db, **plan_kwargs)
    volume = await make_volume(db, user)
    return template, revision, plan, volume


def submit_request(revision, plan, volume, **overrides):
    payload = {
        "name": "Checksum run",
        "revision_id": revision.id,
        "plan_id": plan.id,
        "volume_id": volume.id,
        "argv": ["python", "/work/input.py"],
        "max_runtime_seconds": 600,
    }
    payload.update(overrides)
    return BatchJobSubmitRequest(**payload)


def stored_job(
    owner,
    revision,
    plan,
    volume,
    *,
    created_at,
    state="queued",
    name="Stored job",
    reason_code="waiting_capacity",
    outcome_code=None,
    **overrides,
):
    revision_snapshot = {
        "revision_id": str(revision.id),
        "environment_id": str(revision.template_id),
        "environment_name": "Stored environment",
        "display_label": "Stored environment — approved 2026-11-20",
        "fingerprint": revision.fingerprint,
        "portable_fingerprint": None,
        "image_reference": IMAGE_REFERENCE,
        "configuration": {},
        "runtime_identity": {},
    }
    plan_snapshot = {
        "id": str(plan.id),
        "name": plan.name,
        "cpu": plan.cpu_limit,
        "memory_mib": 2048,
        "disk_mib": 10240,
        "gpu_count": plan.gpu_limit or 0,
        "cost_per_hour": plan.cost_per_hour or 0,
    }
    volume_snapshot = {
        "id": str(volume.id),
        "display_name": volume.display_name,
        "visibility": volume.visibility,
    }
    job = BatchJob(
        user_id=owner.id,
        name=name,
        idempotency_key_hash=uuid.uuid4().hex * 2,
        request_fingerprint=uuid.uuid4().hex * 2,
        revision_id=revision.id,
        plan_id=plan.id,
        volume_id=volume.id,
        argv=["echo", "stored"],
        max_runtime_seconds=1800,
        state=state,
        reason_code=reason_code,
        state_changed_at=created_at,
        queue_expires_at=created_at + timedelta(days=1),
        revision_snapshot=revision_snapshot,
        plan_snapshot=plan_snapshot,
        volume_snapshot=volume_snapshot,
        billing_mode="zero_cost",
        charged_credits=0,
        outcome_code=outcome_code,
        fencing_token=uuid.uuid4(),
        created_at=created_at,
        updated_at=created_at,
        **overrides,
    )
    return job


@pytest.fixture
def enabled_jobs(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    return settings


@pytest.mark.asyncio
async def test_capabilities_reflect_flag_permission_and_limits(db_session, test_user, monkeypatch):
    service = BatchJobService(db_session)
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", False)
    disabled = await service.capabilities(test_user)
    assert disabled.enabled is True
    assert disabled.can_submit is False
    assert disabled.reason_code == "feature_disabled"
    assert disabled.billing_mode == "zero_cost"
    assert disabled.limits.max_active_jobs == 1
    assert disabled.limits.max_queued_jobs == 3
    assert disabled.limits.max_runtime_seconds == 7200

    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    enabled = await service.capabilities(test_user)
    assert enabled.enabled is True
    assert enabled.can_submit is True
    assert enabled.reason_code is None
    assert enabled.billing_mode == "paid"

    test_user.is_active = False
    inactive = await service.capabilities(test_user)
    assert inactive.enabled is False
    assert inactive.can_submit is False
    assert inactive.reason_code == "permission_denied"


@pytest.mark.asyncio
async def test_feature_disabled_keeps_owner_history_readable(db_session, test_user, monkeypatch):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    job = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=utc_now(),
        state="succeeded",
        reason_code=None,
        outcome_code="succeeded",
        name="Readable history",
    )
    db_session.add(job)
    await db_session.commit()
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", False)
    service = BatchJobService(db_session)

    listed = await service.list(test_user)
    assert [item.id for item in listed.items] == [job.id]
    detail = await service.get(test_user, job.id)
    assert detail.id == job.id
    assert detail.state == "succeeded"


@pytest.mark.asyncio
async def test_capabilities_deny_missing_write_permission(db_session, test_user, monkeypatch):
    from app.core.permissions import Permission
    from app.core.roles import ROLE_PERMISSIONS, _rebuild_expansion_cache

    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    ROLE_PERMISSIONS["user"] = [
        permission
        for permission in ROLE_PERMISSIONS["user"]
        if permission != Permission.JOBS_WRITE_OWN
    ]
    _rebuild_expansion_cache()
    capabilities = await BatchJobService(db_session).capabilities(test_user)
    assert capabilities.enabled is True
    assert capabilities.can_submit is False
    assert capabilities.reason_code == "permission_denied"


@pytest.mark.asyncio
async def test_eligible_revisions_filters_private_inactive_and_revoked(db_session, test_user):
    public_template, public_revision = await make_environment(db_session)
    await make_environment(db_session, name="Private env", is_public=False)
    await make_environment(db_session, name="Inactive env", is_active=False)
    await make_environment(db_session, name="Revoked env", revoked=True)

    result = await BatchJobService(db_session).eligible_revisions(test_user)
    assert [item.revision_id for item in result.items] == [public_revision.id]
    item = result.items[0]
    assert item.environment_id == public_template.id
    assert item.environment_name == public_template.name
    assert item.fingerprint == public_revision.fingerprint
    assert item.portable_fingerprint is None
    assert item.image_reference == IMAGE_REFERENCE
    assert item.supports_jobs is True
    assert item.reason_code is None
    serialized = json.dumps(item.model_dump(mode="json"))
    assert "PILOT_TOKEN" not in serialized
    assert "environment_variables" not in serialized


@pytest.mark.asyncio
async def test_eligible_revisions_opens_private_templates_for_admins(db_session, admin_user):
    private_template, private_revision = await make_environment(
        db_session, name="Admin-only env", is_public=False
    )
    result = await BatchJobService(db_session).eligible_revisions(admin_user)
    assert private_revision.id in {item.revision_id for item in result.items}
    assert private_template.id in {item.environment_id for item in result.items}


@pytest.mark.asyncio
async def test_submit_persists_intent_snapshots_and_sanitized_detail(
    db_session, test_user, enabled_jobs
):
    template, revision, plan, volume = await make_resources(db_session, test_user)
    service = BatchJobService(db_session)
    detail = await service.submit(
        test_user,
        "submit-key-1",
        submit_request(revision, plan, volume),
    )

    assert detail.replayed is False
    assert detail.state == "queued"
    assert detail.reason_code == "waiting_capacity"
    assert detail.reason_message == "Waiting for capacity."
    assert detail.can_cancel is True
    assert detail.queue_expires_at is not None
    assert detail.environment.revision_id == revision.id
    assert detail.environment.environment_id == template.id
    assert detail.environment.image_reference == IMAGE_REFERENCE
    assert detail.plan.id == plan.id
    assert detail.plan.memory_mib == 2048
    assert detail.volume.id == volume.id
    assert detail.volume.available is True
    assert detail.argv == ["python", "/work/input.py"]
    assert detail.limits.max_runtime_seconds == 600
    assert detail.result is None
    assert detail.logs.state == "pending"
    assert detail.logs.size_bytes == 0
    assert detail.billing.mode == "zero_cost"
    assert detail.billing.charged == 0
    assert detail.billing.authorized == 0
    assert detail.billing.rate_per_hour == 0
    assert detail.billing.state == "none"
    serialized = json.dumps(detail.model_dump(mode="json"))
    assert "PILOT_TOKEN" not in serialized
    assert "must-not-leak" not in serialized

    stored = await db_session.get(BatchJob, detail.id, populate_existing=True)
    assert stored.user_id == test_user.id
    assert stored.state == "queued"
    assert stored.reservation_active is False
    assert stored.billing_mode == "zero_cost"
    assert stored.authorized_credits == 0
    assert stored.billing_rate_per_hour == 0
    assert stored.billing_state == "none"
    assert stored.revision_snapshot["configuration"]["environment_variables"] == {
        "PILOT_TOKEN": "must-not-leak"
    }
    assert stored.revision_snapshot["runtime_identity"]["verified_reference"] == IMAGE_REFERENCE
    assert stored.plan_snapshot["gpu_count"] == 0
    assert stored.fencing_token is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "code", "field"),
    [
        ({"name": "x" * 121}, "invalid_request", "name"),
        ({"name": "   "}, "invalid_request", "name"),
        ({"argv": []}, "invalid_request", "argv"),
        ({"argv": ["ok\x00bad"]}, "invalid_request", "argv"),
        ({"max_runtime_seconds": 59}, "runtime_too_long", "max_runtime_seconds"),
        ({"max_runtime_seconds": 7201}, "runtime_too_long", "max_runtime_seconds"),
    ],
)
async def test_submit_rejects_invalid_requests(
    db_session, test_user, enabled_jobs, overrides, code, field
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    with pytest.raises(JobError) as exc:
        await BatchJobService(db_session).submit(
            test_user,
            "invalid-key",
            submit_request(revision, plan, volume, **overrides),
        )
    assert exc.value.code == code
    assert exc.value.field == field


@pytest.mark.asyncio
async def test_submit_rejects_oversized_argv(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    service = BatchJobService(db_session)

    with pytest.raises(JobError) as too_many:
        await service.submit(
            test_user,
            "argv-count",
            submit_request(
                revision,
                plan,
                volume,
                argv=["x"] * (settings.batch_jobs_max_argv_items + 1),
            ),
        )
    assert too_many.value.code == "argv_too_large"

    with pytest.raises(JobError) as too_large:
        await service.submit(
            test_user,
            "argv-bytes",
            submit_request(
                revision,
                plan,
                volume,
                argv=["x" * (settings.batch_jobs_max_input_bytes + 1)],
            ),
        )
    assert too_large.value.code == "argv_too_large"


@pytest.mark.asyncio
async def test_submit_rejects_invalid_idempotency_key(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    with pytest.raises(JobError) as exc:
        await BatchJobService(db_session).submit(
            test_user,
            "not visible\nascii",
            submit_request(revision, plan, volume),
        )
    assert exc.value.code == "invalid_request"
    assert exc.value.field == "Idempotency-Key"


@pytest.mark.asyncio
async def test_idempotent_replay_and_conflict(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    service = BatchJobService(db_session)
    request = submit_request(revision, plan, volume)

    first = await service.submit(test_user, "stable-key", request)
    replay = await service.submit(test_user, "stable-key", request)
    assert replay.replayed is True
    assert replay.id == first.id

    with pytest.raises(JobError) as conflict:
        await service.submit(
            test_user,
            "stable-key",
            submit_request(revision, plan, volume, name="Different request"),
        )
    assert conflict.value.code == "idempotency_conflict"
    assert conflict.value.status_code == 409
    assert (
        await db_session.scalar(select(BatchJob.id).where(BatchJob.user_id == test_user.id))
        == first.id
    )


@pytest.mark.asyncio
async def test_submit_enforces_queued_and_active_owner_limits(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    service = BatchJobService(db_session)
    submitted = [
        await service.submit(
            test_user,
            f"limit-key-{index}",
            submit_request(revision, plan, volume, name=f"Queued {index}"),
        )
        for index in range(settings.batch_jobs_max_queued_per_owner)
    ]

    with pytest.raises(JobError) as queued_limit:
        await service.submit(
            test_user,
            "limit-key-overflow",
            submit_request(revision, plan, volume, name="Overflow"),
        )
    assert queued_limit.value.code == "job_limit_reached"
    assert queued_limit.value.status_code == 429

    stored = await db_session.get(BatchJob, submitted[0].id, populate_existing=True)
    stored.state = "running"
    stored.started_at = utc_now()
    await db_session.commit()

    with pytest.raises(JobError) as active_limit:
        await service.submit(
            test_user,
            "limit-key-active",
            submit_request(revision, plan, volume, name="Blocked by active"),
        )
    assert active_limit.value.code == "job_limit_reached"


@pytest.mark.asyncio
async def test_nonzero_cost_plan_requires_paid_flag_and_creates_a_hold(
    db_session, test_user, enabled_jobs, monkeypatch
):
    _, revision, plan, volume = await make_resources(db_session, test_user, cost_per_hour=5)
    service = BatchJobService(db_session)

    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", False)
    with pytest.raises(JobError) as exc:
        await service.submit(test_user, "paid-key-off", submit_request(revision, plan, volume))
    assert exc.value.code == "paid_plan_unsupported"
    assert exc.value.status_code == 422
    assert await db_session.scalar(select(BatchJob).where(BatchJob.user_id == test_user.id)) is None

    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    detail = await service.submit(test_user, "paid-key-on", submit_request(revision, plan, volume))
    assert detail.billing.mode == "paid"
    assert detail.billing.authorized == 1
    assert detail.billing.rate_per_hour == 5
    assert detail.billing.state == "held"
    assert detail.billing.charged == 0


@pytest.mark.asyncio
async def test_submit_accepts_gpu_plan(db_session, test_user, enabled_jobs):
    # allow_batch_jobs is the sole opt-in; GPU devices reserve at admission.
    _, revision, plan, volume = await make_resources(db_session, test_user, gpu_limit=1)
    detail = await BatchJobService(db_session).submit(
        test_user,
        "gpu-plan",
        submit_request(revision, plan, volume),
    )
    assert detail.state == "queued"
    assert detail.plan.gpu_count == 1
    assert detail.reserved_gpu == 0
    assert detail.reserved_gpu_devices == []


@pytest.mark.asyncio
async def test_submit_rejects_plan_not_marked_for_jobs(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    plan.allow_batch_jobs = False
    await db_session.flush()
    with pytest.raises(JobError) as exc:
        await BatchJobService(db_session).submit(
            test_user,
            "server-only-plan",
            submit_request(revision, plan, volume),
        )
    assert exc.value.code == "plan_unavailable"


@pytest.mark.asyncio
async def test_submit_rejects_foreign_and_missing_resources_identically(
    db_session, test_user, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = User(
        username=f"foreign-{uuid.uuid4().hex[:8]}",
        email=f"foreign-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        is_active=True,
    )
    db_session.add(foreign)
    await db_session.flush()
    foreign_volume = await make_volume(db_session, foreign)
    _, foreign_revision = await make_environment(db_session, is_public=False)
    foreign_plan = await make_plan(db_session, is_public=False, visible_to_roles=[])
    service = BatchJobService(db_session)

    cases = [
        ({"volume_id": foreign_volume.id}, {"volume_id": uuid.uuid4()}, "volume_unavailable"),
        (
            {"revision_id": foreign_revision.id},
            {"revision_id": uuid.uuid4()},
            "revision_unavailable",
        ),
        ({"plan_id": foreign_plan.id}, {"plan_id": uuid.uuid4()}, "plan_unavailable"),
    ]
    for foreign_override, missing_override, code in cases:
        with pytest.raises(JobError) as foreign_error:
            await service.submit(
                test_user,
                f"foreign-{code}",
                submit_request(revision, plan, volume, **foreign_override),
            )
        with pytest.raises(JobError) as missing_error:
            await service.submit(
                test_user,
                f"missing-{code}",
                submit_request(revision, plan, volume, **missing_override),
            )
        assert foreign_error.value.code == code
        assert missing_error.value.code == code
        assert foreign_error.value.status_code == missing_error.value.status_code


@pytest.mark.asyncio
async def test_list_active_history_cursor_and_owner_scope(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = User(
        username=f"other-{uuid.uuid4().hex[:8]}",
        email=f"other-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        is_active=True,
    )
    db_session.add(foreign)
    await db_session.flush()
    foreign_volume = await make_volume(db_session, foreign)
    base = utc_now() - timedelta(minutes=10)
    owned = []
    for index in range(5):
        state = "queued" if index < 3 else "succeeded"
        job = stored_job(
            test_user,
            revision,
            plan,
            volume,
            created_at=base + timedelta(seconds=index),
            state=state,
            name=f"Owned {index}",
            outcome_code="succeeded" if state == "succeeded" else None,
        )
        db_session.add(job)
        owned.append(job)
    foreign_job = stored_job(
        foreign,
        revision,
        plan,
        foreign_volume,
        created_at=base + timedelta(minutes=1),
        name="Foreign",
    )
    db_session.add(foreign_job)
    await db_session.flush()

    service = BatchJobService(db_session)
    first_page = await service.list(test_user, limit=2)
    assert [item.name for item in first_page.items] == ["Owned 4", "Owned 3"]
    assert first_page.next_cursor is not None

    second_page = await service.list(test_user, limit=2, cursor=first_page.next_cursor)
    assert [item.name for item in second_page.items] == ["Owned 2", "Owned 1"]
    assert second_page.next_cursor is not None

    third_page = await service.list(test_user, limit=2, cursor=second_page.next_cursor)
    assert [item.name for item in third_page.items] == ["Owned 0"]
    assert third_page.next_cursor is None

    seen = [item.id for page in (first_page, second_page, third_page) for item in page.items]
    assert len(seen) == len(set(seen)) == 5
    assert foreign_job.id not in seen

    active = await service.list(test_user, state_filter="active", limit=100)
    assert {item.id for item in active.items} == {job.id for job in owned[:3]}
    history = await service.list(test_user, state_filter="history", limit=100)
    assert {item.id for item in history.items} == {job.id for job in owned[3:]}

    with pytest.raises(JobError) as invalid_state:
        await service.list(test_user, state_filter="bogus")
    assert invalid_state.value.code == "invalid_request"
    with pytest.raises(JobError) as invalid_cursor:
        await service.list(test_user, cursor="not-a-cursor")
    assert invalid_cursor.value.code == "invalid_request"


@pytest.mark.asyncio
async def test_get_and_cancel_are_owner_scoped(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = User(
        username=f"other-{uuid.uuid4().hex[:8]}",
        email=f"other-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        is_active=True,
    )
    db_session.add(foreign)
    await db_session.flush()
    foreign_volume = await make_volume(db_session, foreign)
    foreign_job = stored_job(
        foreign,
        revision,
        plan,
        foreign_volume,
        created_at=utc_now(),
        name="Foreign owned",
    )
    db_session.add(foreign_job)
    await db_session.flush()
    service = BatchJobService(db_session)

    with pytest.raises(JobError) as foreign_detail:
        await service.get(test_user, foreign_job.id)
    with pytest.raises(JobError) as missing_detail:
        await service.get(test_user, uuid.uuid4())
    assert foreign_detail.value.code == missing_detail.value.code == "job_not_found"
    assert foreign_detail.value.status_code == missing_detail.value.status_code == 404

    with pytest.raises(JobError) as foreign_cancel:
        await service.cancel(test_user, foreign_job.id)
    with pytest.raises(JobError) as missing_cancel:
        await service.cancel(test_user, uuid.uuid4())
    assert foreign_cancel.value.code == missing_cancel.value.code == "job_not_found"


@pytest.mark.asyncio
async def test_cancel_queued_running_recovery_and_terminal_states(
    db_session, test_user, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    base = utc_now()
    queued = stored_job(test_user, revision, plan, volume, created_at=base, name="Queued to cancel")
    running = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=1),
        state="running",
        name="Running to cancel",
        reason_code=None,
        started_at=base,
    )
    recovery = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=2),
        state="recovery_required",
        name="Recovery job",
        reason_code="recovery_required",
    )
    succeeded = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=3),
        state="succeeded",
        name="Terminal job",
        reason_code=None,
        outcome_code="succeeded",
        finished_at=base + timedelta(seconds=30),
    )
    db_session.add_all([queued, running, recovery, succeeded])
    await db_session.flush()
    service = BatchJobService(db_session)

    cancelled = await service.cancel(test_user, queued.id)
    assert cancelled.state == "cancelled"
    assert cancelled.result is not None
    assert cancelled.result.outcome_code == "cancelled"
    assert cancelled.result.exit_code is None
    assert cancelled.finished_at is not None
    assert cancelled.can_cancel is False
    first_finished = cancelled.finished_at
    again = await service.cancel(test_user, queued.id)
    assert again.state == "cancelled"
    assert again.finished_at == first_finished

    stopping = await service.cancel(test_user, running.id)
    assert stopping.state == "cancelling"
    assert stopping.can_cancel is False
    stored_running = await db_session.get(BatchJob, running.id, populate_existing=True)
    assert stored_running.stop_requested_at is not None
    again_running = await service.cancel(test_user, running.id)
    assert again_running.state == "cancelling"

    with pytest.raises(JobError) as not_cancellable:
        await service.cancel(test_user, recovery.id)
    assert not_cancellable.value.code == "job_not_cancellable"
    assert not_cancellable.value.status_code == 409

    terminal = await service.cancel(test_user, succeeded.id)
    assert terminal.state == "succeeded"
    assert terminal.result is not None
    assert terminal.result.outcome_code == "succeeded"


@pytest.mark.asyncio
async def test_log_states_pending_available_truncated_expired_and_unavailable(
    db_session, test_user, enabled_jobs, monkeypatch
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    base = utc_now()
    service = BatchJobService(db_session)

    pending = stored_job(test_user, revision, plan, volume, created_at=base, name="No payload yet")
    available = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=1),
        name="Available log",
        log_state="available",
        log_size_bytes=5,
        log_expires_at=base + timedelta(days=7),
    )
    capped = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=2),
        name="Capped log",
        log_state="truncated",
        log_truncated=True,
        log_size_bytes=8,
        log_expires_at=base + timedelta(days=7),
    )
    expired = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=3),
        name="Expired log",
        log_state="available",
        log_size_bytes=5,
        log_expires_at=base - timedelta(seconds=1),
    )
    terminal = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=4),
        state="failed",
        name="No retained log",
        reason_code=None,
        outcome_code="failed",
    )
    db_session.add_all([pending, available, capped, expired, terminal])
    await db_session.flush()
    db_session.add_all(
        [
            BatchJobLog(
                job_id=available.id,
                text="hello",
                encoding="utf-8",
                truncated=False,
                size_bytes=5,
                captured_at=base,
                expires_at=base + timedelta(days=7),
            ),
            BatchJobLog(
                job_id=capped.id,
                text="abcdefgh",
                encoding="utf-8",
                truncated=False,
                size_bytes=8,
                captured_at=base,
                expires_at=base + timedelta(days=7),
            ),
            BatchJobLog(
                job_id=expired.id,
                text="gone",
                encoding="utf-8",
                truncated=False,
                size_bytes=4,
                captured_at=base,
                expires_at=base - timedelta(seconds=1),
            ),
        ]
    )
    await db_session.flush()

    assert (await service.logs(test_user, pending.id)).state == "pending"
    available_log = await service.logs(test_user, available.id)
    assert available_log.state == "available"
    assert available_log.text == "hello"
    assert available_log.encoding == "utf-8"
    assert available_log.size_bytes == 5

    monkeypatch.setattr(settings, "batch_jobs_log_tail_bytes", 4)
    capped_log = await service.logs(test_user, capped.id)
    assert capped_log.state == "truncated"
    assert capped_log.text == "efgh"
    assert capped_log.truncated is True
    assert capped_log.size_bytes == 8

    expired_log = await service.logs(test_user, expired.id)
    assert expired_log.state == "expired"
    assert expired_log.text is None

    unavailable = await service.logs(test_user, terminal.id)
    assert unavailable.state == "unavailable"
    assert unavailable.text is None


def test_model_registration_and_migration_head():
    assert BatchJob.__tablename__ == "batch_jobs"
    assert BatchJobLog.__tablename__ == "batch_job_logs"
    assert CreditHold.__tablename__ == "credit_holds"
    assert BatchJobTemplate.__tablename__ == "batch_job_templates"
    assert "batch_jobs" in Base.metadata.tables
    assert "batch_job_logs" in Base.metadata.tables
    assert "batch_job_templates" in Base.metadata.tables
    assert "credit_holds" in Base.metadata.tables

    root = Path(__file__).parents[2]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    script = ScriptDirectory.from_config(config)
    assert script.get_heads() == ["c21f9e8a7b42"]
    assert script.get_revision("c21f9e8a7b42").down_revision == "d41f8a2c6e90"
    assert script.get_revision("d41f8a2c6e90").down_revision == "a91d4c7e2f63"
    assert script.get_revision("a91d4c7e2f63").down_revision == "7c9e2a4b6d81"
    assert script.get_revision("7c9e2a4b6d81").down_revision == "b45d8e2f7a91"
    assert script.get_revision("b45d8e2f7a91").down_revision == "0a10151b165f"
    assert script.get_revision("0a10151b165f").down_revision == "23fd1dfbcab5"
    assert script.get_revision("9f4c2a7b8e31").down_revision == "d4e8f1a2b603"
    assert script.get_revision("d4e8f1a2b603").down_revision == "e7b4c9a2d301"
    assert script.get_revision("e7b4c9a2d301").down_revision == "c3f9a8d2e517"
    assert script.get_revision("23fd1dfbcab5").down_revision == "9f4c2a7b8e31"
    assert script.get_revision("9f4c2a7b8e31").down_revision == "d4e8f1a2b603"
    assert script.get_revision("d4e8f1a2b603").down_revision == "e7b4c9a2d301"
    assert script.get_revision("e7b4c9a2d301").down_revision == "c3f9a8d2e517"
    assert script.get_revision("c3f9a8d2e517").down_revision == "c7e5a9b2d814"
    assert script.get_revision("c7e5a9b2d814").down_revision == "b8c4a2f19d03"
    assert script.get_revision("b8c4a2f19d03").down_revision == "d42cf30ea917"
    assert script.get_revision("d42cf30ea917").down_revision == "a3b8c1d4e5f6"
    assert script.get_revision("a3b8c1d4e5f6").down_revision == "f1a2b3c4d5e6"
    assert script.get_revision("f1a2b3c4d5e6").down_revision == "e2c7a9f4d6b1"


# ── Submission concurrency ─────────────────────────────────────────────────


@pytest_asyncio.fixture
async def committed_submission_world():
    """Committed inputs visible to independent submission sessions."""
    marker = uuid.uuid4().hex
    owner_id = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as seed, seed.begin():
        owner = User(
            id=owner_id,
            username=f"submit_{marker}",
            email=f"{marker}@example.test",
            role="user",
            is_active=True,
            nuke_balance=100,
        )
        seed.add(owner)
        await seed.flush()
        template, revision = await make_environment(seed)
        zero_plan = await make_plan(seed, cost_per_hour=0)
        paid_plan = await make_plan(seed, cost_per_hour=5)
        volume = await make_volume(seed, owner)
    world = SimpleNamespace(
        owner_id=owner_id,
        template_id=template.id,
        revision_id=revision.id,
        zero_plan_id=zero_plan.id,
        paid_plan_id=paid_plan.id,
        volume_id=volume.id,
    )
    try:
        yield world
    finally:
        async with AsyncSession(test_engine) as cleanup, cleanup.begin():
            await cleanup.execute(delete(CreditHold).where(CreditHold.user_id == owner_id))
            await cleanup.execute(delete(BatchJob).where(BatchJob.user_id == owner_id))
            await cleanup.execute(delete(Volume).where(Volume.owner_id == owner_id))
            await cleanup.execute(
                delete(EnvironmentRevision).where(
                    EnvironmentRevision.template_id == world.template_id
                )
            )
            await cleanup.execute(
                delete(EnvironmentTemplate).where(EnvironmentTemplate.id == world.template_id)
            )
            for plan_id in (world.zero_plan_id, world.paid_plan_id):
                await cleanup.execute(delete(ServerPlan).where(ServerPlan.id == plan_id))
            await cleanup.execute(delete(User).where(User.id == owner_id))


def world_submit_request(world, plan_id, *, name):
    return BatchJobSubmitRequest(
        name=name,
        revision_id=world.revision_id,
        plan_id=plan_id,
        volume_id=world.volume_id,
        argv=["python", "-c", "print('ok')"],
        max_runtime_seconds=600,
    )


async def run_two_locked_submissions(monkeypatch, world, first, second):
    """Start two distinct-session submissions and force which one commits first.

    The first submission pauses immediately before commit while still holding the
    admission lock. The second then performs its idempotency lookup against the
    uncommitted state and blocks on the same lock. Releasing the first gives a
    deterministic commit order without mocking the service transaction boundary.
    """
    import app.services.batch_job_service as batch_job_module

    first_db: dict[str, AsyncSession] = {}
    second_db: dict[str, AsyncSession] = {}
    first_commit_ready = asyncio.Event()
    second_waiting = asyncio.Event()
    real_acquire = batch_job_module.acquire_admission_lock
    real_commit = AsyncSession.commit

    async def acquire(db):
        if db is second_db.get("session"):
            second_waiting.set()
        await real_acquire(db)

    async def commit(session):
        if session is first_db.get("session") and not first_commit_ready.is_set():
            first_commit_ready.set()
            await asyncio.wait_for(second_waiting.wait(), timeout=5)
        await real_commit(session)

    monkeypatch.setattr(batch_job_module, "acquire_admission_lock", acquire)
    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def run(spec, holder):
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            holder["session"] = db
            owner = await db.get(User, world.owner_id)
            try:
                return await BatchJobService(db).submit(owner, spec["key"], spec["request"])
            except JobError as exc:
                return exc

    first_task = asyncio.create_task(run(first, first_db))
    await asyncio.wait_for(first_commit_ready.wait(), timeout=5)
    second_task = asyncio.create_task(run(second, second_db))
    try:
        return await asyncio.wait_for(
            asyncio.gather(first_task, second_task),
            timeout=10,
        )
    finally:
        first_db.clear()
        second_db.clear()


@pytest.mark.asyncio
@pytest.mark.parametrize("winner", ["zero_cost", "paid"])
async def test_last_queue_slot_serializes_paid_and_zero_cost_submissions(
    committed_submission_world, monkeypatch, winner
):
    world = committed_submission_world
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_max_queued_per_owner", 1)
    monkeypatch.setattr(settings, "batch_jobs_max_active_per_owner", 5)
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)

    zero_cost = {
        "key": "zero-cost-slot",
        "request": world_submit_request(world, world.zero_plan_id, name="Zero-cost last slot"),
    }
    paid = {
        "key": "paid-slot",
        "request": world_submit_request(world, world.paid_plan_id, name="Paid last slot"),
    }
    first, second = (zero_cost, paid) if winner == "zero_cost" else (paid, zero_cost)

    accepted, refused = await run_two_locked_submissions(monkeypatch, world, first, second)

    assert accepted.state == "queued"
    assert isinstance(refused, JobError)
    assert refused.code == "job_limit_reached"
    assert refused.status_code == 429

    async with AsyncSession(test_engine) as verify:
        jobs = (
            await verify.scalars(select(BatchJob).where(BatchJob.user_id == world.owner_id))
        ).all()
        holds = (
            await verify.scalars(select(CreditHold).where(CreditHold.user_id == world.owner_id))
        ).all()
        balance = await verify.scalar(select(User.nuke_balance).where(User.id == world.owner_id))

    assert len(jobs) == 1
    assert jobs[0].id == accepted.id
    assert all(hold.job_id == jobs[0].id for hold in holds)
    expected_held = accepted.billing.authorized if winner == "paid" else 0
    assert sum(int(hold.amount) for hold in holds) == expected_held
    if winner == "paid":
        assert jobs[0].billing_mode == "paid"
        assert jobs[0].billing_state == HELD
        assert len(holds) == 1
        assert holds[0].state == HELD
    else:
        assert jobs[0].billing_mode == "zero_cost"
        assert holds == []
    assert int(balance) == 100


@pytest.mark.asyncio
@pytest.mark.parametrize("plan_kind", ["zero_cost", "paid"])
async def test_same_key_replay_returns_accepted_job_at_full_queue(
    committed_submission_world, monkeypatch, plan_kind
):
    world = committed_submission_world
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_max_queued_per_owner", 1)
    monkeypatch.setattr(settings, "batch_jobs_max_active_per_owner", 5)
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)

    plan_id = world.zero_plan_id if plan_kind == "zero_cost" else world.paid_plan_id
    spec = {
        "key": "same-key-at-limit",
        "request": world_submit_request(world, plan_id, name="Replay at limit"),
    }

    original, replay = await run_two_locked_submissions(monkeypatch, world, spec, spec)

    assert original.replayed is False
    assert replay.replayed is True
    assert replay.id == original.id

    # A distinct key cannot claim a second slot after the replay.
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, world.owner_id)
        try:
            await BatchJobService(db).submit(
                owner,
                "distinct-key-at-limit",
                world_submit_request(world, plan_id, name="Distinct at limit"),
            )
        except JobError as exc:
            assert exc.code == "job_limit_reached"
            assert exc.status_code == 429
        else:  # pragma: no cover - guards the assertion above
            raise AssertionError("distinct submission claimed a full queue slot")

    async with AsyncSession(test_engine) as verify:
        jobs = (
            await verify.scalars(select(BatchJob).where(BatchJob.user_id == world.owner_id))
        ).all()
        holds = (
            await verify.scalars(select(CreditHold).where(CreditHold.user_id == world.owner_id))
        ).all()

    assert len(jobs) == 1
    assert jobs[0].id == original.id
    if plan_kind == "paid":
        assert jobs[0].billing_state == HELD
        assert len(holds) == 1
        assert holds[0].state == HELD
        assert holds[0].amount == original.billing.authorized
    else:
        assert holds == []


# ── Validators and pure helpers ────────────────────────────────────────────────


class TestSubmitValidators:
    def test_idempotency_key_validation(self, db_session):
        service = BatchJobService(db_session)
        for bad in (None, 123, "", "bad key with spaces", "x" * 200):
            with pytest.raises(JobError) as raised:
                service._validate_idempotency_key(bad)
            assert raised.value.code == "invalid_request"
            assert raised.value.field == "Idempotency-Key"
        assert service._validate_idempotency_key("valid-key-123") == "valid-key-123"

    def test_name_validation(self, db_session):
        service = BatchJobService(db_session)
        for bad in (None, 42, "   ", "x" * 300, "bad\nname"):
            with pytest.raises(JobError) as raised:
                service._validate_name(bad)
            assert raised.value.field == "name"
        assert service._validate_name("  trimmed  ") == "trimmed"

    def test_argv_validation(self, db_session, monkeypatch):
        service = BatchJobService(db_session)
        for bad in ("notalist", [], [123], ["ok\x00bad"], ["\ud800"]):
            with pytest.raises(JobError) as raised:
                service._validate_argv(bad)
            assert raised.value.field == "argv"
        monkeypatch.setattr(settings, "batch_jobs_max_argv_items", 2)
        with pytest.raises(JobError) as raised:
            service._validate_argv(["a", "b", "c"])
        assert raised.value.code == "argv_too_large"
        monkeypatch.setattr(settings, "batch_jobs_max_argv_items", 16)
        monkeypatch.setattr(settings, "batch_jobs_max_input_bytes", 4)
        with pytest.raises(JobError) as raised:
            service._validate_argv(["12345"])
        assert raised.value.code == "argv_too_large"
        monkeypatch.setattr(settings, "batch_jobs_max_input_bytes", 65536)
        assert service._validate_argv(["python", "/work/x.py"]) == ["python", "/work/x.py"]

    def test_runtime_validation(self, db_session, monkeypatch):
        service = BatchJobService(db_session)
        assert service._validate_runtime(None) == settings.batch_jobs_default_runtime_seconds
        for bad in (True, 1.5, "600"):
            with pytest.raises(JobError) as raised:
                service._validate_runtime(bad)
            assert raised.value.code == "invalid_request"
        for bad in (0, 59, settings.batch_jobs_max_runtime_seconds + 1):
            with pytest.raises(JobError) as raised:
                service._validate_runtime(bad)
            assert raised.value.code == "runtime_too_long"
            assert raised.value.field == "max_runtime_seconds"
        assert service._validate_runtime(600) == 600

    def test_scheduled_for_validation(self, db_session):
        service = BatchJobService(db_session)
        now = utc_now()
        assert service._validate_scheduled_for(None, now) is None
        future = now + timedelta(hours=1)
        assert service._validate_scheduled_for(future, now) == future
        with pytest.raises(JobError) as raised:
            service._validate_scheduled_for(now - timedelta(seconds=1), now)
        assert raised.value.code == "scheduled_for_in_past"

    def test_outputs_validation(self, db_session):
        service = BatchJobService(db_session)
        assert service._validate_outputs(["out/a.txt"]) == ["out/a.txt"]
        with pytest.raises(JobError) as raised:
            service._validate_outputs(["/absolute/path.txt"])
        assert raised.value.field == "outputs"

    def test_cursor_decode_rejects_garbage_and_converts_tz(self):
        from datetime import UTC as _UTC
        from datetime import datetime as _dt

        from app.services.batch_job_service import _decode_cursor, _encode_cursor

        for bad in ("!!!not-base64!!!", "aGVsbG8"):
            with pytest.raises(JobError) as raised:
                _decode_cursor(bad)
            assert raised.value.field == "cursor"
        aware = _dt(2026, 1, 1, 12, 0, tzinfo=_UTC)
        created, job_id = _decode_cursor(_encode_cursor(aware, uuid.uuid4()))
        assert created.tzinfo is None
        assert created == aware.replace(tzinfo=None)


class TestSafeHelpers:
    def test_safe_image_reference(self):
        from app.services.batch_job_service import _safe_image_reference

        assert _safe_image_reference(None) is None
        assert _safe_image_reference("raw-string") is None
        assert (
            _safe_image_reference(
                {"registry_verified": False, "verified_reference": IMAGE_REFERENCE}
            )
            is None
        )
        assert (
            _safe_image_reference({"registry_verified": True, "verified_reference": "evil"}) is None
        )
        assert (
            _safe_image_reference(
                {"registry_verified": True, "verified_reference": "repo@sha256:short"}
            )
            is None
        )
        assert (
            _safe_image_reference(
                {"registry_verified": True, "verified_reference": IMAGE_REFERENCE}
            )
            == IMAGE_REFERENCE
        )

    def test_safe_memory_mib_and_display_label(self):
        from app.services.batch_job_service import _display_label, _safe_memory_mib

        assert _safe_memory_mib(None) == 0
        assert _safe_memory_mib("garbage") == 0
        assert _safe_memory_mib("2g") == 2048
        assert _display_label("Env", None) == "Env — approved unknown"
        assert _display_label(
            "Env", utc_now().replace(hour=0, minute=0, second=0, microsecond=0)
        ).endswith("approved " + utc_now().strftime("%Y-%m-%d"))

    def test_snapshot_uuid_fallbacks(self):
        from app.services.batch_job_service import _snapshot_uuid

        fallback = uuid.uuid4()
        assert _snapshot_uuid({}, "id", fallback) == fallback
        assert _snapshot_uuid({"id": "not-a-uuid"}, "id", fallback) == fallback
        assert _snapshot_uuid({}, "id", None) == uuid.UUID(int=0)
        good = uuid.uuid4()
        assert _snapshot_uuid({"id": str(good)}, "id", fallback) == good

    def test_effective_log_state_matrix(self):
        from app.services.batch_job_service import _effective_log_state

        def job(**overrides):
            base = {
                "state": "queued",
                "log_state": "pending",
                "log_truncated": False,
                "log_expires_at": None,
            }
            base.update(overrides)
            return SimpleNamespace(**base)

        future = utc_now() + timedelta(hours=1)
        past = utc_now() - timedelta(hours=1)
        assert _effective_log_state(job(log_state="expired"), None) == "expired"
        assert _effective_log_state(job(log_expires_at=past), None) == "expired"
        assert (
            _effective_log_state(job(), SimpleNamespace(expires_at=past, truncated=True))
            == "expired"
        )
        assert (
            _effective_log_state(job(), SimpleNamespace(expires_at=future, truncated=True))
            == "truncated"
        )
        assert (
            _effective_log_state(job(), SimpleNamespace(expires_at=future, truncated=False))
            == "available"
        )
        assert _effective_log_state(job(state="succeeded"), None) == "unavailable"
        assert _effective_log_state(job(log_state="available"), None) == "unavailable"
        assert _effective_log_state(job(), None) == "pending"

    def test_declared_outputs_and_evidence_sanitizing(self):
        from app.services.batch_job_service import _declared_outputs, _output_evidence

        assert _declared_outputs(SimpleNamespace(declared_outputs="nope")) == []
        assert _declared_outputs(SimpleNamespace(declared_outputs=["a", 1, "b"])) == ["a", "b"]
        assert _output_evidence(SimpleNamespace(output_evidence="nope")) == []
        evidence = _output_evidence(
            SimpleNamespace(
                output_evidence=[
                    {"path": "a.txt", "exists": True, "size_bytes": 10},
                    {"path": "b.txt", "exists": "yes", "size_bytes": -1},
                    {"path": 3, "exists": True, "size_bytes": 5},
                    "junk",
                    {"path": "c.txt", "exists": True, "size_bytes": "big"},
                ]
            )
        )
        assert [(e.path, e.exists, e.size_bytes) for e in evidence] == [
            ("a.txt", True, 10),
            ("b.txt", False, None),
            ("c.txt", True, None),
        ]

    def test_detail_retry_policy_falls_back_on_invalid_stored(self):
        from app.services.batch_job_service import _detail_retry_policy

        bad = _detail_retry_policy(SimpleNamespace(retry_policy={"max_attempts": 99}))
        assert bad.max_attempts == 1
        good = _detail_retry_policy(
            SimpleNamespace(
                retry_policy={
                    "max_attempts": 3,
                    "backoff_base_seconds": 5,
                    "backoff_cap_seconds": 9,
                }
            )
        )
        assert good.max_attempts == 3

    def test_result_duration_rules(self):
        from app.services.batch_job_service import _result

        def job(**overrides):
            base = {
                "state": "succeeded",
                "outcome_code": "succeeded",
                "started_at": None,
                "finished_at": None,
                "exit_code": 0,
                "proof_class": "runtime",
            }
            base.update(overrides)
            return SimpleNamespace(**base)

        assert _result(job(state="running")) is None
        assert _result(job(outcome_code=None)) is None
        assert _result(job()).duration_seconds is None
        start = utc_now()
        result = _result(job(started_at=start, finished_at=start + timedelta(seconds=90)))
        assert result.duration_seconds == 90
        assert result.exit_code == 0


# ── Submission gates ───────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_capabilities_storage_unenforced(db_session, test_user, monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(
        "app.services.batch_job_service.StorageCapabilityService.probe",
        staticmethod(lambda: SimpleNamespace(required=True, enforced=False)),
    )
    caps = await BatchJobService(db_session).capabilities(test_user)
    assert caps.can_submit is False
    assert caps.reason_code == "storage_limits_unenforced"


@pytest.mark.asyncio
async def test_submit_feature_disabled_and_cohort_denied(db_session, test_user, monkeypatch):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    service = BatchJobService(db_session)
    request = submit_request(revision, plan, volume)

    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", False)
    with pytest.raises(JobError) as raised:
        await service.submit(test_user, uuid.uuid4().hex, request)
    assert raised.value.code == "feature_disabled"

    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_allowed_user_ids", str(uuid.uuid4()))
    with pytest.raises(JobError) as raised:
        await service.submit(test_user, uuid.uuid4().hex, request)
    assert raised.value.code == "cohort_not_allowed"


@pytest.mark.asyncio
async def test_submit_storage_enforcement_required_but_unavailable(
    db_session, test_user, enabled_jobs, monkeypatch
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    monkeypatch.setattr(
        "app.services.batch_job_service.StorageCapabilityService.probe",
        staticmethod(lambda: SimpleNamespace(required=True, enforced=False)),
    )
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit(
            test_user, uuid.uuid4().hex, submit_request(revision, plan, volume)
        )
    assert raised.value.code == "storage_limits_unenforced"
    assert raised.value.status_code == 503


@pytest.mark.asyncio
async def test_submit_secret_id_while_secrets_disabled(
    db_session, test_user, enabled_jobs, monkeypatch
):
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", False)
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", "")
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit(
            test_user,
            uuid.uuid4().hex,
            submit_request(revision, plan, volume, secret_id=uuid.uuid4()),
        )
    assert raised.value.code == "secret_unavailable"
    assert raised.value.status_code == 503


# ── _require_* resource validation ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_require_revision_template_inactive(db_session, test_user):
    template, revision, plan, volume = await make_resources(db_session, test_user)
    template.is_active = False
    await db_session.commit()
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session)._require_revision(test_user, revision.id)
    assert raised.value.code == "revision_unavailable"


@pytest.mark.asyncio
async def test_require_plan_rejections(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    service = BatchJobService(db_session)

    plan.is_active = False
    await db_session.commit()
    with pytest.raises(JobError) as raised:
        await service._require_plan(test_user, plan.id)
    assert raised.value.code == "plan_unavailable"

    plan.is_active = True
    plan.allow_batch_jobs = False
    await db_session.commit()
    with pytest.raises(JobError) as raised:
        await service._require_plan(test_user, plan.id)
    assert raised.value.code == "plan_unavailable"

    plan.allow_batch_jobs = True
    plan.is_public = False
    plan.visible_to_roles = ["admin"]
    await db_session.commit()
    with pytest.raises(JobError) as raised:
        await service._require_plan(test_user, plan.id)
    assert raised.value.code == "plan_unavailable"


@pytest.mark.asyncio
async def test_require_volume_rejections(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = User(
        username=f"foreign-{uuid.uuid4().hex[:8]}",
        email=f"foreign-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        is_active=True,
        is_verified=True,
    )
    db_session.add(foreign)
    await db_session.flush()
    foreign_volume = await make_volume(db_session, foreign)
    await db_session.commit()
    service = BatchJobService(db_session)

    with pytest.raises(JobError) as missing:
        await service._require_volume(test_user, uuid.uuid4())
    assert missing.value.code == "volume_unavailable"
    with pytest.raises(JobError) as foreign_raised:
        await service._require_volume(test_user, foreign_volume.id)
    assert foreign_raised.value.code == "volume_unavailable"

    volume.visibility = "workspace"
    await db_session.commit()
    with pytest.raises(JobError) as shared:
        await service._require_volume(test_user, volume.id)
    assert shared.value.code == "volume_unavailable"

    volume.visibility = "private"
    volume.status = "deleting"
    await db_session.commit()
    with pytest.raises(JobError) as busy:
        await service._require_volume(test_user, volume.id)
    assert busy.value.code == "volume_busy"

    volume.status = "disabled"
    await db_session.commit()
    with pytest.raises(JobError) as disabled:
        await service._require_volume(test_user, volume.id)
    assert disabled.value.code == "volume_unavailable"


@pytest.mark.asyncio
async def test_require_input_volumes_rejections(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = User(
        username=f"foreign-{uuid.uuid4().hex[:8]}",
        email=f"foreign-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        is_active=True,
        is_verified=True,
    )
    db_session.add(foreign)
    await db_session.flush()
    foreign_volume = await make_volume(db_session, foreign)
    busy_volume = await make_volume(db_session, test_user, status="restoring")
    await db_session.commit()
    service = BatchJobService(db_session)

    async def require(volume_id):
        return await service._require_input_volumes(
            test_user, [{"volume_id": volume_id, "mount_path": "inputs/x"}]
        )

    with pytest.raises(JobError) as missing:
        await require(uuid.uuid4())
    assert missing.value.code == "volume_unavailable"
    assert missing.value.field == "input_volumes"
    with pytest.raises(JobError) as busy:
        await require(busy_volume.id)
    assert busy.value.code == "volume_busy"
    with pytest.raises(JobError) as foreign_raised:
        await require(foreign_volume.id)
    assert foreign_raised.value.code == "volume_unavailable"


# ── Secret pinning / audit / billing failure paths inside submit ──────────────


def _secrets_on(monkeypatch):
    import base64

    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", True)
    monkeypatch.setattr(
        settings,
        "workload_secret_encryption_keys",
        "svc1:" + base64.b64encode(b"S" * 32).decode(),
    )


@pytest.mark.asyncio
async def test_submit_secret_revoked_between_precheck_and_lock(
    db_session, test_user, enabled_jobs, monkeypatch
):
    from app.services import batch_job_service as job_module
    from app.services.workload_secret_service import (
        SecretPinUnavailable,
        WorkloadSecretService,
    )

    _secrets_on(monkeypatch)
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    secret = await WorkloadSecretService(db_session).create_secret(
        test_user, name="pin-race", value="s3cr3t-value", environment_template_id=None
    )
    await db_session.commit()

    real_resolve = job_module.resolve_secret_for_submit

    async def racing_resolve(db, *, owner_id, secret_id, template_id, lock=False):
        if lock:
            raise SecretPinUnavailable("revoked in between")
        return await real_resolve(
            db, owner_id=owner_id, secret_id=secret_id, template_id=template_id, lock=lock
        )

    monkeypatch.setattr(job_module, "resolve_secret_for_submit", racing_resolve)
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit(
            test_user,
            uuid.uuid4().hex,
            submit_request(revision, plan, volume, secret_id=secret.id),
        )
    assert raised.value.code == "secret_unavailable"
    assert raised.value.status_code == 422
    count = await db_session.scalar(
        select(__import__("sqlalchemy", fromlist=["func"]).func.count()).select_from(BatchJob)
    )
    assert count == 0


@pytest.mark.asyncio
async def test_submit_secret_audit_failure_rolls_back(
    db_session, test_user, enabled_jobs, monkeypatch
):
    from app.services import batch_job_service as job_module
    from app.services.workload_secret_service import WorkloadSecretService

    _secrets_on(monkeypatch)
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    secret = await WorkloadSecretService(db_session).create_secret(
        test_user, name="audit-fail", value="s3cr3t-value", environment_template_id=None
    )
    await db_session.commit()

    class ExplodingActivity:
        def __init__(self, db):
            pass

        def record(self, **kwargs):
            raise RuntimeError("audit store down")

    monkeypatch.setattr(job_module, "ActivityService", ExplodingActivity)
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit(
            test_user,
            uuid.uuid4().hex,
            submit_request(revision, plan, volume, secret_id=secret.id),
        )
    assert raised.value.code == "audit_unavailable"
    assert raised.value.status_code == 500
    count = await db_session.scalar(
        select(__import__("sqlalchemy", fromlist=["func"]).func.count()).select_from(BatchJob)
    )
    assert count == 0


@pytest.mark.asyncio
async def test_submit_paid_hold_generic_failure_is_billing_unavailable(
    db_session, test_user, enabled_jobs, monkeypatch
):
    from app.services import batch_job_service as job_module
    from app.services.credit_hold_service import CreditHoldError

    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    test_user.nuke_balance = 1000
    _, revision, plan, volume = await make_resources(db_session, test_user, cost_per_hour=36)
    await db_session.commit()

    async def exploding_hold(db, *, user_id, job_id, amount):
        raise CreditHoldError("hold_store_down")

    monkeypatch.setattr(job_module.CreditHoldService, "create_hold", exploding_hold)
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit(
            test_user, uuid.uuid4().hex, submit_request(revision, plan, volume)
        )
    assert raised.value.code == "billing_unavailable"
    assert raised.value.status_code == 409
    count = await db_session.scalar(
        select(__import__("sqlalchemy", fromlist=["func"]).func.count()).select_from(BatchJob)
    )
    assert count == 0


# ── Listing / cancellation edges ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_list_rejects_bad_filter_limit_and_cursor(db_session, test_user, enabled_jobs):
    service = BatchJobService(db_session)
    with pytest.raises(JobError) as bad_state:
        await service.list(test_user, state_filter="bogus")
    assert bad_state.value.field == "state"
    for bad_limit in (0, 101, True, "10"):
        with pytest.raises(JobError) as raised:
            await service.list(test_user, limit=bad_limit)
        assert raised.value.field == "limit"
    with pytest.raises(JobError) as bad_cursor:
        await service.list(test_user, cursor="!!!garbage!!!")
    assert bad_cursor.value.field == "cursor"


@pytest.mark.asyncio
async def test_cancel_transition_requires_caller_transaction(test_user):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        with pytest.raises(RuntimeError, match="caller-owned transaction"):
            await BatchJobService(db).cancel_transition(uuid.uuid4(), owner_id=test_user.id)


@pytest.mark.asyncio
async def test_bulk_cancel_dedupes_and_isolates_generic_failures(
    db_session, test_user, enabled_jobs, monkeypatch
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    service = BatchJobService(db_session)
    first = await service.submit(
        test_user, uuid.uuid4().hex, submit_request(revision, plan, volume)
    )
    second = await service.submit(
        test_user, uuid.uuid4().hex, submit_request(revision, plan, volume)
    )

    original = service.cancel_transition

    async def flaky_transition(job_id, *, owner_id):
        if job_id == first.id:
            raise RuntimeError("store exploded")
        return await original(job_id, owner_id=owner_id)

    monkeypatch.setattr(service, "cancel_transition", flaky_transition)
    response = await service.bulk_cancel(test_user, [first.id, second.id, first.id])
    assert response.total == 2
    by_id = {item.job_id: item for item in response.results}
    assert by_id[first.id].status == "failed"
    assert by_id[first.id].error == "cancellation_failed"
    assert by_id[second.id].status == "ok"
    assert response.success_count == 1 and response.failure_count == 1
    assert (await db_session.get(BatchJob, second.id, populate_existing=True)).state == "cancelled"


# ── Clone edges ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_clone_refused_for_recovery_required_source(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    service = BatchJobService(db_session)
    submitted = await service.submit(
        test_user, uuid.uuid4().hex, submit_request(revision, plan, volume)
    )
    row = await db_session.get(BatchJob, submitted.id, populate_existing=True)
    row.state = "recovery_required"
    await db_session.commit()
    with pytest.raises(JobError) as raised:
        await service.clone(test_user, submitted.id)
    assert raised.value.code == "recovery_required"
    assert raised.value.status_code == 409


@pytest.mark.asyncio
async def test_clone_rejects_malformed_frozen_inputs(db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    service = BatchJobService(db_session)
    submitted = await service.submit(
        test_user, uuid.uuid4().hex, submit_request(revision, plan, volume)
    )
    row = await db_session.get(BatchJob, submitted.id, populate_existing=True)
    row.input_volumes = [{"volume_id": "not-a-uuid", "mount_path": "inputs/x"}]
    await db_session.commit()
    with pytest.raises(JobError) as raised:
        await service.clone(test_user, submitted.id)
    assert raised.value.code == "invalid_request"
    assert raised.value.field == "input_volumes"


@pytest.mark.asyncio
async def test_clone_inherits_retry_policy(db_session, test_user, enabled_jobs):
    from app.schemas.batch_job import RetryPolicy

    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    service = BatchJobService(db_session)
    submitted = await service.submit(
        test_user,
        uuid.uuid4().hex,
        submit_request(
            revision,
            plan,
            volume,
            retry_policy=RetryPolicy(max_attempts=3, backoff_base_seconds=0, backoff_cap_seconds=0),
        ),
    )
    cloned = await service.clone(test_user, submitted.id)
    assert cloned.id != submitted.id
    assert cloned.retry_policy.max_attempts == 3


# ── Sweep edges ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_submit_sweep_rejects_empty_and_oversized_parameters(
    db_session, test_user, enabled_jobs, monkeypatch
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    service = BatchJobService(db_session)
    base = {
        "name": None,
        "revision_id": revision.id,
        "plan_id": plan.id,
        "volume_id": volume.id,
        "max_runtime_seconds": 600,
        "outputs": [],
        "retry_policy": None,
        "input_volumes": None,
        "secret_id": None,
    }
    with pytest.raises(JobError) as empty:
        await service.submit_sweep(
            test_user, uuid.uuid4().hex, SimpleNamespace(**{**base, "parameters": []})
        )
    assert empty.value.field == "parameters"

    monkeypatch.setattr(settings, "batch_jobs_sweep_max_children", 1)
    with pytest.raises(JobError) as oversized:
        await service.submit_sweep(
            test_user, uuid.uuid4().hex, SimpleNamespace(**{**base, "parameters": [["a"], ["b"]]})
        )
    assert oversized.value.field == "parameters"


@pytest.mark.asyncio
async def test_submit_sweep_queue_full_refuses_whole_group(
    db_session, test_user, enabled_jobs, monkeypatch
):
    from app.models.batch_job import BatchJobGroup
    from app.schemas.batch_job import BatchJobSweepRequest

    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    owner_id = test_user.id
    monkeypatch.setattr(settings, "batch_jobs_max_queued_per_owner", 1)
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit_sweep(
            test_user,
            uuid.uuid4().hex,
            BatchJobSweepRequest(
                name="Too many",
                revision_id=revision.id,
                plan_id=plan.id,
                volume_id=volume.id,
                parameters=[["python", "a.py"], ["python", "b.py"]],
                max_runtime_seconds=600,
            ),
        )
    assert raised.value.code == "queue_full"
    assert raised.value.status_code == 409
    from sqlalchemy import func as _func

    assert await db_session.scalar(select(_func.count()).select_from(BatchJobGroup)) == 0
    assert (
        await db_session.scalar(
            select(_func.count()).select_from(BatchJob).where(BatchJob.user_id == owner_id)
        )
        == 0
    )
