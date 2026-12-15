# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Composed server snapshot endpoints (owner-scoped).

Create captures one offline backup per mounted volume plus the server's
verified launch provenance; restore recreates through the approved
recreation flow with freshly restored destination volumes. Deleting a
snapshot removes only the snapshot row — referenced volume backups follow
the normal backup retention lifecycle and are not deleted eagerly.
"""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import limiter
from app.api.servers import (
    _LAUNCH_ERRORS,
    ServerResponse,
    _invalidate_server_list_cache,
    _launch_http_error,
    _launch_response,
)
from app.api.volume_backups import recovery_service
from app.container.factory import get_driver
from app.core.permissions import Permission
from app.db.session import get_db
from app.dependencies import require_permissions
from app.models.user import User
from app.schemas.server_queue import QueuedServerResponse
from app.schemas.server_snapshot import (
    ServerSnapshotCreateRequest,
    ServerSnapshotPage,
    ServerSnapshotResponse,
    ServerSnapshotRestoreRequest,
)
from app.services.server_launch_service import LaunchError
from app.services.server_recreation_service import ProvenanceError
from app.services.server_snapshot_service import ServerSnapshotService, SnapshotError

router = APIRouter()
ReadActor = Annotated[
    User,
    Depends(require_permissions(Permission.SERVERS_READ_OWN, Permission.SERVERS_READ_ALL)),
]
WriteActor = Annotated[User, Depends(require_permissions(Permission.SERVERS_WRITE_OWN))]
Database = Annotated[AsyncSession, Depends(get_db)]


def _error(error):
    return HTTPException(status_code=error.status_code, detail={"code": error.code})


async def _snapshot_service(db):
    return ServerSnapshotService(db, backup_service=await recovery_service(db))


@router.post(
    "/{server_id}/snapshots",
    status_code=202,
    response_model=ServerSnapshotResponse,
)
@limiter.limit("10/minute")
async def create_server_snapshot(
    request: Request,
    server_id: UUID,
    body: ServerSnapshotCreateRequest,
    current_user: WriteActor,
    db: Database,
    response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        service = await _snapshot_service(db)
        return await service.create_snapshot(current_user.id, server_id, body.name)
    except SnapshotError as error:
        raise _error(error) from error


@router.get("/{server_id}/snapshots", response_model=ServerSnapshotPage)
async def list_server_snapshots(
    server_id: UUID,
    current_user: ReadActor,
    db: Database,
    response: Response,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        service = await _snapshot_service(db)
        return await service.list_snapshots(
            current_user.id, server_id, page=page, page_size=page_size
        )
    except SnapshotError as error:
        raise _error(error) from error


@router.get("/{server_id}/snapshots/{snapshot_id}", response_model=ServerSnapshotResponse)
async def get_server_snapshot(
    server_id: UUID,
    snapshot_id: UUID,
    current_user: ReadActor,
    db: Database,
    response: Response,
):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        service = await _snapshot_service(db)
        return await service.get_snapshot(current_user.id, server_id, snapshot_id)
    except SnapshotError as error:
        raise _error(error) from error


@router.delete("/{server_id}/snapshots/{snapshot_id}", status_code=204)
async def delete_server_snapshot(
    server_id: UUID,
    snapshot_id: UUID,
    current_user: WriteActor,
    db: Database,
):
    try:
        service = await _snapshot_service(db)
        await service.delete_snapshot(current_user.id, server_id, snapshot_id)
    except SnapshotError as error:
        raise _error(error) from error
    return Response(status_code=204)


@router.post(
    "/{server_id}/snapshots/{snapshot_id}/restore",
    response_model=ServerResponse,
    responses={202: {"model": QueuedServerResponse}},
)
@limiter.limit("10/minute")
async def restore_server_snapshot(
    request: Request,
    server_id: UUID,
    snapshot_id: UUID,
    body: ServerSnapshotRestoreRequest,
    current_user: WriteActor,
    db: Database,
):
    """Recreate a server from a ready snapshot with restored volumes."""
    try:
        service = ServerSnapshotService(
            db,
            backup_service=await recovery_service(db),
            driver=await get_driver(),
        )
        outcome = await service.restore_snapshot(
            current_user.id,
            server_id,
            snapshot_id,
            name=body.name,
            plan_id=body.plan_id,
        )
    except SnapshotError as error:
        raise _error(error) from error
    except (ProvenanceError, LaunchError, *_LAUNCH_ERRORS) as error:
        raise _launch_http_error(error) from error
    if isinstance(outcome, QueuedServerResponse):
        return JSONResponse(status_code=202, content=outcome.model_dump(mode="json"))
    await _invalidate_server_list_cache(str(current_user.id))
    return await _launch_response(outcome, db)
