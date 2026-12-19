# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Admin system webhook endpoints: CRUD, per-endpoint secrets, emission.

Secrets are generated per endpoint and stored only as Fernet ciphertext via
``app.core.token_encryption`` (the existing at-rest encryption for platform
tokens). Hash-only storage is impossible here because delivery must sign
with the plaintext secret; the ciphertext is decryptable only by the
backend/worker processes holding the JWT secret, and the plaintext is
returned to the admin exactly once (create / rotate).

Mutations stage an explicit fail-closed audit row via
``ActivityService.record`` in the caller transaction (the plan-service
pocket pattern): an audit failure rolls the mutation back with HTTP 500
``audit_unavailable``. Audit snapshots never contain the secret, its
ciphertext, or the endpoint URL (which may embed a receiver token).

Emission is post-commit and best-effort: ``emit_system_webhook`` enqueues
one Celery delivery per matching active endpoint and never raises, so a
broken endpoint or broker can never alter a committed job/recovery/alert
result. Server lifecycle events (``server.started``/``server.stopped``/
``server.failed``) are emitted through ``emit_server_system_webhook`` from
the NotificationService server helpers and the recovery launch
transitions; their payloads carry only the server id, a bounded state, and
a bounded outcome code (the delivery envelope adds the timestamp).
"""

from __future__ import annotations

import re
import secrets
import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.core.token_encryption import decrypt_token, encrypt_token
from app.models.system_webhook_endpoint import SystemWebhookEndpoint
from app.services.activity_service import ActivityService
from app.services.webhook_service import WebhookUrlError, validate_webhook_url

logger = get_logger(__name__)

# System event names (prefix = family).
EVENT_JOB_COMPLETED = "job.completed"
EVENT_JOB_CANCELLED = "job.cancelled"
EVENT_JOB_RECOVERY_REQUIRED = "job.recovery_required"
EVENT_RECOVERY_ATTENTION = "recovery.attention"
EVENT_RECOVERY_COMPLETED = "recovery.completed"
EVENT_RECOVERY_REMINDER = "recovery.reminder"
EVENT_ALERT_FIRED = "alert.fired"
EVENT_SERVER_STARTED = "server.started"
EVENT_SERVER_STOPPED = "server.stopped"
EVENT_SERVER_FAILED = "server.failed"
EVENT_TEST = "webhook.test"

_SAFE_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,99}\Z")
# Per-event (state, outcome_code) fallbacks for server payloads: free-text
# reasons/errors from lifecycle callers never reach a payload verbatim.
_SERVER_EVENT_DEFAULTS = {
    EVENT_SERVER_STARTED: ("running", "running"),
    EVENT_SERVER_STOPPED: ("stopped", "stopped"),
    EVENT_SERVER_FAILED: ("error", "failed"),
}
_MAX_SERVER_ID_LENGTH = 255

FAMILY_FIELDS = ("notify_jobs", "notify_servers", "notify_recovery", "notify_alerts")
_MAX_NAME_LENGTH = 255
_MAX_ERROR_LENGTH = 500


def generate_secret() -> str:
    return secrets.token_urlsafe(32)


def decrypt_secret(endpoint: SystemWebhookEndpoint) -> str | None:
    """Return the plaintext signing secret, or None when undecryptable."""
    try:
        secret = decrypt_token(endpoint.secret_ciphertext or "")
    except Exception:
        return None
    return secret or None


class SystemWebhookService:
    """Business logic for admin-configured system webhook endpoints."""

    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def _snapshot(endpoint: SystemWebhookEndpoint) -> dict[str, Any]:
        """Bounded audit snapshot; never the secret, ciphertext, or URL."""
        return {
            "id": str(endpoint.id) if endpoint.id else None,
            "name": endpoint.name,
            "notify_jobs": bool(endpoint.notify_jobs),
            "notify_servers": bool(endpoint.notify_servers),
            "notify_recovery": bool(endpoint.notify_recovery),
            "notify_alerts": bool(endpoint.notify_alerts),
            "is_active": bool(endpoint.is_active),
            "last_delivery_status": endpoint.last_delivery_status,
        }

    async def _stage_audit(
        self,
        *,
        action: str,
        actor_id: str | None,
        target_id: str,
        details: dict[str, Any] | None = None,
        before_state: dict[str, Any] | None = None,
        after_state: dict[str, Any] | None = None,
    ) -> None:
        """Stage an explicit audit row in the caller transaction (fail-closed)."""
        if actor_id is None:
            return
        try:
            ActivityService(self.db).record(
                action=action,
                target_type="system_webhook_endpoint",
                target_id=target_id,
                actor_id=str(actor_id),
                details=details or {},
                before_state=before_state or {},
                after_state=after_state or {},
            )
            await self.db.flush()
        except Exception:
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "audit_unavailable"},
            ) from None

    @staticmethod
    def _check_families(endpoint: SystemWebhookEndpoint) -> None:
        if not any(getattr(endpoint, field) for field in FAMILY_FIELDS):
            raise HTTPException(
                status_code=422,
                detail={"code": "webhook_no_events"},
            )

    async def _validate_url(self, url: str) -> str:
        try:
            return await validate_webhook_url(url)
        except WebhookUrlError as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": exc.code},
            ) from None

    async def list_endpoints(self) -> list[SystemWebhookEndpoint]:
        result = await self.db.execute(
            select(SystemWebhookEndpoint).order_by(
                SystemWebhookEndpoint.created_at.desc().nulls_last(),
                SystemWebhookEndpoint.id.asc(),
            )
        )
        return list(result.scalars().all())

    async def get_endpoint(self, endpoint_id: uuid.UUID) -> SystemWebhookEndpoint | None:
        return await self.db.scalar(
            select(SystemWebhookEndpoint)
            .where(SystemWebhookEndpoint.id == endpoint_id)
            .execution_options(populate_existing=True)
        )

    async def create_endpoint(
        self,
        *,
        name: str,
        url: str,
        notify_jobs: bool = False,
        notify_servers: bool = False,
        notify_recovery: bool = False,
        notify_alerts: bool = False,
        is_active: bool = True,
        actor_id: str | None = None,
        created_by: uuid.UUID | None = None,
    ) -> tuple[SystemWebhookEndpoint, str]:
        """Create an endpoint; returns it plus the one-time plaintext secret."""
        cleaned_url = await self._validate_url(url)
        secret = generate_secret()
        endpoint = SystemWebhookEndpoint(
            name=name.strip()[:_MAX_NAME_LENGTH],
            url=cleaned_url,
            secret_ciphertext=encrypt_token(secret),
            notify_jobs=bool(notify_jobs),
            notify_servers=bool(notify_servers),
            notify_recovery=bool(notify_recovery),
            notify_alerts=bool(notify_alerts),
            is_active=bool(is_active),
            created_by=created_by,
        )
        self._check_families(endpoint)
        self.db.add(endpoint)
        await self.db.flush()
        await self._stage_audit(
            action="system_webhook.create",
            actor_id=actor_id,
            target_id=str(endpoint.id),
            after_state=self._snapshot(endpoint),
        )
        await self.db.commit()
        await self.db.refresh(endpoint)
        return endpoint, secret

    async def update_endpoint(
        self,
        endpoint_id: uuid.UUID,
        *,
        actor_id: str | None = None,
        name: str | None = None,
        url: str | None = None,
        notify_jobs: bool | None = None,
        notify_servers: bool | None = None,
        notify_recovery: bool | None = None,
        notify_alerts: bool | None = None,
        is_active: bool | None = None,
    ) -> SystemWebhookEndpoint:
        endpoint = await self.get_endpoint(endpoint_id)
        if endpoint is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "webhook_endpoint_not_found"},
            )
        before_state = self._snapshot(endpoint)
        if url is not None:
            endpoint.url = await self._validate_url(url)
        if name is not None:
            endpoint.name = name.strip()[:_MAX_NAME_LENGTH]
        for field, value in (
            ("notify_jobs", notify_jobs),
            ("notify_servers", notify_servers),
            ("notify_recovery", notify_recovery),
            ("notify_alerts", notify_alerts),
            ("is_active", is_active),
        ):
            if value is not None:
                setattr(endpoint, field, bool(value))
        self._check_families(endpoint)
        endpoint.updated_at = utc_now()
        await self._stage_audit(
            action="system_webhook.update",
            actor_id=actor_id,
            target_id=str(endpoint.id),
            before_state=before_state,
            after_state=self._snapshot(endpoint),
        )
        await self.db.commit()
        await self.db.refresh(endpoint)
        return endpoint

    async def rotate_secret(
        self, endpoint_id: uuid.UUID, *, actor_id: str | None = None
    ) -> tuple[SystemWebhookEndpoint, str]:
        """Replace the signing secret; returns it plus the new one-time plaintext."""
        endpoint = await self.get_endpoint(endpoint_id)
        if endpoint is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "webhook_endpoint_not_found"},
            )
        before_state = self._snapshot(endpoint)
        secret = generate_secret()
        endpoint.secret_ciphertext = encrypt_token(secret)
        endpoint.updated_at = utc_now()
        await self._stage_audit(
            action="system_webhook.rotate_secret",
            actor_id=actor_id,
            target_id=str(endpoint.id),
            before_state=before_state,
            after_state=self._snapshot(endpoint),
        )
        await self.db.commit()
        await self.db.refresh(endpoint)
        return endpoint, secret

    async def delete_endpoint(self, endpoint_id: uuid.UUID, *, actor_id: str | None = None) -> None:
        endpoint = await self.get_endpoint(endpoint_id)
        if endpoint is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail={"code": "webhook_endpoint_not_found"},
            )
        before_state = self._snapshot(endpoint)
        await self.db.delete(endpoint)
        await self._stage_audit(
            action="system_webhook.delete",
            actor_id=actor_id,
            target_id=str(endpoint_id),
            before_state=before_state,
        )
        await self.db.commit()

    async def record_delivery(
        self,
        endpoint_id: uuid.UUID,
        *,
        success: bool,
        error: str | None = None,
    ) -> None:
        """Persist bounded last-delivery state (worker delivery path)."""
        endpoint = await self.get_endpoint(endpoint_id)
        if endpoint is None:
            return
        endpoint.last_delivery_at = utc_now()
        endpoint.last_delivery_status = "success" if success else "failed"
        endpoint.last_delivery_error = (
            None if success else (str(error)[:_MAX_ERROR_LENGTH] if error else "delivery_failed")
        )
        endpoint.updated_at = utc_now()
        await self.db.commit()


async def emit_system_webhook(db: AsyncSession, event_type: str, payload: dict[str, Any]) -> int:
    """Enqueue signed delivery to every matching active endpoint.

    Best-effort and never raises: callers invoke this after their own
    commit, and a failure here must not change that committed result.
    Returns the number of endpoints the delivery was enqueued for.
    """
    try:
        endpoints = await SystemWebhookService(db).list_endpoints()
    except Exception as exc:
        logger.warning(
            "System webhook emission deferred",
            extra={"event": event_type, "error_class": type(exc).__name__},
        )
        try:
            await db.rollback()
        except Exception:
            pass
        return 0

    enqueued = 0
    for endpoint in endpoints:
        if not endpoint.is_active or not endpoint.matches(event_type):
            continue
        try:
            # Imported lazily: tasks imports alert/recovery services at module
            # level, and this service is imported by the delivery task.
            from app.tasks import deliver_system_webhook

            deliver_system_webhook.delay(str(endpoint.id), event_type, payload)
            enqueued += 1
        except Exception as exc:
            logger.warning(
                "System webhook enqueue deferred",
                extra={
                    "event": event_type,
                    "endpoint_id": str(endpoint.id),
                    "error_class": type(exc).__name__,
                },
            )
    return enqueued


def _bounded_code(value: Any, fallback: str) -> str:
    if isinstance(value, str) and _SAFE_CODE_RE.fullmatch(value):
        return value
    return fallback


async def emit_server_system_webhook(
    db: AsyncSession,
    event_type: str,
    *,
    server_id: Any,
    state: str | None = None,
    outcome_code: str | None = None,
) -> int:
    """Enqueue a bounded ``server.*`` event; never raises.

    The payload is exactly ``{server_id, state, outcome_code}``: no owner
    id, server name, free-text reason/error, argv, env, or email material.
    ``state``/``outcome_code`` values that are not safe reason codes fall
    back to the event's defaults. Callers invoke this after their lifecycle
    commit; a failure here never changes that committed result.
    """
    try:
        defaults = _SERVER_EVENT_DEFAULTS.get(event_type) if isinstance(event_type, str) else None
        if defaults is None or server_id is None:
            return 0
        bounded_id = str(server_id)
        if not bounded_id or len(bounded_id) > _MAX_SERVER_ID_LENGTH:
            return 0
        payload = {
            "server_id": bounded_id,
            "state": _bounded_code(state, defaults[0]),
            "outcome_code": _bounded_code(outcome_code, defaults[1]),
        }
        return await emit_system_webhook(db, event_type, payload)
    except Exception as exc:
        logger.warning(
            "Server system webhook deferred",
            extra={"event_type": str(event_type), "error_class": type(exc).__name__},
        )
        return 0


__all__ = [
    "EVENT_ALERT_FIRED",
    "EVENT_JOB_CANCELLED",
    "EVENT_JOB_COMPLETED",
    "EVENT_JOB_RECOVERY_REQUIRED",
    "EVENT_RECOVERY_ATTENTION",
    "EVENT_RECOVERY_COMPLETED",
    "EVENT_RECOVERY_REMINDER",
    "EVENT_SERVER_FAILED",
    "EVENT_SERVER_STARTED",
    "EVENT_SERVER_STOPPED",
    "EVENT_TEST",
    "SystemWebhookService",
    "decrypt_secret",
    "emit_server_system_webhook",
    "emit_system_webhook",
    "generate_secret",
]
