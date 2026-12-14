# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Owner workload-secret routes (JWT only, metadata-only responses).

Secret values are accepted write-only on create/rotate and never returned;
no endpoint exposes ciphertext either. Feature state (flag + configured
keys) is enforced by the service with a sanitized 503 ``secret_unavailable``.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_jwt_auth
from app.core.permissions import Permission
from app.core.security import has_permission
from app.db.session import get_db
from app.dependencies import get_current_active_user, no_store_cache
from app.models.user import User
from app.schemas.workload_secret import (
    WorkloadSecretCreateRequest,
    WorkloadSecretDetail,
    WorkloadSecretListResponse,
    WorkloadSecretRotateRequest,
)
from app.services.workload_secret_service import SecretError, WorkloadSecretService

router = APIRouter()


def _require_secret_permission(permission: str):
    async def checker(
        current_user: Annotated[User, Depends(get_current_active_user)],
        _jwt=Depends(require_jwt_auth()),
    ) -> User:
        if not has_permission(current_user, permission):
            raise HTTPException(status_code=403, detail={"code": "permission_denied"})
        return current_user

    return checker


def _http_error(exc: SecretError) -> HTTPException:
    detail: dict[str, str] = {"code": exc.code}
    if exc.field is not None:
        detail["field"] = exc.field
    return HTTPException(status_code=exc.status_code, detail=detail)


read_user = Annotated[User, Depends(_require_secret_permission(Permission.JOBS_READ_OWN))]
write_user = Annotated[User, Depends(_require_secret_permission(Permission.JOBS_WRITE_OWN))]
db_session = Annotated[AsyncSession, Depends(get_db)]


@router.get("", response_model=WorkloadSecretListResponse)
async def list_workload_secrets(
    response: Response,
    current_user: read_user,
    db: db_session,
) -> WorkloadSecretListResponse:
    no_store_cache(response)
    try:
        items = await WorkloadSecretService(db).list_secrets(current_user)
    except SecretError as exc:
        raise _http_error(exc) from exc
    return WorkloadSecretListResponse(items=items)


@router.post("", response_model=WorkloadSecretDetail, status_code=201)
async def create_workload_secret(
    request: WorkloadSecretCreateRequest,
    response: Response,
    current_user: write_user,
    db: db_session,
) -> WorkloadSecretDetail:
    no_store_cache(response)
    try:
        return await WorkloadSecretService(db).create_secret(
            current_user,
            name=request.name,
            value=request.value,
            environment_template_id=request.environment_template_id,
        )
    except SecretError as exc:
        raise _http_error(exc) from exc


@router.get("/{secret_id}", response_model=WorkloadSecretDetail)
async def get_workload_secret(
    secret_id: uuid.UUID,
    response: Response,
    current_user: read_user,
    db: db_session,
) -> WorkloadSecretDetail:
    no_store_cache(response)
    try:
        return await WorkloadSecretService(db).get_secret(current_user, secret_id)
    except SecretError as exc:
        raise _http_error(exc) from exc


@router.post("/{secret_id}/rotate", response_model=WorkloadSecretDetail)
async def rotate_workload_secret(
    secret_id: uuid.UUID,
    request: WorkloadSecretRotateRequest,
    response: Response,
    current_user: write_user,
    db: db_session,
) -> WorkloadSecretDetail:
    no_store_cache(response)
    try:
        return await WorkloadSecretService(db).rotate_secret(
            current_user, secret_id, value=request.value
        )
    except SecretError as exc:
        raise _http_error(exc) from exc


@router.post("/{secret_id}/revoke", response_model=WorkloadSecretDetail)
async def revoke_workload_secret(
    secret_id: uuid.UUID,
    response: Response,
    current_user: write_user,
    db: db_session,
) -> WorkloadSecretDetail:
    no_store_cache(response)
    try:
        return await WorkloadSecretService(db).revoke_secret(current_user, secret_id)
    except SecretError as exc:
        raise _http_error(exc) from exc
