# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Owner batch job routes.

JWT clients keep the existing RBAC behaviour. API-token clients are bound to
the token owner and must additionally carry the per-route scope
(``jobs:read`` / ``jobs:submit`` / ``jobs:cancel``); ``require_scopes``
bypasses JWT callers, so interactive sessions are unaffected.
"""

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_scopes
from app.core.permissions import Permission
from app.core.security import has_permission
from app.db.session import get_db
from app.dependencies import get_current_active_user
from app.models.user import User
from app.schemas.batch_job import (
    BatchJobBulkCancelRequest,
    BatchJobBulkCancelResponse,
    BatchJobCloneRequest,
    BatchJobDetail,
    BatchJobGroupCancelResponse,
    BatchJobGroupDetail,
    BatchJobGroupListResponse,
    BatchJobListResponse,
    BatchJobSubmitRequest,
    BatchJobSweepRequest,
    BatchJobTemplateCreateRequest,
    BatchJobTemplateDetail,
    BatchJobTemplateListResponse,
    BatchJobTemplateUpdateRequest,
    EligibleRevisionsResponse,
    JobCapabilitiesResponse,
    JobLogsResponse,
    JobScheduleCreateRequest,
    JobScheduleDetail,
    JobScheduleListResponse,
    JobScheduleUpdateRequest,
    ScheduleRunHistoryItem,
    ScheduleRunHistoryResponse,
)
from app.services.batch_job_service import BatchJobService, JobError
from app.services.batch_job_template_service import BatchJobTemplateService, to_template_detail
from app.services.job_schedule_service import JobScheduleService

router = APIRouter()


def _require_job_permission(permission: str):
    async def checker(
        current_user: Annotated[User, Depends(get_current_active_user)],
    ) -> User:
        if not has_permission(current_user, permission):
            raise HTTPException(
                status_code=403,
                detail={"code": "permission_denied"},
            )
        return current_user

    return checker


def _http_error(exc: JobError) -> HTTPException:
    detail: dict[str, str] = {"code": exc.code}
    if exc.field is not None:
        detail["field"] = exc.field
    return HTTPException(status_code=exc.status_code, detail=detail)


read_user = Annotated[User, Depends(_require_job_permission(Permission.JOBS_READ_OWN))]
write_user = Annotated[User, Depends(_require_job_permission(Permission.JOBS_WRITE_OWN))]
db_session = Annotated[AsyncSession, Depends(get_db)]

read_scope = Depends(require_scopes("jobs:read"))
submit_scope = Depends(require_scopes("jobs:submit"))
cancel_scope = Depends(require_scopes("jobs:cancel"))


@router.get("/capabilities", response_model=JobCapabilitiesResponse, dependencies=[read_scope])
async def job_capabilities(
    current_user: read_user,
    db: db_session,
) -> JobCapabilitiesResponse:
    return await BatchJobService(db).capabilities(current_user)


@router.get(
    "/eligible-revisions", response_model=EligibleRevisionsResponse, dependencies=[read_scope]
)
async def eligible_revisions(
    current_user: read_user,
    db: db_session,
) -> EligibleRevisionsResponse:
    return await BatchJobService(db).eligible_revisions(current_user)


# Recurring job schedules. These routes must stay above ``/{job_id}`` so the
# literal "schedules" segment is never parsed as a job identifier.
@router.get("/schedules", response_model=JobScheduleListResponse, dependencies=[read_scope])
async def list_job_schedules(
    current_user: read_user,
    db: db_session,
) -> JobScheduleListResponse:
    schedules = await JobScheduleService(db).list_schedules(current_user)
    return JobScheduleListResponse(items=[JobScheduleDetail(**s.to_dict()) for s in schedules])


@router.post(
    "/schedules",
    response_model=JobScheduleDetail,
    status_code=201,
    dependencies=[submit_scope],
)
async def create_job_schedule(
    request: JobScheduleCreateRequest,
    current_user: write_user,
    db: db_session,
) -> JobScheduleDetail:
    try:
        schedule = await JobScheduleService(db).create_schedule(current_user, request)
    except JobError as exc:
        raise _http_error(exc) from exc
    return JobScheduleDetail(**schedule.to_dict())


@router.get("/schedules/{schedule_id}", response_model=JobScheduleDetail, dependencies=[read_scope])
async def get_job_schedule(
    schedule_id: uuid.UUID,
    current_user: read_user,
    db: db_session,
) -> JobScheduleDetail:
    try:
        schedule = await JobScheduleService(db).get_schedule(current_user, schedule_id)
    except JobError as exc:
        raise _http_error(exc) from exc
    return JobScheduleDetail(**schedule.to_dict())


@router.put(
    "/schedules/{schedule_id}", response_model=JobScheduleDetail, dependencies=[submit_scope]
)
async def update_job_schedule(
    schedule_id: uuid.UUID,
    request: JobScheduleUpdateRequest,
    current_user: write_user,
    db: db_session,
) -> JobScheduleDetail:
    try:
        schedule = await JobScheduleService(db).update_schedule(current_user, schedule_id, request)
    except JobError as exc:
        raise _http_error(exc) from exc
    return JobScheduleDetail(**schedule.to_dict())


@router.delete("/schedules/{schedule_id}", dependencies=[submit_scope])
async def delete_job_schedule(
    schedule_id: uuid.UUID,
    current_user: write_user,
    db: db_session,
) -> dict[str, str]:
    deleted = await JobScheduleService(db).delete_schedule(current_user, schedule_id)
    if not deleted:
        raise HTTPException(status_code=404, detail={"code": "job_schedule_not_found"})
    return {"message": "Job schedule deleted", "schedule_id": str(schedule_id)}


@router.get(
    "/schedules/{schedule_id}/runs",
    response_model=ScheduleRunHistoryResponse,
    dependencies=[read_scope],
)
async def list_job_schedule_runs(
    schedule_id: uuid.UUID,
    current_user: read_user,
    db: db_session,
) -> ScheduleRunHistoryResponse:
    try:
        runs = await JobScheduleService(db).list_run_history(current_user, schedule_id)
    except JobError as exc:
        raise _http_error(exc) from exc
    return ScheduleRunHistoryResponse(items=[ScheduleRunHistoryItem(**run) for run in runs])


# Saved job templates. These literal routes must stay above ``/{job_id}``
# so the "templates" segment is never parsed as a job identifier. Using a
# template is dialog prefill plus the normal submit path; there is no
# server-side use endpoint (clone already covers resubmitting a stored job).
@router.get("/templates", response_model=BatchJobTemplateListResponse, dependencies=[read_scope])
async def list_job_templates(
    current_user: read_user,
    db: db_session,
) -> BatchJobTemplateListResponse:
    templates = await BatchJobTemplateService(db).list_templates(current_user)
    return BatchJobTemplateListResponse(items=[to_template_detail(t) for t in templates])


@router.post(
    "/templates",
    response_model=BatchJobTemplateDetail,
    status_code=201,
    dependencies=[submit_scope],
)
async def create_job_template(
    request: BatchJobTemplateCreateRequest,
    current_user: write_user,
    db: db_session,
) -> BatchJobTemplateDetail:
    try:
        template = await BatchJobTemplateService(db).create_template(current_user, request)
    except JobError as exc:
        raise _http_error(exc) from exc
    return to_template_detail(template)


@router.get(
    "/templates/{template_id}",
    response_model=BatchJobTemplateDetail,
    dependencies=[read_scope],
)
async def get_job_template(
    template_id: uuid.UUID,
    current_user: read_user,
    db: db_session,
) -> BatchJobTemplateDetail:
    try:
        template = await BatchJobTemplateService(db).get_template(current_user, template_id)
    except JobError as exc:
        raise _http_error(exc) from exc
    return to_template_detail(template)


@router.put(
    "/templates/{template_id}",
    response_model=BatchJobTemplateDetail,
    dependencies=[submit_scope],
)
async def update_job_template(
    template_id: uuid.UUID,
    request: BatchJobTemplateUpdateRequest,
    current_user: write_user,
    db: db_session,
) -> BatchJobTemplateDetail:
    try:
        template = await BatchJobTemplateService(db).update_template(
            current_user, template_id, request
        )
    except JobError as exc:
        raise _http_error(exc) from exc
    return to_template_detail(template)


@router.delete("/templates/{template_id}", dependencies=[submit_scope])
async def delete_job_template(
    template_id: uuid.UUID,
    current_user: write_user,
    db: db_session,
) -> dict[str, str]:
    deleted = await BatchJobTemplateService(db).delete_template(current_user, template_id)
    if not deleted:
        raise HTTPException(status_code=404, detail={"code": "job_template_not_found"})
    return {"message": "Job template deleted", "template_id": str(template_id)}


# Parameter sweeps. These literal routes must stay above ``/{job_id}`` for
# the same reason as the schedules routes.
@router.post(
    "/sweep",
    response_model=BatchJobGroupDetail,
    status_code=202,
    dependencies=[submit_scope],
)
async def submit_sweep(
    request: BatchJobSweepRequest,
    response: Response,
    current_user: write_user,
    db: db_session,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> BatchJobGroupDetail:
    try:
        group = await BatchJobService(db).submit_sweep(current_user, idempotency_key, request)
    except JobError as exc:
        raise _http_error(exc) from exc
    if group.replayed:
        response.status_code = 200
    return group


@router.get("/groups", response_model=BatchJobGroupListResponse, dependencies=[read_scope])
async def list_job_groups(
    current_user: read_user,
    db: db_session,
) -> BatchJobGroupListResponse:
    return await BatchJobService(db).list_groups(current_user)


@router.get("/groups/{group_id}", response_model=BatchJobGroupDetail, dependencies=[read_scope])
async def get_job_group(
    group_id: uuid.UUID,
    current_user: read_user,
    db: db_session,
) -> BatchJobGroupDetail:
    try:
        return await BatchJobService(db).get_group(current_user, group_id)
    except JobError as exc:
        raise _http_error(exc) from exc


@router.post(
    "/groups/{group_id}/cancel",
    response_model=BatchJobGroupCancelResponse,
    dependencies=[cancel_scope],
)
async def cancel_job_group(
    group_id: uuid.UUID,
    current_user: write_user,
    db: db_session,
) -> BatchJobGroupCancelResponse:
    try:
        return await BatchJobService(db).cancel_group(current_user, group_id)
    except JobError as exc:
        raise _http_error(exc) from exc


@router.post("", response_model=BatchJobDetail, status_code=202, dependencies=[submit_scope])
async def submit_job(
    request: BatchJobSubmitRequest,
    response: Response,
    current_user: write_user,
    db: db_session,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> BatchJobDetail:
    try:
        detail = await BatchJobService(db).submit(current_user, idempotency_key, request)
    except JobError as exc:
        raise _http_error(exc) from exc
    if detail.replayed:
        response.status_code = 200
    return detail


@router.post(
    "/bulk-cancel",
    response_model=BatchJobBulkCancelResponse,
    dependencies=[cancel_scope],
)
async def bulk_cancel_jobs(
    request: BatchJobBulkCancelRequest,
    current_user: write_user,
    db: db_session,
) -> BatchJobBulkCancelResponse:
    return await BatchJobService(db).bulk_cancel(current_user, request.job_ids)


@router.get("", response_model=BatchJobListResponse, dependencies=[read_scope])
async def list_jobs(
    current_user: read_user,
    db: db_session,
    state: Annotated[str, Query()] = "all",
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query()] = None,
) -> BatchJobListResponse:
    try:
        return await BatchJobService(db).list(
            current_user,
            state_filter=state,
            limit=limit,
            cursor=cursor,
        )
    except JobError as exc:
        raise _http_error(exc) from exc


@router.get("/{job_id}", response_model=BatchJobDetail, dependencies=[read_scope])
async def get_job(
    job_id: uuid.UUID,
    current_user: read_user,
    db: db_session,
) -> BatchJobDetail:
    try:
        return await BatchJobService(db).get(current_user, job_id)
    except JobError as exc:
        raise _http_error(exc) from exc


@router.post("/{job_id}/cancel", response_model=BatchJobDetail, dependencies=[cancel_scope])
async def cancel_job(
    job_id: uuid.UUID,
    current_user: write_user,
    db: db_session,
) -> BatchJobDetail:
    try:
        return await BatchJobService(db).cancel(current_user, job_id)
    except JobError as exc:
        raise _http_error(exc) from exc


@router.post(
    "/{job_id}/clone",
    response_model=BatchJobDetail,
    status_code=202,
    dependencies=[submit_scope],
)
async def clone_job(
    job_id: uuid.UUID,
    response: Response,
    current_user: write_user,
    db: db_session,
    request: BatchJobCloneRequest | None = None,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> BatchJobDetail:
    try:
        detail = await BatchJobService(db).clone(
            current_user, job_id, request, idempotency_key=idempotency_key
        )
    except JobError as exc:
        raise _http_error(exc) from exc
    if detail.replayed:
        response.status_code = 200
    return detail


@router.get("/{job_id}/logs", response_model=JobLogsResponse, dependencies=[read_scope])
async def job_logs(
    job_id: uuid.UUID,
    current_user: read_user,
    db: db_session,
) -> JobLogsResponse:
    try:
        return await BatchJobService(db).logs(current_user, job_id)
    except JobError as exc:
        raise _http_error(exc) from exc


@router.get("/{job_id}/logs/download", dependencies=[read_scope])
async def job_logs_download(
    job_id: uuid.UUID,
    current_user: read_user,
    db: db_session,
    tail: Annotated[int, Query(ge=1, le=100000)] | None = None,
):
    """Download the job's retained log payload as a plain-text attachment.

    Owner/scope rules match the JSON logs endpoint exactly. The retained
    payload is already size- and time-bounded by the job runtime; ``tail``
    additionally limits the download to the last N lines. Jobs whose logs
    are pending, unavailable or expired have no downloadable text (404
    ``logs_unavailable``) — the JSON endpoint remains the state surface.
    """
    try:
        result = await BatchJobService(db).logs(current_user, job_id)
    except JobError as exc:
        raise _http_error(exc) from exc
    if result.text is None or result.state not in ("available", "truncated"):
        raise HTTPException(status_code=404, detail={"code": "logs_unavailable"})
    text = result.text
    if tail is not None:
        lines = text.splitlines()
        if len(lines) > tail:
            text = "\n".join(lines[-tail:])
    return Response(
        content=text,
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="job-{job_id}-logs.txt"',
            "Cache-Control": "private, no-store",
        },
    )
