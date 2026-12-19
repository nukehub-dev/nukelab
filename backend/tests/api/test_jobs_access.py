# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Scoped API-token access, bulk cancel, and clone for owner batch jobs."""

import secrets
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.api.auth import get_password_hash
from app.config import settings
from app.core.time_utils import utc_now
from app.models.activity_log import ActivityLog
from app.models.api_token import ApiToken
from app.models.batch_job import BatchJob
from app.models.user import User
from tests.services.test_batch_job_service import (
    make_resources,
    make_volume,
    stored_job,
    submit_request,
)


def auth(token, idempotency_key=None):
    headers = {"Authorization": f"Bearer {token}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


@pytest.fixture
def enabled_jobs(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    return settings


async def make_scoped_token(db_session, user, scopes):
    raw_token = f"nukelab_{secrets.token_urlsafe(32)}"
    token = ApiToken(
        user_id=user.id,
        name=f"scoped-{uuid.uuid4().hex[:8]}",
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


@pytest.mark.asyncio
async def test_scoped_token_scope_matrix_and_jwt_bypass(
    client, db_session, test_user, user_token, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    body = submit_request(revision, plan, volume).model_dump(mode="json")

    read_token = await make_scoped_token(db_session, test_user, ["jobs:read"])
    submit_token = await make_scoped_token(db_session, test_user, ["jobs:submit"])
    cancel_token = await make_scoped_token(db_session, test_user, ["jobs:cancel"])
    no_scope_token = await make_scoped_token(db_session, test_user, ["servers:read"])

    # Read scope: capabilities/detail/list pass, submit and cancel do not.
    assert (await client.get("/api/jobs/capabilities", headers=auth(read_token))).status_code == 200
    denied_submit = await client.post(
        "/api/jobs", headers=auth(read_token, "matrix-read-submit"), json=body
    )
    assert denied_submit.status_code == 403
    assert "jobs:submit" in denied_submit.json()["detail"]

    # No jobs scope at all.
    assert (
        await client.get("/api/jobs/capabilities", headers=auth(no_scope_token))
    ).status_code == 403

    # Submit scope creates the job but cannot read it back.
    created = await client.post(
        "/api/jobs", headers=auth(submit_token, "matrix-submit-key"), json=body
    )
    assert created.status_code == 202
    job_id = created.json()["id"]
    assert (await client.get(f"/api/jobs/{job_id}", headers=auth(submit_token))).status_code == 403
    assert (await client.get(f"/api/jobs/{job_id}", headers=auth(read_token))).status_code == 200
    assert (
        await client.get(f"/api/jobs/{job_id}/logs", headers=auth(read_token))
    ).status_code == 200
    assert (
        await client.get("/api/jobs/eligible-revisions", headers=auth(read_token))
    ).status_code == 200

    # JWT callers bypass scopes entirely.
    assert (await client.get(f"/api/jobs/{job_id}", headers=auth(user_token))).status_code == 200

    # Cancel scope: read/submit tokens are refused, cancel token succeeds.
    assert (
        await client.post(f"/api/jobs/{job_id}/cancel", headers=auth(read_token))
    ).status_code == 403
    assert (
        await client.post(f"/api/jobs/{job_id}/cancel", headers=auth(submit_token))
    ).status_code == 403
    cancelled = await client.post(f"/api/jobs/{job_id}/cancel", headers=auth(cancel_token))
    assert cancelled.status_code == 200
    assert cancelled.json()["state"] == "cancelled"


@pytest.mark.asyncio
async def test_scoped_token_cannot_cross_owner_or_reach_admin(
    client, db_session, test_user, admin_user, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = await make_foreign_user(db_session)
    foreign_volume = await make_volume(db_session, foreign)
    foreign_job = stored_job(
        foreign,
        revision,
        plan,
        foreign_volume,
        created_at=utc_now(),
        name="Foreign job",
    )
    db_session.add(foreign_job)
    await db_session.commit()
    foreign_job_id = foreign_job.id

    read_token = await make_scoped_token(db_session, test_user, ["jobs:read"])
    cancel_token = await make_scoped_token(db_session, test_user, ["jobs:cancel"])
    submit_token = await make_scoped_token(db_session, test_user, ["jobs:submit"])

    # Owner scoping is unchanged for tokens: foreign ids are 404, not 403 leaks.
    assert (
        await client.get(f"/api/jobs/{foreign_job_id}", headers=auth(read_token))
    ).status_code == 404
    assert (
        await client.post(f"/api/jobs/{foreign_job_id}/cancel", headers=auth(cancel_token))
    ).status_code == 404
    assert (
        await client.post(f"/api/jobs/{foreign_job_id}/clone", headers=auth(submit_token), json={})
    ).status_code == 404

    # Admin jobs remain JWT-only even for an admin's scoped token.
    admin_scoped = await make_scoped_token(
        db_session, admin_user, ["jobs:read", "jobs:submit", "jobs:cancel"]
    )
    assert (await client.get("/api/admin/jobs", headers=auth(admin_scoped))).status_code == 403
    bulk = await client.post(
        "/api/admin/jobs/bulk-cancel",
        headers=auth(admin_scoped),
        json={"job_ids": [str(foreign_job_id)], "reason": "operator bulk probe reason"},
    )
    assert bulk.status_code == 403


@pytest.mark.asyncio
async def test_owner_bulk_cancel_mixed_outcomes_and_dedupe(
    client, db_session, test_user, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    foreign = await make_foreign_user(db_session)
    foreign_volume = await make_volume(db_session, foreign)
    base = utc_now()
    queued = stored_job(test_user, revision, plan, volume, created_at=base, name="Queued bulk")
    running = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=1),
        state="running",
        name="Running bulk",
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
        name="Recovery bulk",
        reason_code="recovery_required",
    )
    foreign_job = stored_job(
        foreign,
        revision,
        plan,
        foreign_volume,
        created_at=base + timedelta(seconds=3),
        name="Foreign bulk",
    )
    unknown_id = uuid.uuid4()
    db_session.add_all([queued, running, recovery, foreign_job])
    await db_session.commit()
    queued_id, running_id, recovery_id, foreign_id = (
        queued.id,
        running.id,
        recovery.id,
        foreign_job.id,
    )

    cancel_token = await make_scoped_token(db_session, test_user, ["jobs:cancel"])
    response = await client.post(
        "/api/jobs/bulk-cancel",
        headers=auth(cancel_token),
        json={
            "job_ids": [
                str(queued_id),
                str(queued_id),
                str(running_id),
                str(recovery_id),
                str(foreign_id),
                str(unknown_id),
            ]
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 5
    assert payload["success_count"] == 2
    assert payload["failure_count"] == 3
    by_id = {item["job_id"]: item for item in payload["results"]}
    assert by_id[str(queued_id)] == {
        "job_id": str(queued_id),
        "status": "ok",
        "error": None,
        "outcome": "cancelled",
    }
    assert by_id[str(running_id)]["status"] == "ok"
    assert by_id[str(running_id)]["outcome"] == "cancellation_requested"
    assert by_id[str(recovery_id)]["status"] == "failed"
    assert by_id[str(recovery_id)]["error"] == "job_not_cancellable"
    assert by_id[str(foreign_id)]["error"] == "job_not_found"
    assert by_id[str(unknown_id)]["error"] == "job_not_found"

    assert (await db_session.get(BatchJob, queued_id, populate_existing=True)).state == "cancelled"
    assert (
        await db_session.get(BatchJob, running_id, populate_existing=True)
    ).state == "cancelling"
    row = await db_session.get(BatchJob, recovery_id, populate_existing=True)
    assert row.state == "recovery_required"


@pytest.mark.asyncio
async def test_owner_bulk_cancel_bounds_and_scope(
    client, db_session, test_user, user_token, enabled_jobs
):
    read_token = await make_scoped_token(db_session, test_user, ["jobs:read"])
    denied = await client.post(
        "/api/jobs/bulk-cancel", headers=auth(read_token), json={"job_ids": [str(uuid.uuid4())]}
    )
    assert denied.status_code == 403

    empty = await client.post(
        "/api/jobs/bulk-cancel", headers=auth(user_token), json={"job_ids": []}
    )
    assert empty.status_code == 422

    too_many = await client.post(
        "/api/jobs/bulk-cancel",
        headers=auth(user_token),
        json={"job_ids": [str(uuid.uuid4()) for _ in range(51)]},
    )
    assert too_many.status_code == 422


@pytest.mark.asyncio
async def test_admin_bulk_cancel_mixed_outcomes_with_per_job_audit(
    client, db_session, test_user, admin_token, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    base = utc_now()
    queued = stored_job(test_user, revision, plan, volume, created_at=base, name="Admin queued")
    running = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=1),
        state="running",
        name="Admin running",
        reason_code=None,
        started_at=base,
        reservation_active=True,
    )
    recovery = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=base + timedelta(seconds=2),
        state="recovery_required",
        name="Admin recovery",
        reason_code="recovery_required",
        reservation_active=True,
    )
    unknown_id = uuid.uuid4()
    db_session.add_all([queued, running, recovery])
    await db_session.commit()
    queued_id, running_id, recovery_id = queued.id, running.id, recovery.id
    reason = "operator bulk cancellation reason"

    response = await client.post(
        "/api/admin/jobs/bulk-cancel",
        headers=auth(admin_token),
        json={
            "job_ids": [
                str(queued_id),
                str(running_id),
                str(recovery_id),
                str(unknown_id),
                str(queued_id),
            ],
            "reason": reason,
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 4
    assert payload["success_count"] == 2
    assert payload["failure_count"] == 2
    by_id = {item["job_id"]: item for item in payload["results"]}
    assert by_id[str(queued_id)]["status"] == "ok"
    assert by_id[str(queued_id)]["outcome"] == "cancelled"
    assert by_id[str(running_id)]["status"] == "ok"
    assert by_id[str(running_id)]["outcome"] == "cancellation_requested"
    assert by_id[str(recovery_id)]["status"] == "failed"
    assert by_id[str(recovery_id)]["error"] == "job_not_cancellable"
    assert by_id[str(unknown_id)]["error"] == "job_not_found"

    assert (await db_session.get(BatchJob, queued_id, populate_existing=True)).state == "cancelled"
    running_row = await db_session.get(BatchJob, running_id, populate_existing=True)
    assert running_row.state == "cancelling"
    assert running_row.reservation_active is True
    assert (
        await db_session.get(BatchJob, recovery_id, populate_existing=True)
    ).state == "recovery_required"

    for job_id in (queued_id, running_id, recovery_id, unknown_id):
        logs = (
            await db_session.scalars(
                select(ActivityLog)
                .where(ActivityLog.target_id == str(job_id))
                .order_by(ActivityLog.created_at, ActivityLog.id)
            )
        ).all()
        assert len(logs) == 1, job_id
        assert logs[0].details["reason"] == reason


@pytest.mark.asyncio
async def test_admin_bulk_cancel_validation_and_permission(
    client, db_session, test_user, admin_token, user_token, enabled_jobs
):
    job_id = str(uuid.uuid4())
    assert (
        await client.post(
            "/api/admin/jobs/bulk-cancel",
            headers=auth(user_token),
            json={"job_ids": [job_id], "reason": "regular user must not bulk cancel"},
        )
    ).status_code == 403

    short_reason = await client.post(
        "/api/admin/jobs/bulk-cancel",
        headers=auth(admin_token),
        json={"job_ids": [job_id], "reason": "short"},
    )
    assert short_reason.status_code == 422

    too_many = await client.post(
        "/api/admin/jobs/bulk-cancel",
        headers=auth(admin_token),
        json={
            "job_ids": [str(uuid.uuid4()) for _ in range(51)],
            "reason": "operator bulk cancellation reason",
        },
    )
    assert too_many.status_code == 422


@pytest.mark.asyncio
async def test_clone_happy_path_and_overrides(client, db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    source = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=utc_now(),
        state="succeeded",
        name="Original run",
        reason_code=None,
        outcome_code="succeeded",
        finished_at=utc_now(),
    )
    source.argv = ["python", "/work/input.py"]
    db_session.add(source)
    await db_session.commit()
    source_id, revision_id, plan_id, volume_id = source.id, revision.id, plan.id, volume.id

    submit_token = await make_scoped_token(db_session, test_user, ["jobs:submit"])
    created = await client.post(f"/api/jobs/{source_id}/clone", headers=auth(submit_token), json={})
    assert created.status_code == 202
    detail = created.json()
    assert detail["id"] != str(source_id)
    assert detail["state"] == "queued"
    assert detail["name"] == "Original run"
    assert detail["argv"] == ["python", "/work/input.py"]
    assert detail["environment"]["revision_id"] == str(revision_id)
    assert detail["plan"]["id"] == str(plan_id)
    assert detail["volume"]["id"] == str(volume_id)
    assert detail["limits"]["max_runtime_seconds"] == 1800

    overridden = await client.post(
        f"/api/jobs/{source_id}/clone",
        headers=auth(submit_token, "clone-override-key"),
        json={"argv": ["python", "/work/other.py"], "max_runtime_seconds": 120},
    )
    assert overridden.status_code == 202
    assert overridden.json()["id"] not in (detail["id"], str(source_id))
    assert overridden.json()["argv"] == ["python", "/work/other.py"]
    assert overridden.json()["limits"]["max_runtime_seconds"] == 120

    # Same idempotency key replays the cloned job instead of creating another.
    replay = await client.post(
        f"/api/jobs/{source_id}/clone",
        headers=auth(submit_token, "clone-override-key"),
        json={"argv": ["python", "/work/other.py"], "max_runtime_seconds": 120},
    )
    assert replay.status_code == 200
    assert replay.json()["replayed"] is True
    assert replay.json()["id"] == overridden.json()["id"]


@pytest.mark.asyncio
async def test_clone_refuses_recovery_required(client, db_session, test_user, enabled_jobs):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    source = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=utc_now(),
        state="recovery_required",
        name="Recovery source",
        reason_code="recovery_required",
    )
    db_session.add(source)
    await db_session.commit()
    source_id = source.id

    submit_token = await make_scoped_token(db_session, test_user, ["jobs:submit"])
    response = await client.post(
        f"/api/jobs/{source_id}/clone", headers=auth(submit_token), json={}
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "recovery_required"
    # No new job was created for this owner beyond the stored source.
    rows = (
        await db_session.scalars(select(BatchJob).where(BatchJob.user_id == test_user.id))
    ).all()
    assert [row.id for row in rows] == [source_id]


@pytest.mark.asyncio
async def test_clone_revalidates_revoked_revision_and_stale_plan(
    client, db_session, test_user, enabled_jobs
):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    source = stored_job(
        test_user,
        revision,
        plan,
        volume,
        created_at=utc_now(),
        state="succeeded",
        name="Stale source",
        reason_code=None,
        outcome_code="succeeded",
        finished_at=utc_now(),
    )
    db_session.add(source)
    await db_session.commit()
    source_id = source.id
    submit_token = await make_scoped_token(db_session, test_user, ["jobs:submit"])

    revision.revoked = True
    await db_session.commit()
    revoked = await client.post(f"/api/jobs/{source_id}/clone", headers=auth(submit_token), json={})
    assert revoked.status_code == 422
    assert revoked.json()["detail"]["code"] == "revision_unavailable"

    revision.revoked = False
    plan.is_active = False
    await db_session.commit()
    stale_plan = await client.post(
        f"/api/jobs/{source_id}/clone", headers=auth(submit_token), json={}
    )
    assert stale_plan.status_code == 422
    assert stale_plan.json()["detail"]["code"] == "plan_unavailable"
