# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Admin system webhook CRUD: authz, one-time secret, explicit audit."""

import uuid
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

from app.core.token_encryption import decrypt_token
from app.models.activity_log import ActivityLog
from app.models.system_webhook_endpoint import SystemWebhookEndpoint
from app.services.activity_service import ActivityService

PUBLIC_IP_URL = "https://93.184.216.34/hook"


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _audit_rows(db_session, *, action: str, target_id, actor_id=None):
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


@pytest.mark.asyncio
async def test_unauthenticated_and_non_admin_rejected(client, user_token):
    assert (await client.get("/api/admin/webhooks")).status_code in (401, 403)

    response = await client.get("/api/admin/webhooks", headers=_auth(user_token))
    assert response.status_code == 403

    response = await client.post(
        "/api/admin/webhooks",
        headers=_auth(user_token),
        json={"name": "x", "url": PUBLIC_IP_URL, "notify_jobs": True},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_create_response_shape_hides_ciphertext(client, admin_token):
    response = await client.post(
        "/api/admin/webhooks",
        headers=_auth(admin_token),
        json={"name": "ops", "url": PUBLIC_IP_URL, "notify_jobs": True},
    )
    assert response.status_code == 201
    body = response.json()
    assert body["secret"]
    assert "secret" not in body["endpoint"]
    assert "secret_ciphertext" not in body["endpoint"]


@pytest.mark.asyncio
async def test_create_secret_shown_once_and_only_ciphertext_stored(
    client, admin_token, admin_user, db_session
):
    response = await client.post(
        "/api/admin/webhooks",
        headers=_auth(admin_token),
        json={"name": "ops-chat", "url": PUBLIC_IP_URL, "notify_jobs": True},
    )
    assert response.status_code == 201
    body = response.json()
    secret = body["secret"]
    endpoint_id = body["endpoint"]["id"]

    row = await db_session.get(SystemWebhookEndpoint, uuid.UUID(endpoint_id))
    assert row is not None
    assert row.secret_ciphertext != secret
    assert secret not in row.secret_ciphertext
    assert decrypt_token(row.secret_ciphertext) == secret
    assert row.created_by == admin_user.id

    # Read paths never expose the secret.
    listing = await client.get("/api/admin/webhooks", headers=_auth(admin_token))
    assert listing.status_code == 200
    assert secret not in listing.text
    detail = await client.get(f"/api/admin/webhooks/{endpoint_id}", headers=_auth(admin_token))
    assert secret not in detail.text

    rows = await _audit_rows(
        db_session, action="system_webhook.create", target_id=endpoint_id, actor_id=admin_user.id
    )
    assert len(rows) == 1
    assert secret not in str(rows[0].after_state)
    assert secret not in str(rows[0].details)


@pytest.mark.asyncio
async def test_create_rejects_metadata_url(client, admin_token):
    response = await client.post(
        "/api/admin/webhooks",
        headers=_auth(admin_token),
        json={
            "name": "bad",
            "url": "https://169.254.169.254/latest/meta-data",
            "notify_jobs": True,
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"] == {"code": "webhook_url_ssrf_blocked"}


@pytest.mark.asyncio
async def test_create_requires_a_family(client, admin_token):
    response = await client.post(
        "/api/admin/webhooks",
        headers=_auth(admin_token),
        json={"name": "none", "url": PUBLIC_IP_URL},
    )
    assert response.status_code == 422
    assert response.json()["detail"] == {"code": "webhook_no_events"}


@pytest.mark.asyncio
async def test_create_audit_failure_blocks_mutation(client, admin_token, db_session, monkeypatch):
    def _unavailable(*args, **kwargs):
        raise RuntimeError("activity store unavailable")

    monkeypatch.setattr(ActivityService, "record", _unavailable)
    response = await client.post(
        "/api/admin/webhooks",
        headers=_auth(admin_token),
        json={"name": "blocked", "url": PUBLIC_IP_URL, "notify_jobs": True},
    )
    assert response.status_code == 500
    assert response.json()["detail"] == {"code": "audit_unavailable"}
    row = await db_session.scalar(select(SystemWebhookEndpoint.id).limit(1))
    assert row is None


@pytest.mark.asyncio
async def test_rotate_update_disable_and_revoke(client, admin_token, admin_user, db_session):
    created = await client.post(
        "/api/admin/webhooks",
        headers=_auth(admin_token),
        json={"name": "ops", "url": PUBLIC_IP_URL, "notify_recovery": True},
    )
    assert created.status_code == 201
    endpoint_id = created.json()["endpoint"]["id"]
    first_secret = created.json()["secret"]

    rotated = await client.post(
        f"/api/admin/webhooks/{endpoint_id}/rotate-secret", headers=_auth(admin_token)
    )
    assert rotated.status_code == 200
    second_secret = rotated.json()["secret"]
    assert second_secret != first_secret
    row = await db_session.get(
        SystemWebhookEndpoint, uuid.UUID(endpoint_id), populate_existing=True
    )
    assert decrypt_token(row.secret_ciphertext) == second_secret

    rows = await _audit_rows(
        db_session,
        action="system_webhook.rotate_secret",
        target_id=endpoint_id,
        actor_id=admin_user.id,
    )
    assert len(rows) == 1
    assert second_secret not in str(rows[0].after_state)

    updated = await client.patch(
        f"/api/admin/webhooks/{endpoint_id}",
        headers=_auth(admin_token),
        json={"is_active": False},
    )
    assert updated.status_code == 200
    assert updated.json()["is_active"] is False

    deleted = await client.delete(f"/api/admin/webhooks/{endpoint_id}", headers=_auth(admin_token))
    assert deleted.status_code == 200
    gone = await client.get(f"/api/admin/webhooks/{endpoint_id}", headers=_auth(admin_token))
    assert gone.status_code == 404


@pytest.mark.asyncio
async def test_test_action_enqueues_delivery(client, admin_token, db_session, monkeypatch):
    created = await client.post(
        "/api/admin/webhooks",
        headers=_auth(admin_token),
        json={"name": "ops", "url": PUBLIC_IP_URL, "notify_jobs": True},
    )
    endpoint_id = created.json()["endpoint"]["id"]

    delays = []
    fake_task = MagicMock()
    fake_task.delay = MagicMock(side_effect=lambda *args: delays.append(args))
    monkeypatch.setattr("app.tasks.deliver_system_webhook", fake_task)

    response = await client.post(
        f"/api/admin/webhooks/{endpoint_id}/test", headers=_auth(admin_token)
    )
    assert response.status_code == 200
    assert response.json()["queued"] is True
    assert delays and delays[0][0] == endpoint_id
    assert delays[0][1] == "webhook.test"
