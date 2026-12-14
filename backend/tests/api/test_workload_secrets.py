# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Workload-secret HTTP contract: JWT-only, metadata-only, no-store."""

import base64
import secrets as pysecrets
import uuid

import pytest

from app.api.auth import get_password_hash
from app.config import settings
from app.models.api_token import ApiToken
from tests.services.test_batch_job_service import make_resources, submit_request

SENTINEL = "api-secret-sentinel-51c2"
KEY = base64.b64encode(b"A" * 32).decode()


@pytest.fixture
def secrets_on(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", True)
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", f"api1:{KEY}")
    monkeypatch.setattr(settings, "batch_jobs_allowed_user_ids", "")
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)


def auth(token, idempotency_key=None):
    headers = {"Authorization": f"Bearer {token}"}
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return headers


async def make_api_token(db_session, user):
    raw = f"nukelab_{pysecrets.token_urlsafe(32)}"
    db_session.add(
        ApiToken(
            user_id=user.id,
            name=f"secret-api-{uuid.uuid4().hex[:8]}",
            token_hash=get_password_hash(raw),
            token_prefix=raw[:16],
            scopes=["jobs:read", "jobs:submit"],
            is_active=True,
        )
    )
    await db_session.commit()
    return raw


@pytest.mark.asyncio
async def test_secret_crud_metadata_only_and_no_store(client, test_user, user_token, secrets_on):
    created = await client.post(
        "/api/workload-secrets",
        headers=auth(user_token),
        json={"name": "db-pass", "value": SENTINEL},
    )
    assert created.status_code == 201
    assert "no-store" in created.headers.get("cache-control", "")
    body = created.json()
    assert body["name"] == "db-pass"
    assert body["status"] == "active"
    assert body["current_version"] == 1
    assert SENTINEL not in created.text
    assert "ciphertext" not in created.text
    assert '"value"' not in created.text
    secret_id = body["id"]

    listed = await client.get("/api/workload-secrets", headers=auth(user_token))
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["items"]] == [secret_id]
    assert SENTINEL not in listed.text

    fetched = await client.get(f"/api/workload-secrets/{secret_id}", headers=auth(user_token))
    assert fetched.status_code == 200
    assert SENTINEL not in fetched.text

    rotated = await client.post(
        f"/api/workload-secrets/{secret_id}/rotate",
        headers=auth(user_token),
        json={"value": "rotated-api-value"},
    )
    assert rotated.status_code == 200
    assert rotated.json()["current_version"] == 2
    assert "rotated-api-value" not in rotated.text

    revoked = await client.post(
        f"/api/workload-secrets/{secret_id}/revoke", headers=auth(user_token)
    )
    assert revoked.status_code == 200
    assert revoked.json()["status"] == "revoked"

    unknown = await client.get(f"/api/workload-secrets/{uuid.uuid4()}", headers=auth(user_token))
    assert unknown.status_code == 404
    assert unknown.json()["detail"]["code"] == "secret_not_found"


@pytest.mark.asyncio
async def test_api_tokens_cannot_manage_secrets(
    client, db_session, test_user, user_token, secrets_on
):
    created = await client.post(
        "/api/workload-secrets",
        headers=auth(user_token),
        json={"name": "db-pass", "value": SENTINEL},
    )
    api_token = await make_api_token(db_session, test_user)
    listed = await client.get("/api/workload-secrets", headers=auth(api_token))
    assert listed.status_code == 403
    denied = await client.post(
        "/api/workload-secrets",
        headers=auth(api_token),
        json={"name": "x", "value": "y"},
    )
    assert denied.status_code == 403
    assert created.status_code == 201


@pytest.mark.asyncio
async def test_secrets_unavailable_when_flag_off(client, test_user, user_token, monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", False)
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", f"api1:{KEY}")
    response = await client.get("/api/workload-secrets", headers=auth(user_token))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "secret_unavailable"


@pytest.mark.asyncio
async def test_submit_with_secret_via_api(client, db_session, test_user, user_token, secrets_on):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    await db_session.commit()
    created = await client.post(
        "/api/workload-secrets",
        headers=auth(user_token),
        json={"name": "db-pass", "value": SENTINEL},
    )
    secret_id = created.json()["id"]
    body = submit_request(revision, plan, volume, secret_id=secret_id).model_dump(mode="json")
    submitted = await client.post(
        "/api/jobs", headers=auth(user_token, "api-secret-submit"), json=body
    )
    assert submitted.status_code == 202
    assert SENTINEL not in submitted.text
    detail = submitted.json()
    assert detail["secret"]["id"] == secret_id
    assert detail["secret"]["name"] == "db-pass"
    assert detail["secret"]["version"] == 1
    assert detail["secret"]["state"] == "authorized"
