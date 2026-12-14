# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Explicit fail-closed audit coverage for plan and user admin mutations.

Every mutating admin route in scope must leave exactly one explicit
``ActivityService.record()`` row carrying the actor, the target, and — for
destructive plan actions — the bounded operator reason, all committed in the
same transaction as the mutation. An audit failure must block the mutation
(fault injection mirrors ``test_admin_jobs``).
"""

import uuid

import pytest
from sqlalchemy import select

from app.models.activity_log import ActivityLog
from app.models.server_plan import ServerPlan
from app.models.shared_workspace import SharedWorkspace
from app.models.user import User
from app.services.activity_service import ActivityService

REASON = "operator audit coverage reason"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _plan(db_session, *, slug: str, name: str | None = None, **kwargs) -> ServerPlan:
    defaults = {
        "name": name or slug,
        "slug": slug,
        "cpu_limit": 1,
        "memory_limit": "2g",
        "disk_limit": "10g",
        "cost_per_hour": 1,
        "is_active": True,
        "is_public": False,
        "visible_to_roles": ["user"],
        "allow_servers": True,
        "allow_batch_jobs": False,
    }
    defaults.update(kwargs)
    plan = ServerPlan(**defaults)
    db_session.add(plan)
    await db_session.commit()
    await db_session.refresh(plan)
    return plan


async def _fallback_plan(db_session) -> ServerPlan:
    """Another active, user-usable plan so guards allow deactivation/deletion."""
    return await _plan(
        db_session,
        slug=f"fallback-{uuid.uuid4().hex[:8]}",
        is_public=True,
        visible_to_roles=["user"],
    )


async def _audit_rows(db_session, *, action: str, target_id, actor_id=None) -> list[ActivityLog]:
    conditions = [ActivityLog.action == action, ActivityLog.target_id == target_id]
    if actor_id is not None:
        conditions.append(ActivityLog.actor_id == actor_id)
    result = await db_session.execute(
        select(ActivityLog)
        .where(*conditions)
        .order_by(ActivityLog.created_at, ActivityLog.id)
        .execution_options(populate_existing=True)
    )
    return list(result.scalars().all())


# ─── Plan mutations ───


@pytest.mark.asyncio
async def test_plan_create_writes_explicit_audit(client, admin_token, admin_user, db_session):
    slug = f"audited-create-{uuid.uuid4().hex[:8]}"
    response = await client.post(
        "/api/plans/",
        headers=_auth(admin_token),
        json={
            "name": "Audited Create",
            "slug": slug,
            "cpu_limit": 2,
            "visible_to_roles": ["user"],
            "reason": REASON,
        },
    )
    assert response.status_code == 201
    plan_id = response.json()["data"]["id"]

    rows = await _audit_rows(
        db_session, action="plan.create", target_id=plan_id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].target_type == "server_plan"
    assert rows[0].details["reason"] == REASON
    assert rows[0].after_state["slug"] == slug
    assert rows[0].before_state == {}


@pytest.mark.asyncio
async def test_plan_create_audit_failure_blocks_mutation(
    client, admin_token, db_session, monkeypatch
):
    def _unavailable(*args, **kwargs):
        raise RuntimeError("activity store unavailable")

    monkeypatch.setattr(ActivityService, "record", _unavailable)
    slug = f"blocked-create-{uuid.uuid4().hex[:8]}"

    response = await client.post(
        "/api/plans/",
        headers=_auth(admin_token),
        json={"name": "Blocked", "slug": slug, "cpu_limit": 1},
    )
    assert response.status_code == 500
    assert response.json()["detail"] == {"code": "audit_unavailable"}

    plan = await db_session.scalar(
        select(ServerPlan).where(ServerPlan.slug == slug).execution_options(populate_existing=True)
    )
    assert plan is None


@pytest.mark.asyncio
async def test_plan_update_writes_explicit_audit(client, admin_token, admin_user, db_session):
    plan = await _plan(db_session, slug=f"audited-update-{uuid.uuid4().hex[:8]}", name="Before")

    response = await client.put(
        f"/api/plans/{plan.id}",
        headers=_auth(admin_token),
        json={"name": "After", "reason": REASON},
    )
    assert response.status_code == 200

    rows = await _audit_rows(
        db_session, action="plan.update", target_id=plan.id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].details["reason"] == REASON
    assert rows[0].details["changed_fields"] == ["name"]
    assert rows[0].before_state["name"] == "Before"
    assert rows[0].after_state["name"] == "After"


@pytest.mark.asyncio
async def test_plan_deactivate_and_activate_write_explicit_audit(
    client, admin_token, admin_user, db_session
):
    await _fallback_plan(db_session)
    plan = await _plan(db_session, slug=f"audited-toggle-{uuid.uuid4().hex[:8]}")

    deactivated = await client.request(
        "DELETE",
        f"/api/plans/{plan.id}",
        headers=_auth(admin_token),
        json={"reason": REASON},
    )
    assert deactivated.status_code == 200
    rows = await _audit_rows(
        db_session, action="plan.deactivate", target_id=plan.id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].details["reason"] == REASON
    assert rows[0].before_state["is_active"] is True
    assert rows[0].after_state["is_active"] is False

    activated = await client.post(f"/api/plans/{plan.id}/activate", headers=_auth(admin_token))
    assert activated.status_code == 200
    rows = await _audit_rows(
        db_session, action="plan.activate", target_id=plan.id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert "reason" not in rows[0].details
    assert rows[0].after_state["is_active"] is True


@pytest.mark.asyncio
async def test_plan_permanent_delete_requires_reason_and_audits(
    client, admin_token, admin_user, db_session
):
    await _fallback_plan(db_session)
    plan = await _plan(db_session, slug=f"audited-delete-{uuid.uuid4().hex[:8]}")
    plan_id = plan.id

    missing_reason = await client.delete(
        f"/api/plans/{plan_id}/permanent", headers=_auth(admin_token)
    )
    assert missing_reason.status_code == 422
    assert (
        await db_session.scalar(
            select(ServerPlan)
            .where(ServerPlan.id == plan_id)
            .execution_options(populate_existing=True)
        )
        is not None
    )

    short_reason = await client.request(
        "DELETE",
        f"/api/plans/{plan_id}/permanent",
        headers=_auth(admin_token),
        json={"reason": "short"},
    )
    assert short_reason.status_code == 422

    deleted = await client.request(
        "DELETE",
        f"/api/plans/{plan_id}/permanent",
        headers=_auth(admin_token),
        json={"reason": REASON},
    )
    assert deleted.status_code == 200
    assert (
        await db_session.scalar(
            select(ServerPlan)
            .where(ServerPlan.id == plan_id)
            .execution_options(populate_existing=True)
        )
        is None
    )

    rows = await _audit_rows(
        db_session, action="plan.delete", target_id=plan_id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].details["reason"] == REASON
    assert rows[0].details["outcome"] == "permanent"
    assert rows[0].before_state["slug"] == plan.slug
    assert rows[0].after_state == {}


@pytest.mark.asyncio
async def test_plan_user_access_grant_and_revoke_write_explicit_audit(
    client, admin_token, admin_user, test_user, db_session
):
    plan = await _plan(db_session, slug=f"audited-user-access-{uuid.uuid4().hex[:8]}")

    granted = await client.post(
        f"/api/plans/{plan.id}/users/{test_user.id}",
        headers=_auth(admin_token),
        json={"reason": REASON},
    )
    assert granted.status_code == 200
    rows = await _audit_rows(
        db_session, action="plan.user_access.grant", target_id=plan.id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].details["user_id"] == str(test_user.id)
    assert rows[0].details["reason"] == REASON

    revoked = await client.request(
        "DELETE",
        f"/api/plans/{plan.id}/users/{test_user.id}",
        headers=_auth(admin_token),
        json={"reason": REASON},
    )
    assert revoked.status_code == 200
    rows = await _audit_rows(
        db_session, action="plan.user_access.revoke", target_id=plan.id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].details["user_id"] == str(test_user.id)


@pytest.mark.asyncio
async def test_plan_workspace_access_grant_and_revoke_write_explicit_audit(
    client, admin_token, admin_user, test_user, db_session
):
    plan = await _plan(db_session, slug=f"audited-ws-access-{uuid.uuid4().hex[:8]}")
    workspace = SharedWorkspace(name="Audited Workspace", owner_id=test_user.id, is_active=True)
    db_session.add(workspace)
    await db_session.commit()
    await db_session.refresh(workspace)

    granted = await client.post(
        f"/api/plans/{plan.id}/workspaces/{workspace.id}",
        headers=_auth(admin_token),
        json={},
    )
    assert granted.status_code == 200
    rows = await _audit_rows(
        db_session,
        action="plan.workspace_access.grant",
        target_id=plan.id,
        actor_id=admin_user.id,
    )
    assert len(rows) == 1
    assert rows[0].details["workspace_id"] == str(workspace.id)

    revoked = await client.delete(
        f"/api/plans/{plan.id}/workspaces/{workspace.id}", headers=_auth(admin_token)
    )
    assert revoked.status_code == 200
    rows = await _audit_rows(
        db_session,
        action="plan.workspace_access.revoke",
        target_id=plan.id,
        actor_id=admin_user.id,
    )
    assert len(rows) == 1
    assert rows[0].details["workspace_id"] == str(workspace.id)


# ─── User admin mutations ───


@pytest.mark.asyncio
async def test_user_create_writes_explicit_audit(client, admin_token, admin_user, db_session):
    username = f"audited-{uuid.uuid4().hex[:8]}"
    response = await client.post(
        "/api/users/",
        headers=_auth(admin_token),
        json={
            "username": username,
            "email": f"{username}@example.com",
            "password": "audited-pass-123",
            "role": "user",
        },
    )
    assert response.status_code == 201
    user_id = response.json()["id"]

    rows = await _audit_rows(
        db_session, action="user.create", target_id=user_id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].target_type == "user"
    assert rows[0].details["username"] == username
    assert rows[0].after_state["role"] == "user"
    assert "password" not in str(rows[0].details)
    assert "audited-pass-123" not in str(rows[0].after_state)


@pytest.mark.asyncio
async def test_user_role_change_writes_explicit_audit(
    client, admin_token, admin_user, test_user, db_session
):
    response = await client.put(
        f"/api/users/{test_user.id}",
        headers=_auth(admin_token),
        json={"role": "moderator"},
    )
    assert response.status_code == 200
    assert response.json()["role"] == "moderator"

    rows = await _audit_rows(
        db_session, action="user.role_change", target_id=test_user.id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].details["previous_role"] == "user"
    assert rows[0].details["new_role"] == "moderator"
    assert rows[0].before_state["role"] == "user"
    assert rows[0].after_state["role"] == "moderator"


@pytest.mark.asyncio
async def test_user_disable_and_enable_write_explicit_audit(
    client, admin_token, admin_user, test_user, db_session
):
    disabled = await client.post(
        f"/api/users/{test_user.id}/disable",
        headers=_auth(admin_token),
        json={"disabled": True, "reason": "audit coverage disable"},
    )
    assert disabled.status_code == 200
    rows = await _audit_rows(
        db_session, action="user.disable", target_id=test_user.id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].details["reason"] == "audit coverage disable"
    assert rows[0].after_state["is_active"] is False

    enabled = await client.post(
        f"/api/users/{test_user.id}/disable",
        headers=_auth(admin_token),
        json={"disabled": False},
    )
    assert enabled.status_code == 200
    rows = await _audit_rows(
        db_session, action="user.enable", target_id=test_user.id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert "reason" not in rows[0].details
    assert rows[0].after_state["is_active"] is True


@pytest.mark.asyncio
async def test_user_delete_writes_explicit_audit(client, admin_token, admin_user, db_session):
    victim = User(
        username=f"victim-{uuid.uuid4().hex[:8]}",
        email="victim-delete@example.com",
        password_hash="unused-hash",
        role="user",
        is_active=True,
        is_verified=True,
    )
    db_session.add(victim)
    await db_session.commit()
    await db_session.refresh(victim)
    victim_id = victim.id
    victim_username = victim.username

    response = await client.delete(f"/api/users/{victim_id}", headers=_auth(admin_token))
    assert response.status_code == 204

    rows = await _audit_rows(
        db_session, action="user.delete", target_id=victim_id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert rows[0].details["username"] == victim_username
    assert rows[0].before_state["username"] == victim_username
    assert rows[0].after_state == {}


@pytest.mark.asyncio
async def test_impersonation_issuance_writes_explicit_audit_without_token(
    client, superadmin_token, superadmin_user, test_user, db_session
):
    response = await client.post(
        f"/api/users/{test_user.id}/impersonate", headers=_auth(superadmin_token)
    )
    assert response.status_code == 200
    token = response.json()["access_token"]

    rows = await _audit_rows(
        db_session,
        action="user.impersonate",
        target_id=test_user.id,
        actor_id=superadmin_user.id,
    )
    assert len(rows) == 1
    assert rows[0].details["username"] == test_user.username
    assert rows[0].details["expires_in_minutes"] == 30
    assert token not in str(rows[0].details)
    assert token not in str(rows[0].before_state)
    assert token not in str(rows[0].after_state)
