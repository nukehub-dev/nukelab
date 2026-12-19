# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Admin system webhook endpoints (JWT + ADMIN_ACCESS, explicit audit).

There is no dedicated webhook permission, so — like the admin settings
surface — ``ADMIN_ACCESS`` plus a JWT session gates every route. Mutations
stage fail-closed audit rows through ``SystemWebhookService``; the routes
here are registered in ``EXPLICIT_AUDIT_ROUTES`` so the generic audit
middleware does not duplicate them. The plaintext signing secret is
returned only by create/rotate responses.
"""

from __future__ import annotations

import logging
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_jwt_auth
from app.core.permissions import Permission
from app.db.session import get_db
from app.dependencies import PermissionChecker, get_current_active_user, no_store_cache
from app.models.user import User
from app.schemas.system_webhook import (
    SystemWebhookCreateRequest,
    SystemWebhookEndpointView,
    SystemWebhookListResponse,
    SystemWebhookSecretResponse,
    SystemWebhookUpdateRequest,
)
from app.services.activity_service import ActivityService
from app.services.system_webhook_service import EVENT_TEST, SystemWebhookService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks")

Database = Annotated[AsyncSession, Depends(get_db)]


async def require_admin_webhooks(
    current_user: User = Depends(get_current_active_user),
    _jwt=Depends(require_jwt_auth()),
) -> User:
    """Require admin access and a JWT session (API tokens cannot manage these)."""
    PermissionChecker(current_user).require(Permission.ADMIN_ACCESS)
    return current_user


def _not_found() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail={"code": "webhook_endpoint_not_found"},
    )


def _view(endpoint) -> SystemWebhookEndpointView:
    return SystemWebhookEndpointView(**endpoint.to_dict())


@router.get("", response_model=SystemWebhookListResponse)
async def list_webhooks(
    response: Response,
    db: Database,
    _current_user: User = Depends(require_admin_webhooks),
):
    no_store_cache(response)
    endpoints = await SystemWebhookService(db).list_endpoints()
    return SystemWebhookListResponse(
        items=[_view(endpoint) for endpoint in endpoints], total=len(endpoints)
    )


@router.post(
    "",
    response_model=SystemWebhookSecretResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_webhook(
    body: SystemWebhookCreateRequest,
    response: Response,
    db: Database,
    current_user: User = Depends(require_admin_webhooks),
):
    no_store_cache(response)
    endpoint, secret = await SystemWebhookService(db).create_endpoint(
        name=body.name,
        url=body.url,
        notify_jobs=body.notify_jobs,
        notify_servers=body.notify_servers,
        notify_recovery=body.notify_recovery,
        notify_alerts=body.notify_alerts,
        is_active=body.is_active,
        actor_id=str(current_user.id),
        created_by=current_user.id,
    )
    return SystemWebhookSecretResponse(endpoint=_view(endpoint), secret=secret)


@router.get("/{endpoint_id}", response_model=SystemWebhookEndpointView)
async def get_webhook(
    endpoint_id: UUID,
    response: Response,
    db: Database,
    _current_user: User = Depends(require_admin_webhooks),
):
    no_store_cache(response)
    endpoint = await SystemWebhookService(db).get_endpoint(endpoint_id)
    if endpoint is None:
        raise _not_found()
    return _view(endpoint)


@router.patch("/{endpoint_id}", response_model=SystemWebhookEndpointView)
async def update_webhook(
    endpoint_id: UUID,
    body: SystemWebhookUpdateRequest,
    response: Response,
    db: Database,
    current_user: User = Depends(require_admin_webhooks),
):
    no_store_cache(response)
    endpoint = await SystemWebhookService(db).update_endpoint(
        endpoint_id,
        actor_id=str(current_user.id),
        name=body.name,
        url=body.url,
        notify_jobs=body.notify_jobs,
        notify_servers=body.notify_servers,
        notify_recovery=body.notify_recovery,
        notify_alerts=body.notify_alerts,
        is_active=body.is_active,
    )
    return _view(endpoint)


@router.delete("/{endpoint_id}")
async def delete_webhook(
    endpoint_id: UUID,
    response: Response,
    db: Database,
    current_user: User = Depends(require_admin_webhooks),
):
    no_store_cache(response)
    await SystemWebhookService(db).delete_endpoint(endpoint_id, actor_id=str(current_user.id))
    return {"deleted": True, "id": str(endpoint_id)}


@router.post("/{endpoint_id}/rotate-secret", response_model=SystemWebhookSecretResponse)
async def rotate_webhook_secret(
    endpoint_id: UUID,
    response: Response,
    db: Database,
    current_user: User = Depends(require_admin_webhooks),
):
    no_store_cache(response)
    endpoint, secret = await SystemWebhookService(db).rotate_secret(
        endpoint_id, actor_id=str(current_user.id)
    )
    return SystemWebhookSecretResponse(endpoint=_view(endpoint), secret=secret)


@router.post("/{endpoint_id}/test")
async def test_webhook(
    endpoint_id: UUID,
    response: Response,
    db: Database,
    current_user: User = Depends(require_admin_webhooks),
):
    """Enqueue one signed test delivery; the outcome lands in last_delivery_*."""
    no_store_cache(response)
    service = SystemWebhookService(db)
    endpoint = await service.get_endpoint(endpoint_id)
    if endpoint is None:
        raise _not_found()
    # Explicit audit pocket for the test action (no secret/URL in details).
    try:
        ActivityService(db).record(
            action="system_webhook.test",
            target_type="system_webhook_endpoint",
            target_id=str(endpoint_id),
            actor_id=str(current_user.id),
            details={"outcome": "queued"},
            after_state=service._snapshot(endpoint),
        )
        await db.flush()
    except Exception:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail={"code": "audit_unavailable"},
        ) from None
    await db.commit()
    try:
        from app.tasks import deliver_system_webhook

        deliver_system_webhook.delay(
            str(endpoint_id),
            EVENT_TEST,
            {"state": "test", "outcome_code": "test"},
        )
    except Exception as exc:
        logger.warning(
            "System webhook test enqueue deferred",
            extra={"endpoint_id": str(endpoint_id), "error_class": type(exc).__name__},
        )
        return {"queued": False, "error": "enqueue_failed"}
    return {"queued": True, "id": str(endpoint_id)}
