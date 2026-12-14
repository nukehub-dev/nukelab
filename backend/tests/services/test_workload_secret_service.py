# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Workload-secret CRUD, submission pins, and metadata-only contracts."""

import base64
import json
import uuid

import pytest
from sqlalchemy import select

from app.config import settings
from app.models.activity_log import ActivityLog
from app.models.batch_job import BatchJob
from app.models.user import User
from app.models.workload_secret import (
    USE_AUTHORIZED,
    BatchJobSecretUse,
    WorkloadSecretVersion,
)
from app.services.batch_job_service import BatchJobService, JobError
from app.services.workload_secret_service import (
    SecretError,
    WorkloadSecretService,
)
from tests.services.test_batch_job_service import make_resources, make_volume, submit_request

SENTINEL = "sentinel-secret-value-do-not-leak-1937"
KEY = base64.b64encode(b"S" * 32).decode()


@pytest.fixture(autouse=True)
def secrets_enabled(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", True)
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", f"test1:{KEY}")
    monkeypatch.setattr(settings, "batch_jobs_allowed_user_ids", "")
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)


async def make_secret(db_session, user, *, template_id=None, value=SENTINEL, name="db-pass"):
    return await WorkloadSecretService(db_session).create_secret(
        user, name=name, value=value, environment_template_id=template_id
    )


@pytest.mark.asyncio
async def test_create_rotate_revoke_metadata_only(db_session, test_user):
    service = WorkloadSecretService(db_session)
    created = await make_secret(db_session, test_user)
    assert created.status == "active"
    assert created.current_version == 1
    listed = await service.list_secrets(test_user)
    fetched = await service.get_secret(test_user, created.id)
    version_row = await db_session.scalar(
        select(WorkloadSecretVersion).where(WorkloadSecretVersion.secret_id == created.id)
    )
    for payload in (created, fetched, *listed):
        dumped = json.dumps(payload.model_dump(mode="json"))
        assert SENTINEL not in dumped
        assert version_row.ciphertext not in dumped

    rotated = await service.rotate_secret(test_user, created.id, value="rotated-value")
    assert rotated.current_version == 2
    assert "rotated-value" not in json.dumps(rotated.model_dump(mode="json"))

    revoked = await service.revoke_secret(test_user, created.id)
    assert revoked.status == "revoked"
    # Revoke is idempotent; rotation of a revoked secret is refused.
    assert (await service.revoke_secret(test_user, created.id)).status == "revoked"
    with pytest.raises(SecretError) as excinfo:
        await service.rotate_secret(test_user, created.id, value="nope")
    assert excinfo.value.code == "secret_revoked"


@pytest.mark.asyncio
async def test_foreign_secret_is_indistinguishable(db_session, test_user):
    created = await make_secret(db_session, test_user)
    other = User(
        id=uuid.uuid4(),
        username=f"other-{uuid.uuid4().hex[:8]}",
        email=f"other-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        is_active=True,
        is_verified=True,
    )
    db_session.add(other)
    await db_session.flush()
    with pytest.raises(SecretError) as foreign:
        await WorkloadSecretService(db_session).get_secret(other, created.id)
    with pytest.raises(SecretError) as missing:
        await WorkloadSecretService(db_session).get_secret(other, uuid.uuid4())
    assert foreign.value.code == missing.value.code == "secret_not_found"
    assert foreign.value.status_code == missing.value.status_code == 404


@pytest.mark.asyncio
async def test_submit_pins_version_and_detail_is_metadata_only(db_session, test_user):
    template, revision, plan, volume = await make_resources(db_session, test_user)
    secret = await make_secret(db_session, test_user, template_id=template.id)
    service = BatchJobService(db_session)
    detail = await service.submit(
        test_user,
        "secret-submit-1",
        submit_request(revision, plan, volume, secret_id=secret.id),
    )
    assert detail.secret is not None
    assert detail.secret.id == secret.id
    assert detail.secret.name == "db-pass"
    assert detail.secret.version == 1
    assert detail.secret.state == USE_AUTHORIZED

    use = await db_session.scalar(
        select(BatchJobSecretUse).where(BatchJobSecretUse.job_id == detail.id)
    )
    assert use is not None and use.secret_version == 1

    # Marker-leak scan: sentinel appears in no job-facing payload or audit row.
    payload = json.dumps(detail.model_dump(mode="json"))
    assert SENTINEL not in payload
    job_row = await db_session.get(BatchJob, detail.id)
    assert SENTINEL not in json.dumps(job_row.revision_snapshot, default=str)
    assert SENTINEL not in json.dumps(job_row.plan_snapshot, default=str)
    assert SENTINEL not in json.dumps(job_row.volume_snapshot, default=str)
    assert SENTINEL not in str(use.__dict__)
    audits = (
        await db_session.scalars(select(ActivityLog).where(ActivityLog.target_id == secret.id))
    ).all()
    assert audits
    assert any(row.action == "workload_secret.use_authorized" for row in audits)
    assert SENTINEL not in json.dumps([row.to_dict() for row in audits], default=str)
    logs = await service.logs(test_user, detail.id)
    assert SENTINEL not in (logs.text or "")


