# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Audit middleware for automatic activity logging.
"""

import re
import uuid
from typing import Any

import jwt
from fastapi import Request, Response
from sqlalchemy import select
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

from app.core import token_signing
from app.core.context import correlation_id
from app.core.logging import get_logger
from app.db.session import AsyncSessionLocal
from app.models.activity_log import ActivityLog
from app.models.user import User

logger = get_logger(__name__)

_UUID_SEGMENT = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"

# Routes whose handlers/services already write an explicit, fail-closed
# ActivityLog row via ActivityService.record()/log() in the caller's
# transaction (plan mutations, user-admin mutations, impersonation issuance,
# plus the pre-existing admin-jobs/operations/environment-revision pockets —
# included because /api/admin/... target parsing now resolves their targets,
# which would otherwise duplicate the explicit row under the same target).
# The generic middleware audit is skipped for these so one mutation yields
# one audit row: the explicit pocket is authoritative (actor, target, reason,
# before/after). Keep this registry in sync when adding a new explicit pocket.
EXPLICIT_AUDIT_ROUTES: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (method, re.compile(pattern))
    for method, pattern in (
        ("POST", r"/api/plans/?"),
        ("PUT", rf"/api/plans/{_UUID_SEGMENT}"),
        ("DELETE", rf"/api/plans/{_UUID_SEGMENT}"),
        ("DELETE", rf"/api/plans/{_UUID_SEGMENT}/permanent"),
        ("POST", rf"/api/plans/{_UUID_SEGMENT}/activate"),
        ("POST", rf"/api/plans/{_UUID_SEGMENT}/users/{_UUID_SEGMENT}"),
        ("DELETE", rf"/api/plans/{_UUID_SEGMENT}/users/{_UUID_SEGMENT}"),
        ("POST", rf"/api/plans/{_UUID_SEGMENT}/workspaces/{_UUID_SEGMENT}"),
        ("DELETE", rf"/api/plans/{_UUID_SEGMENT}/workspaces/{_UUID_SEGMENT}"),
        ("POST", r"/api/users/?"),
        ("PUT", rf"/api/users/{_UUID_SEGMENT}"),
        ("DELETE", rf"/api/users/{_UUID_SEGMENT}"),
        ("POST", rf"/api/users/{_UUID_SEGMENT}/disable"),
        ("POST", rf"/api/users/{_UUID_SEGMENT}/impersonate"),
        ("POST", rf"/api/admin/jobs/{_UUID_SEGMENT}/cancel"),
        ("POST", rf"/api/admin/jobs/{_UUID_SEGMENT}/reconcile"),
        ("POST", rf"/api/admin/operations/[^/]+/{_UUID_SEGMENT}/reconcile"),
        ("POST", rf"/api/environments/{_UUID_SEGMENT}/verify-artifacts"),
        ("POST", rf"/api/admin/environment-revisions/{_UUID_SEGMENT}/revoke"),
        ("POST", r"/api/admin/webhooks/?"),
        ("PATCH", rf"/api/admin/webhooks/{_UUID_SEGMENT}"),
        ("DELETE", rf"/api/admin/webhooks/{_UUID_SEGMENT}"),
        ("POST", rf"/api/admin/webhooks/{_UUID_SEGMENT}/rotate-secret"),
        ("POST", rf"/api/admin/webhooks/{_UUID_SEGMENT}/test"),
    )
)


def _is_explicitly_audited(method: str, path: str) -> bool:
    """Return True when an explicit audit pocket owns this route."""
    return any(
        method == route_method and pattern.fullmatch(path) is not None
        for route_method, pattern in EXPLICIT_AUDIT_ROUTES
    )


def _parse_target(path: str) -> tuple[str, uuid.UUID | None, str | None]:
    """Parse ``(target_type, target_id, action_segment)`` from a request path.

    ``/api/admin/<resource>/...`` takes the segment after ``admin`` as the
    target type; other routes use the first segment after ``/api``. The
    target id is the *last* UUID segment, so nested routes such as
    ``/api/servers/<id>/start`` still resolve to the resource id. The action
    segment is the first non-id segment after the resource id (or after the
    resource when there is no id, e.g. ``bulk-action``).
    """
    stripped = path.strip("/")
    if not stripped:
        return "unknown", None, None
    parts = stripped.split("/")
    if parts[0] != "api" or len(parts) < 2:
        return "unknown", None, None

    resource_index = 2 if len(parts) >= 3 and parts[1] == "admin" else 1
    if len(parts) <= resource_index:
        return "unknown", None, None
    target_type = parts[resource_index]

    target_id: uuid.UUID | None = None
    target_index: int | None = None
    for idx in range(len(parts) - 1, resource_index, -1):
        try:
            target_id = uuid.UUID(parts[idx])
        except ValueError:
            continue
        target_index = idx
        break

    action_segment: str | None = None
    if target_index is not None and target_index + 1 < len(parts):
        action_segment = parts[target_index + 1]
    elif target_id is None and len(parts) > resource_index + 1:
        action_segment = parts[resource_index + 1]

    return target_type, target_id, action_segment


class AuditMiddleware(BaseHTTPMiddleware):
    """
    Middleware that automatically logs state-changing requests.
    Captures: actor_id, action, target_type, target_id, IP, user_agent,
    before_state, after_state
    """

    # Skip these paths
    SKIP_PATHS = [
        "/api/health",
        "/api/docs",
        "/api/openapi.json",
        "/api/ws",
        "/api/metrics",
    ]

    # Skip these methods
    SKIP_METHODS = ["GET", "HEAD", "OPTIONS"]

    def __init__(self, app: ASGIApp):
        super().__init__(app)

    async def dispatch(self, request: Request, call_next):
        # Skip if method or path should not be logged
        if request.method in self.SKIP_METHODS:
            return await call_next(request)

        path = request.url.path
        if any(path.startswith(skip) for skip in self.SKIP_PATHS):
            return await call_next(request)

        # Explicit audit pockets already logged this mutation fail-closed in
        # the handler transaction; a generic row would duplicate it.
        if _is_explicitly_audited(request.method, path):
            return await call_next(request)

        # Capture before state for PUT/PATCH/DELETE
        before_state = {}
        if request.method in ["PUT", "PATCH", "DELETE"]:
            before_state = await self._capture_before_state(request)

        # Process request
        response = await call_next(request)

        # Log after response (for successful requests)
        if response.status_code < 400:
            try:
                await self._log_activity(request, response, before_state)
            except Exception:
                # Don't fail the request if logging fails
                logger.exception("Audit logging error")

        return response

    async def _capture_before_state(self, request: Request) -> dict[str, Any]:
        """Capture state before modification"""
        target_type, target_id, _action_segment = _parse_target(request.url.path)
        if target_id is None:
            return {}
        try:
            return await self._fetch_record(target_type, str(target_id))
        except Exception:
            return {}

    async def _fetch_record(self, target_type: str, target_id: str) -> dict[str, Any]:
        """Fetch record from database before modification"""
        async with AsyncSessionLocal() as db:
            if target_type == "users":
                from app.models.user import User

                result = await db.execute(select(User).where(User.id == uuid.UUID(target_id)))
                user = result.scalar_one_or_none()
                if user:
                    return {
                        "id": str(user.id),
                        "username": user.username,
                        "email": user.email,
                        "role": user.role,
                        "is_active": user.is_active,
                    }
            elif target_type == "servers":
                from app.models.server import Server

                result = await db.execute(select(Server).where(Server.id == uuid.UUID(target_id)))
                server = result.scalar_one_or_none()
                if server:
                    return {
                        "id": str(server.id),
                        "name": server.name,
                        "status": server.status,
                        "plan_id": str(server.plan_id) if server.plan_id else None,
                    }
            elif target_type == "plans":
                from app.models.server_plan import ServerPlan

                result = await db.execute(
                    select(ServerPlan).where(ServerPlan.id == uuid.UUID(target_id))
                )
                plan = result.scalar_one_or_none()
                if plan:
                    return {
                        "id": str(plan.id),
                        "name": plan.name,
                        "slug": plan.slug,
                        "is_active": plan.is_active,
                        "is_public": plan.is_public,
                    }

        return {}

    async def _get_user_from_token(self, request: Request) -> User | None:
        """Decode JWT from Authorization header to get the user."""
        auth_header = request.headers.get("authorization", "")
        if not auth_header.startswith("Bearer "):
            return None
        token = auth_header[7:]
        try:
            payload = await token_signing.verify_access_token(token)
            username = payload.get("sub")
            if not username:
                return None
            async with AsyncSessionLocal() as db:
                result = await db.execute(select(User).where(User.username == username))
                return result.scalar_one_or_none()
        except jwt.InvalidTokenError:
            return None

    def _get_auth_info(self, request: Request) -> dict[str, Any]:
        """Extract authentication method and scopes from request state."""
        auth_context = getattr(request.state, "auth_context", None)
        if not auth_context:
            return {"auth_method": "anonymous"}
        info = {"auth_method": auth_context.auth_method}
        if auth_context.auth_method == "api_token":
            info["token_scopes"] = auth_context.token_scopes
            info["api_token_id"] = auth_context.api_token_id
        return info

    async def _log_activity(
        self, request: Request, response: Response, before_state: dict[str, Any]
    ):
        """Log the activity"""

        # Get user from JWT token in Authorization header
        user = await self._get_user_from_token(request)
        user_id = str(user.id) if user else None

        # Extract target info from path (last UUID segment; /api/admin/<type>)
        path = request.url.path
        target_type, target_id, action_segment = _parse_target(path)
        action = request.method.lower()

        if target_type != "unknown":
            # Refine action based on HTTP method and path. PATCH updates use
            # the same ``update_<target>`` name as PUT (never bare ``patch``);
            # a POST sub-action segment names the action (``disable_users``).
            if request.method == "POST":
                if action_segment:
                    action = f"{action_segment}_{target_type}"
                else:
                    action = f"create_{target_type}"
            elif request.method in ("PUT", "PATCH"):
                action = f"update_{target_type}"
            elif request.method == "DELETE":
                action = f"delete_{target_type}"

        # Get client info
        ip_address = request.client.host if request.client else None
        user_agent = request.headers.get("user-agent")

        # Build details
        details = {
            "method": request.method,
            "path": path,
            "status_code": response.status_code,
        }

        # Enrich with auth info
        details.update(self._get_auth_info(request))

        # Enrich with actor info if available
        if user:
            details["actor_username"] = user.username
            details["actor_role"] = user.role
            if user.email:
                details["actor_email"] = user.email

        # Get correlation ID from context
        cid = correlation_id.get("")
        request_id = uuid.UUID(cid) if cid else None

        # Log to database
        async with AsyncSessionLocal() as db:
            log = ActivityLog(
                actor_id=uuid.UUID(user_id) if user_id else None,
                action=action,
                target_type=target_type,
                target_id=target_id,
                details=details,
                before_state=before_state,
                # after_state stays {} here: BaseHTTPMiddleware hands back a
                # streaming response wrapper, so capturing the JSON body would
                # require buffering/replaying every response. Explicit audit
                # pockets populate after_state from bounded snapshots instead.
                after_state={},
                ip_address=ip_address,
                user_agent=user_agent,
                request_id=request_id,
            )
            db.add(log)
            await db.commit()
