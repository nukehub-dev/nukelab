# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Saved job templates: owner CRUD, token scopes, validation parity with submit."""

import base64
import secrets as pysecrets
import uuid

import pytest

from app.api.auth import get_password_hash
from app.config import settings
from app.models.api_token import ApiToken
from app.models.user import User
from app.services.workload_secret_service import WorkloadSecretService
from tests.services.test_batch_job_service import (
    make_plan,
    make_resources,
    make_volume,
    submit_request,
)

SENTINEL = "template-secret-sentinel-42"
KEY = base64.b64encode(b"T" * 32).decode()


def auth(token, idempotency_key=None):
    headers = {"Authorization": f"Bearer {token}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


@pytest.fixture
def enabled_jobs(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_allowed_user_ids", "")
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    return settings


@pytest.fixture
def secrets_on(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", True)
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", f"tmpl1:{KEY}")


async def make_scoped_token(db_session, user, scopes):
    raw_token = f"nukelab_{pysecrets.token_urlsafe(32)}"
    token = ApiToken(
        user_id=user.id,
        name=f"template-{uuid.uuid4().hex[:8]}",
        token_hash=get_password_hash(raw_token),
        token_prefix=raw_token[:16],
        scopes=scopes,
        is_active=True,
    )
    db_session.add(token)
    await db_session.commit()
    return raw_token


async def make_foreign_user(db_session):
    foreign = User(
        username=f"foreign-{uuid.uuid4().hex[:8]}",
        email=f"foreign-{uuid.uuid4().hex[:8]}@example.test",
        role="user",
        is_active=True,
        is_verified=True,
    )
    db_session.add(foreign)
    await db_session.flush()
    return foreign


def template_body(revision, plan, volume, **overrides):
    body = {
        "name": "Nightly checksum",
        "revision_id": str(revision.id),
        "plan_id": str(plan.id),
        "volume_id": str(volume.id),
        "argv": ["python", "/work/input.py", "--checksum"],
        "max_runtime_seconds": 600,
        "outputs": ["results/out.json"],
        "input_volumes": [],
        "retry_policy": {"max_attempts": 2, "backoff_base_seconds": 30, "backoff_cap_seconds": 300},
        "secret_id": None,
    }
    body.update(overrides)
    return body


async def create_template(client, token, revision, plan, volume, **overrides):
    return await client.post(
        "/api/jobs/templates",
        headers=auth(token),
        json=template_body(revision, plan, volume, **overrides),
    )


@pytest.mark.asyncio
async def test_template_crud_happy_path(client, db_session, test_user, user_token, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    input_volume = await make_volume(db_session, test_user)
    await db_session.commit()
    body = template_body(
        revision,
        plan,
        volume,
        input_volumes=[{"volume_id": str(input_volume.id), "mount_path": "inputs/dataset"}],
    )

    created = await client.post("/api/jobs/templates", headers=auth(user_token), json=body)
    assert created.status_code == 201
    detail = created.json()
    template_id = detail["id"]
    assert detail["owner_id"] == str(test_user.id)
    assert detail["name"] == "Nightly checksum"
    assert detail["revision_id"] == str(revision.id)
    assert detail["plan_id"] == str(plan.id)
    assert detail["volume_id"] == str(volume.id)
    assert detail["argv"] == ["python", "/work/input.py", "--checksum"]
    assert detail["max_runtime_seconds"] == 600
    assert detail["outputs"] == ["results/out.json"]
    assert detail["input_volumes"] == [
        {"volume_id": str(input_volume.id), "mount_path": "inputs/dataset"}
    ]
    assert detail["retry_policy"] == {
        "max_attempts": 2,
        "backoff_base_seconds": 30,
        "backoff_cap_seconds": 300,
    }
    assert detail["secret_id"] is None
    # Templates are timeless: scheduling is never stored on them.
    assert "scheduled_for" not in detail

    listed = await client.get("/api/jobs/templates", headers=auth(user_token))
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["items"]] == [template_id]

    fetched = await client.get(f"/api/jobs/templates/{template_id}", headers=auth(user_token))
    assert fetched.status_code == 200
    assert fetched.json()["id"] == template_id

    updated = await client.put(
        f"/api/jobs/templates/{template_id}",
        headers=auth(user_token),
        json={"name": "Nightly checksum v2", "argv": ["python", "/work/other.py"]},
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "Nightly checksum v2"
    assert updated.json()["argv"] == ["python", "/work/other.py"]
    # Untouched fields survive a partial update.
    assert updated.json()["outputs"] == ["results/out.json"]
    assert updated.json()["input_volumes"] == body["input_volumes"]

    deleted = await client.delete(f"/api/jobs/templates/{template_id}", headers=auth(user_token))
    assert deleted.status_code == 200
    gone = await client.get(f"/api/jobs/templates/{template_id}", headers=auth(user_token))
    assert gone.status_code == 404
    assert gone.json()["detail"]["code"] == "job_template_not_found"
    assert (await client.get("/api/jobs/templates", headers=auth(user_token))).json()["items"] == []


@pytest.mark.asyncio
async def test_template_foreign_owner_is_404_everywhere(
    client, db_session, test_user, user_token, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    created = await create_template(client, user_token, revision, plan, volume)
    assert created.status_code == 201
    template_id = created.json()["id"]

    foreign = await make_foreign_user(db_session)
    await db_session.commit()
    foreign_token = await make_scoped_token(db_session, foreign, ["jobs:read", "jobs:submit"])

    assert (
        await client.get(f"/api/jobs/templates/{template_id}", headers=auth(foreign_token))
    ).status_code == 404
    assert (
        await client.put(
            f"/api/jobs/templates/{template_id}",
            headers=auth(foreign_token),
            json={"name": "Hijacked"},
        )
    ).status_code == 404
    assert (
        await client.delete(f"/api/jobs/templates/{template_id}", headers=auth(foreign_token))
    ).status_code == 404
    listed = await client.get("/api/jobs/templates", headers=auth(foreign_token))
    assert listed.json()["items"] == []
    # The owner's copy is untouched.
    assert (
        await client.get(f"/api/jobs/templates/{template_id}", headers=auth(user_token))
    ).status_code == 200


@pytest.mark.asyncio
async def test_template_token_scope_matrix_and_jwt_bypass(
    client, db_session, test_user, user_token, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    body = template_body(revision, plan, volume)

    read_token = await make_scoped_token(db_session, test_user, ["jobs:read"])
    submit_token = await make_scoped_token(db_session, test_user, ["jobs:submit"])
    no_scope_token = await make_scoped_token(db_session, test_user, ["servers:read"])

    # Read scope lists but cannot create.
    assert (await client.get("/api/jobs/templates", headers=auth(read_token))).status_code == 200
    denied = await client.post("/api/jobs/templates", headers=auth(read_token), json=body)
    assert denied.status_code == 403
    assert "jobs:submit" in denied.json()["detail"]

    # No jobs scope at all.
    assert (
        await client.get("/api/jobs/templates", headers=auth(no_scope_token))
    ).status_code == 403

    # Submit scope creates but cannot read back.
    created = await client.post("/api/jobs/templates", headers=auth(submit_token), json=body)
    assert created.status_code == 201
    template_id = created.json()["id"]
    assert (
        await client.get(f"/api/jobs/templates/{template_id}", headers=auth(submit_token))
    ).status_code == 403
    assert (
        await client.get(f"/api/jobs/templates/{template_id}", headers=auth(read_token))
    ).status_code == 200
    # Mutations (update/delete) also require the submit scope.
    assert (
        await client.put(
            f"/api/jobs/templates/{template_id}", headers=auth(read_token), json={"name": "Nope"}
        )
    ).status_code == 403
    assert (
        await client.delete(f"/api/jobs/templates/{template_id}", headers=auth(read_token))
    ).status_code == 403

    # JWT bypasses scopes but keeps owner rules.
    assert (
        await client.get(f"/api/jobs/templates/{template_id}", headers=auth(user_token))
    ).status_code == 200


@pytest.mark.asyncio
async def test_template_name_conflict_409_and_owner_scoping(
    client, db_session, test_user, user_token, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    first = await create_template(client, user_token, revision, plan, volume)
    assert first.status_code == 201

    duplicate = await create_template(client, user_token, revision, plan, volume)
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "job_template_name_conflict"
    assert duplicate.json()["detail"]["field"] == "name"

    # The same name under a different owner is fine.
    foreign = await make_foreign_user(db_session)
    _, foreign_revision, foreign_plan, foreign_volume = await make_resources(db_session, foreign)
    await db_session.commit()
    foreign_token = await make_scoped_token(db_session, foreign, ["jobs:read", "jobs:submit"])
    foreign_created = await create_template(
        client, foreign_token, foreign_revision, foreign_plan, foreign_volume
    )
    assert foreign_created.status_code == 201

    # Renaming onto an existing own name conflicts too.
    second = await create_template(
        client, user_token, revision, plan, volume, name="Second template"
    )
    assert second.status_code == 201
    renamed = await client.put(
        f"/api/jobs/templates/{second.json()['id']}",
        headers=auth(user_token),
        json={"name": "Nightly checksum"},
    )
    assert renamed.status_code == 409
    assert renamed.json()["detail"]["code"] == "job_template_name_conflict"


@pytest.mark.asyncio
async def test_template_create_validation_parity_with_submit(
    client, db_session, test_user, user_token, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = await make_foreign_user(db_session)
    foreign_volume = await make_volume(db_session, foreign)
    input_volume = await make_volume(db_session, test_user)
    await db_session.commit()

    cases = [
        # (overrides, expected status, expected code or None for schema 422s)
        ({"revision_id": str(uuid.uuid4())}, 422, "revision_unavailable"),
        ({"plan_id": str(uuid.uuid4())}, 422, "plan_unavailable"),
        ({"volume_id": str(foreign_volume.id)}, 422, "volume_unavailable"),
        ({"volume_id": str(uuid.uuid4())}, 422, "volume_unavailable"),
        ({"argv": []}, 422, "invalid_request"),
        ({"argv": ["python", "/work/x.py"] * 100}, 422, None),
        ({"outputs": ["../escape.json"]}, 422, None),
        ({"outputs": ["/absolute.json"]}, 422, None),
        (
            {"input_volumes": [{"volume_id": str(volume.id), "mount_path": "inputs/self"}]},
            422,
            "invalid_request",
        ),
        (
            {
                "input_volumes": [
                    {"volume_id": str(input_volume.id), "mount_path": "inputs/dup"},
                    {"volume_id": str(input_volume.id), "mount_path": "inputs/dup"},
                ]
            },
            422,
            "invalid_request",
        ),
        (
            {"input_volumes": [{"volume_id": str(input_volume.id), "mount_path": "work/data"}]},
            422,
            None,
        ),
        (
            {"input_volumes": [{"volume_id": str(uuid.uuid4()), "mount_path": "inputs/missing"}]},
            422,
            "volume_unavailable",
        ),
        ({"max_runtime_seconds": 10}, 422, "runtime_too_long"),
        ({"retry_policy": {"max_attempts": 99}}, 422, None),
        ({"name": "   "}, 422, "invalid_request"),
    ]
    for overrides, status, code in cases:
        response = await create_template(client, user_token, revision, plan, volume, **overrides)
        assert response.status_code == status, (overrides, response.text)
        if code is not None:
            assert response.json()["detail"]["code"] == code, overrides

    # Nothing invalid was persisted.
    listed = await client.get("/api/jobs/templates", headers=auth(user_token))
    assert listed.json()["items"] == []


@pytest.mark.asyncio
async def test_template_create_rejects_stale_plan_volume_and_revision(
    client, db_session, test_user, user_token, enabled_jobs
):
    template, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()

    plan.is_active = False
    await db_session.commit()
    inactive_plan = await create_template(client, user_token, revision, plan, volume)
    assert inactive_plan.status_code == 422
    assert inactive_plan.json()["detail"]["code"] == "plan_unavailable"
    plan.is_active = True
    await db_session.commit()

    job_only_plan = await make_plan(db_session)
    job_only_plan.allow_batch_jobs = False
    await db_session.commit()
    not_job_plan = await create_template(client, user_token, revision, job_only_plan, volume)
    assert not_job_plan.status_code == 422
    assert not_job_plan.json()["detail"]["code"] == "plan_unavailable"

    # A paid plan while paid batch jobs are off follows the submit rule.
    paid_plan = await make_plan(db_session, cost_per_hour=10)
    await db_session.commit()
    paid = await create_template(client, user_token, revision, paid_plan, volume)
    assert paid.status_code == 422
    assert paid.json()["detail"]["code"] == "paid_plan_unsupported"

    volume.status = "deleting"
    await db_session.commit()
    busy = await create_template(client, user_token, revision, plan, volume)
    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "volume_busy"
    volume.status = "active"
    revision.revoked = True
    await db_session.commit()
    revoked = await create_template(client, user_token, revision, plan, volume)
    assert revoked.status_code == 422
    assert revoked.json()["detail"]["code"] == "revision_unavailable"
    revision.revoked = False
    template.is_active = False
    await db_session.commit()
    inactive_env = await create_template(client, user_token, revision, plan, volume)
    assert inactive_env.status_code == 422
    assert inactive_env.json()["detail"]["code"] == "revision_unavailable"


@pytest.mark.asyncio
async def test_template_update_revalidates_choices(
    client, db_session, test_user, user_token, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = await make_foreign_user(db_session)
    foreign_volume = await make_volume(db_session, foreign)
    await db_session.commit()
    created = await create_template(client, user_token, revision, plan, volume)
    assert created.status_code == 201
    template_id = created.json()["id"]

    bad_updates = [
        ({"revision_id": str(uuid.uuid4())}, "revision_unavailable"),
        ({"plan_id": str(uuid.uuid4())}, "plan_unavailable"),
        ({"volume_id": str(foreign_volume.id)}, "volume_unavailable"),
        ({"argv": []}, "invalid_request"),
        ({"max_runtime_seconds": 10}, "runtime_too_long"),
    ]
    for payload, code in bad_updates:
        response = await client.put(
            f"/api/jobs/templates/{template_id}", headers=auth(user_token), json=payload
        )
        assert response.status_code == 422, (payload, response.text)
        assert response.json()["detail"]["code"] == code

    bad_outputs = await client.put(
        f"/api/jobs/templates/{template_id}",
        headers=auth(user_token),
        json={"outputs": ["../escape.json"]},
    )
    assert bad_outputs.status_code == 422

    # Moving the output volume under a stored input mount is refused.
    input_volume = await make_volume(db_session, test_user)
    await db_session.commit()
    with_input = await client.put(
        f"/api/jobs/templates/{template_id}",
        headers=auth(user_token),
        json={
            "input_volumes": [{"volume_id": str(input_volume.id), "mount_path": "inputs/dataset"}]
        },
    )
    assert with_input.status_code == 200
    clash = await client.put(
        f"/api/jobs/templates/{template_id}",
        headers=auth(user_token),
        json={"volume_id": str(input_volume.id)},
    )
    assert clash.status_code == 422

    # The failed updates left the stored template unchanged.
    current = await client.get(f"/api/jobs/templates/{template_id}", headers=auth(user_token))
    assert current.json()["revision_id"] == str(revision.id)
    assert current.json()["volume_id"] == str(volume.id)
    assert current.json()["argv"] == ["python", "/work/input.py", "--checksum"]


@pytest.mark.asyncio
async def test_template_secret_logical_reference_and_submit_repin(
    client, db_session, test_user, user_token, enabled_jobs, secrets_on
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    secret = await WorkloadSecretService(db_session).create_secret(
        test_user, name="db-pass", value=SENTINEL, environment_template_id=None
    )
    secret_id = secret.id

    created = await create_template(
        client, user_token, revision, plan, volume, secret_id=str(secret_id)
    )
    assert created.status_code == 201
    assert created.json()["secret_id"] == str(secret_id)
    assert SENTINEL not in created.text

    # Unknown secret ids are rejected exactly like submit.
    unknown = await create_template(
        client,
        user_token,
        revision,
        plan,
        volume,
        name="Unknown secret template",
        secret_id=str(uuid.uuid4()),
    )
    assert unknown.status_code == 422
    assert unknown.json()["detail"]["code"] == "secret_unavailable"

    # Rotating re-pins at submit: the template keeps the logical id and the
    # submitted job pins the current version.
    await WorkloadSecretService(db_session).rotate_secret(
        test_user, secret_id, value="rotated-template-value"
    )
    submit_body = submit_request(
        revision, plan, volume, name=created.json()["name"], secret_id=secret_id
    ).model_dump(mode="json")
    submitted = await client.post(
        "/api/jobs", headers=auth(user_token, "template-secret-submit"), json=submit_body
    )
    assert submitted.status_code == 202
    assert submitted.json()["secret"]["id"] == str(secret_id)
    assert submitted.json()["secret"]["version"] == 2
    assert SENTINEL not in submitted.text

    # Revoking after saving leaves the template readable, but submitting
    # from it fails truthfully and creating a new template against the
    # revoked secret is refused at save time.
    await WorkloadSecretService(db_session).revoke_secret(test_user, secret_id)
    fetched = await client.get(
        f"/api/jobs/templates/{created.json()['id']}", headers=auth(user_token)
    )
    assert fetched.status_code == 200
    assert fetched.json()["secret_id"] == str(secret_id)

    revoked_submit = await client.post(
        "/api/jobs",
        headers=auth(user_token, "template-revoked-submit"),
        json=submit_body,
    )
    assert revoked_submit.status_code == 422
    assert revoked_submit.json()["detail"]["code"] == "secret_unavailable"

    revoked_create = await create_template(
        client,
        user_token,
        revision,
        plan,
        volume,
        name="Revoked secret template",
        secret_id=str(secret_id),
    )
    assert revoked_create.status_code == 422
    assert revoked_create.json()["detail"]["code"] == "secret_unavailable"


@pytest.mark.asyncio
async def test_template_payload_submits_as_a_normal_job(
    client, db_session, test_user, user_token, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    input_volume = await make_volume(db_session, test_user)
    await db_session.commit()
    created = await create_template(
        client,
        user_token,
        revision,
        plan,
        volume,
        input_volumes=[{"volume_id": str(input_volume.id), "mount_path": "inputs/dataset"}],
    )
    assert created.status_code == 201
    template = created.json()

    # The dialog prefill is the template payload as a submit request; the
    # normal submit path freezes and validates it.
    submit_body = {
        "name": template["name"],
        "revision_id": template["revision_id"],
        "plan_id": template["plan_id"],
        "volume_id": template["volume_id"],
        "argv": template["argv"],
        "max_runtime_seconds": template["max_runtime_seconds"],
        "outputs": template["outputs"],
        "input_volumes": template["input_volumes"],
        "retry_policy": template["retry_policy"],
        "secret_id": template["secret_id"],
    }
    submitted = await client.post(
        "/api/jobs", headers=auth(user_token, "template-to-job"), json=submit_body
    )
    assert submitted.status_code == 202
    detail = submitted.json()
    assert detail["declared_outputs"] == ["results/out.json"]
    assert detail["retry_policy"]["max_attempts"] == 2
    assert [entry["mount_path"] for entry in detail["input_volumes"]] == ["inputs/dataset"]

    # Clone of that submitted job still works (server-side resubmit path).
    cloned = await client.post(f"/api/jobs/{detail['id']}/clone", headers=auth(user_token), json={})
    assert cloned.status_code == 202
    assert cloned.json()["id"] != detail["id"]