@pytest.mark.asyncio
async def test_rotation_after_submit_keeps_pinned_replay(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    secret = await make_secret(db_session, test_user)
    service = BatchJobService(db_session)
    request = submit_request(revision, plan, volume, secret_id=secret.id)
    first = await service.submit(test_user, "secret-replay-1", request)
    await WorkloadSecretService(db_session).rotate_secret(test_user, secret.id, value="newer-value")
    # Fingerprint carries only the logical id: same key+payload replays the
    # original pin even though the secret has since rotated.
    replay = await service.submit(test_user, "secret-replay-1", request)
    assert replay.replayed is True
    assert replay.id == first.id
    assert replay.secret is not None and replay.secret.version == 1


@pytest.mark.asyncio
async def test_cross_owner_and_missing_secret_submit_indistinguishable(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    owner_secret = await make_secret(db_session, test_user)
    other = User(
        id=uuid.uuid4(),
        username=f"other-{uuid.uuid4().hex[:8]}",
        email=f"other-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        is_active=True,
        is_verified=True,
    )
    db_session.add(other)
    await db_session.flush()
    other_volume = await make_volume(db_session, other)
    service = BatchJobService(db_session)
    errors = []
    for secret_id in (owner_secret.id, uuid.uuid4()):
        with pytest.raises(JobError) as excinfo:
            await service.submit(
                other,
                f"cross-{uuid.uuid4().hex[:8]}",
                submit_request(revision, plan, other_volume, secret_id=secret_id),
            )
        errors.append(excinfo.value)
    assert [(e.code, e.status_code, e.field) for e in errors] == [
        ("secret_unavailable", 422, "secret_id")
    ] * 2


@pytest.mark.asyncio
async def test_revoked_and_out_of_scope_secret_submit_rejected(db_session, test_user):
    template, revision, plan, volume = await make_resources(db_session, test_user)
    revoked = await make_secret(db_session, test_user, name="revoked-one")
    await WorkloadSecretService(db_session).revoke_secret(test_user, revoked.id)
    service = BatchJobService(db_session)
    with pytest.raises(JobError) as excinfo:
        await service.submit(
            test_user,
            "revoked-submit",
            submit_request(revision, plan, volume, secret_id=revoked.id),
        )
    assert excinfo.value.code == "secret_unavailable"
    assert excinfo.value.status_code == 422


@pytest.mark.asyncio
async def test_template_scope_mismatch_rejected(db_session, test_user):
    template, revision, plan, volume = await make_resources(db_session, test_user)
    _, other_revision, _, _ = await make_resources(db_session, test_user)
    scoped = await make_secret(db_session, test_user, template_id=template.id)
    service = BatchJobService(db_session)
    with pytest.raises(JobError) as excinfo:
        await service.submit(
            test_user,
            "scope-mismatch",
            submit_request(other_revision, plan, volume, secret_id=scoped.id),
        )
    assert excinfo.value.code == "secret_unavailable"
    assert excinfo.value.field == "secret_id"


@pytest.mark.asyncio
async def test_secret_submit_without_keys_is_503(db_session, test_user, monkeypatch):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", "")
    service = BatchJobService(db_session)
    with pytest.raises(JobError) as excinfo:
        await service.submit(
            test_user,
            "no-keys",
            submit_request(revision, plan, volume, secret_id=uuid.uuid4()),
        )
    assert excinfo.value.code == "secret_unavailable"
    assert excinfo.value.status_code == 503
    capabilities = await service.capabilities(test_user)
    assert capabilities.secrets_enabled is False


@pytest.mark.asyncio
async def test_capabilities_report_secrets_enabled(db_session, test_user):
    capabilities = await BatchJobService(db_session).capabilities(test_user)
    assert capabilities.secrets_enabled is True


@pytest.mark.asyncio
async def test_clone_inherits_secret_pin(db_session, test_user):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    secret = await make_secret(db_session, test_user)
    service = BatchJobService(db_session)
    first = await service.submit(
        test_user,
        "clone-src",
        submit_request(revision, plan, volume, secret_id=secret.id),
    )
    cloned = await service.clone(test_user, first.id)
    assert cloned.id != first.id
    assert cloned.secret is not None
    assert cloned.secret.id == secret.id
    assert cloned.secret.version == 1


@pytest.mark.asyncio
async def test_oversized_value_rejected(db_session, test_user):
    with pytest.raises(SecretError) as excinfo:
        await make_secret(db_session, test_user, value="x" * 8193)
    assert excinfo.value.code == "invalid_request"
    assert excinfo.value.field == "value"
