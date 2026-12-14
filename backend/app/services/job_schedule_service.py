# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Recurring batch job schedules: frozen payloads fired through submit.

Each firing calls :meth:`BatchJobService.submit` with a server-derived
idempotency key hashed from the schedule id and the firing occurrence, so a
retried evaluation of the same occurrence replays the original job instead
of double-firing. Overlapping firings while the owner is at its job caps
fail through the normal submit path and are recorded truthfully below.
"""

import contextlib
import hashlib
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.job_schedule import JobSchedule
from app.models.schedule_run_history import (
    OUTCOME_FAILED,
    OUTCOME_FIRED,
    OUTCOME_SKIPPED,
    SCHEDULE_KIND_JOB,
)
from app.models.user import User
from app.schemas.batch_job import (
    BatchJobSubmitRequest,
    JobInputVolume,
    JobScheduleCreateRequest,
    JobScheduleUpdateRequest,
)
from app.services.batch_job_service import BatchJobService, JobError
from app.services.schedule_cron import (
    count_occurrences,
    get_next_run,
    is_misfire,
    next_run_after,
    next_run_after_failure,
    to_naive_utc,
    validate_cron,
    validate_timezone,
)
from app.services.schedule_history_service import (
    list_schedule_runs,
    record_schedule_run_best_effort,
)

logger = get_logger(__name__)


def derive_firing_idempotency_key(schedule_id: uuid.UUID, occurrence_at: datetime) -> str:
    """Deterministic per-occurrence key: retries of one firing cannot double-fire."""
    material = f"{schedule_id}|{to_naive_utc(occurrence_at).isoformat()}"
    return hashlib.sha256(material.encode()).hexdigest()


class JobScheduleService:
    """Owner-scoped CRUD and firing for recurring job schedules."""

    def __init__(self, db: AsyncSession):
        self.db = db

    # ── CRUD ────────────────────────────────────────────────────────────────

    async def create_schedule(self, user: User, request: JobScheduleCreateRequest) -> JobSchedule:
        jobs = BatchJobService(self.db)
        name = jobs._validate_name(request.name)
        argv = jobs._validate_argv(request.argv)
        max_runtime_seconds = jobs._validate_runtime(request.max_runtime_seconds)
        try:
            timezone = validate_timezone(request.timezone)
            validate_cron(request.cron_expression, timezone)
        except ValueError as exc:
            field = "timezone" if "timezone" in str(exc) else "cron_expression"
            raise JobError("invalid_request", 422, field=field) from exc
        revision = await jobs._require_revision(user, request.revision_id)
        plan = await jobs._require_plan(user, request.plan_id)
        volume = await jobs._require_volume(user, request.volume_id)
        parsed_inputs = jobs._parse_input_volumes(
            getattr(request, "input_volumes", None), volume.id
        )
        input_snapshot = await jobs._require_input_volumes(user, parsed_inputs)

        now = utc_now()
        schedule = JobSchedule(
            user_id=user.id,
            name=name,
            cron_expression=request.cron_expression,
            timezone=timezone,
            is_active=request.is_active,
            revision_id=revision.id,
            plan_id=plan.id,
            volume_id=volume.id,
            argv=argv,
            input_volumes=input_snapshot,
            max_runtime_seconds=max_runtime_seconds,
            next_run_at=get_next_run(request.cron_expression, timezone, base=now),
            run_count=0,
            missed_count=0,
            consecutive_failures=0,
            created_at=now,
            updated_at=now,
        )
        self.db.add(schedule)
        await self.db.commit()
        await self.db.refresh(schedule)
        return schedule

    async def list_schedules(self, user: User) -> list[JobSchedule]:
        rows = (
            await self.db.scalars(
                select(JobSchedule)
                .where(JobSchedule.user_id == user.id)
                .order_by(JobSchedule.created_at.desc(), JobSchedule.id.desc())
                .limit(100)
            )
        ).all()
        return list(rows)

    async def get_schedule(self, user: User, schedule_id: uuid.UUID) -> JobSchedule:
        schedule = await self.db.scalar(
            select(JobSchedule)
            .where(JobSchedule.id == schedule_id, JobSchedule.user_id == user.id)
            .execution_options(populate_existing=True)
        )
        if schedule is None:
            raise JobError("job_schedule_not_found", 404)
        return schedule

    async def update_schedule(
        self, user: User, schedule_id: uuid.UUID, request: JobScheduleUpdateRequest
    ) -> JobSchedule:
        jobs = BatchJobService(self.db)
        schedule = await self.get_schedule(user, schedule_id)
        timing_changed = False

        if request.name is not None:
            schedule.name = jobs._validate_name(request.name)
        if request.argv is not None:
            schedule.argv = jobs._validate_argv(request.argv)
        if request.max_runtime_seconds is not None:
            schedule.max_runtime_seconds = jobs._validate_runtime(request.max_runtime_seconds)
        if request.revision_id is not None:
            schedule.revision_id = (await jobs._require_revision(user, request.revision_id)).id
        if request.plan_id is not None:
            schedule.plan_id = (await jobs._require_plan(user, request.plan_id)).id
        if request.volume_id is not None:
            schedule.volume_id = (await jobs._require_volume(user, request.volume_id)).id
            if request.input_volumes is None and getattr(schedule, "input_volumes", None):
                # The frozen mounts were validated against the old output
                # volume; refuse a change that would make one of them the
                # new output instead of failing every firing later.
                jobs._parse_input_volumes(schedule.input_volumes, schedule.volume_id)
        if request.input_volumes is not None:
            output_id = schedule.volume_id
            if output_id is None:
                raise JobError("volume_unavailable", 422, field="volume_id")
            parsed_inputs = jobs._parse_input_volumes(request.input_volumes, output_id)
            schedule.input_volumes = await jobs._require_input_volumes(user, parsed_inputs)
        new_timezone = schedule.timezone
        if request.timezone is not None:
            try:
                new_timezone = validate_timezone(request.timezone)
            except ValueError as exc:
                raise JobError("invalid_request", 422, field="timezone") from exc
        if request.cron_expression is not None:
            try:
                validate_cron(request.cron_expression, new_timezone)
            except ValueError as exc:
                raise JobError("invalid_request", 422, field="cron_expression") from exc
            schedule.cron_expression = request.cron_expression
            timing_changed = True
        if request.timezone is not None:
            schedule.timezone = new_timezone
            timing_changed = True
        if request.is_active is not None:
            schedule.is_active = request.is_active

        if timing_changed:
            schedule.consecutive_failures = 0
            schedule.last_error = None
            schedule.next_run_at = get_next_run(
                schedule.cron_expression, schedule.timezone, base=utc_now()
            )
        schedule.updated_at = utc_now()
        await self.db.commit()
        await self.db.refresh(schedule)
        return schedule

    async def delete_schedule(self, user: User, schedule_id: uuid.UUID) -> bool:
        schedule = await self.db.scalar(
            select(JobSchedule).where(JobSchedule.id == schedule_id, JobSchedule.user_id == user.id)
        )
        if schedule is None:
            return False
        await self.db.delete(schedule)
        await self.db.commit()
        return True

    async def list_run_history(
        self, user: User, schedule_id: uuid.UUID, limit: int = 25
    ) -> list[dict[str, Any]]:
        schedule = await self.get_schedule(user, schedule_id)
        return await list_schedule_runs(
            self.db,
            schedule_kind=SCHEDULE_KIND_JOB,
            schedule_id=schedule.id,
            user_id=schedule.user_id,
            limit=limit,
        )

    # ── Firing ──────────────────────────────────────────────────────────────

    async def get_due_schedules(
        self, now: datetime | None = None, limit: int = 100
    ) -> list[JobSchedule]:
        due_before = to_naive_utc(now) if now is not None else utc_now()
        rows = (
            await self.db.scalars(
                select(JobSchedule)
                .where(
                    JobSchedule.is_active,
                    JobSchedule.next_run_at <= due_before,
                )
                .order_by(JobSchedule.next_run_at.asc(), JobSchedule.id.asc())
                .limit(limit)
            )
        ).all()
        return list(rows)

    async def _record(self, schedule: JobSchedule, now_naive: datetime, **kwargs: Any) -> None:
        await record_schedule_run_best_effort(
            self.db,
            schedule_kind=SCHEDULE_KIND_JOB,
            schedule_id=schedule.id,
            user_id=schedule.user_id,
            evaluated_at=now_naive,
            **kwargs,
        )

    def _failure_outcome(
        self,
        schedule: JobSchedule,
        *,
        cron: str,
        timezone: str,
        scheduled_for: datetime | None,
        now_naive: datetime,
        reason_code: str,
        detail: str,
    ) -> int:
        """Advance a failed schedule with backoff; returns occurrences skipped over."""
        failures = (schedule.consecutive_failures or 0) + 1
        schedule.consecutive_failures = failures
        schedule.last_error = detail[:500]
        schedule.last_outcome = OUTCOME_FAILED
        schedule.next_run_at = next_run_after_failure(cron, timezone, now_naive, failures)
        schedule.updated_at = now_naive
        skipped_between = 0
        if scheduled_for is not None:
            skipped_between = count_occurrences(
                cron,
                timezone,
                scheduled_for,
                schedule.next_run_at,
                start_inclusive=False,
                end_inclusive=False,
            )
        if skipped_between:
            schedule.missed_count = (schedule.missed_count or 0) + skipped_between
        return skipped_between

    async def execute_schedule(
        self, schedule: JobSchedule, now: datetime | None = None
    ) -> dict[str, Any]:
        """Fire one due occurrence through the normal batch submit path."""
        identity = inspect(schedule).identity
        schedule_id = identity[0] if identity else schedule.id
        schedule = await self.db.get(JobSchedule, schedule_id, populate_existing=True)
        if schedule is None:
            return {"success": False, "error": "job_schedule_not_found"}
        cron, timezone = schedule.cron_expression, schedule.timezone or "UTC"
        frozen = {
            "revision_id": schedule.revision_id,
            "plan_id": schedule.plan_id,
            "volume_id": schedule.volume_id,
            "argv": list(schedule.argv or []),
            "max_runtime_seconds": schedule.max_runtime_seconds,
            "name": schedule.name,
            "input_volumes": [
                {"volume_id": entry.get("volume_id"), "mount_path": entry.get("mount_path")}
                for entry in (getattr(schedule, "input_volumes", None) or [])
                if isinstance(entry, dict)
            ],
        }
        now_naive = to_naive_utc(now) if now is not None else utc_now()
        scheduled_for = schedule.next_run_at

        if scheduled_for is not None and is_misfire(scheduled_for, now_naive):
            missed = count_occurrences(cron, timezone, scheduled_for, now_naive)
            schedule.missed_count = (schedule.missed_count or 0) + missed
            schedule.next_run_at = next_run_after(cron, timezone, now_naive)
            schedule.consecutive_failures = 0
            schedule.last_error = None
            schedule.last_outcome = OUTCOME_SKIPPED
            schedule.updated_at = now_naive
            await self.db.commit()
            await self._record(
                schedule,
                now_naive,
                outcome=OUTCOME_SKIPPED,
                reason_code="misfire",
                detail=f"Skipped {missed} missed occurrence(s)",
                occurrence_at=scheduled_for,
                missed_count=missed,
            )
            return {
                "success": False,
                "skipped": True,
                "error": "misfire_skipped",
                "missed_count": missed,
            }

        occurrence = scheduled_for or now_naive
        missing_reason = None
        if frozen["revision_id"] is None:
            missing_reason = "revision_unavailable"
        elif frozen["plan_id"] is None:
            missing_reason = "plan_unavailable"
        elif frozen["volume_id"] is None:
            missing_reason = "volume_unavailable"

        detail_result: Any = None
        failure: tuple[str, str] | None = None
        if missing_reason is not None:
            failure = (missing_reason, missing_reason)
        else:
            owner = await self.db.get(User, schedule.user_id, populate_existing=True)
            if owner is None:
                failure = ("user_not_found", "Schedule owner not found")
            else:
                try:
                    request = BatchJobSubmitRequest(
                        name=frozen["name"],
                        revision_id=frozen["revision_id"],
                        plan_id=frozen["plan_id"],
                        volume_id=frozen["volume_id"],
                        argv=frozen["argv"],
                        max_runtime_seconds=frozen["max_runtime_seconds"],
                        input_volumes=[
                            JobInputVolume(**entry) for entry in frozen["input_volumes"]
                        ],
                    )
                    key = derive_firing_idempotency_key(schedule_id, occurrence)
                    detail_result = await BatchJobService(self.db).submit(owner, key, request)
                except JobError as exc:
                    with contextlib.suppress(Exception):
                        await self.db.rollback()
                    failure = (exc.code, exc.code)
                except Exception as exc:
                    with contextlib.suppress(Exception):
                        await self.db.rollback()
                    logger.warning(
                        "Job schedule firing failed",
                        extra={
                            "schedule_id": str(schedule_id),
                            "error_class": type(exc).__name__,
                        },
                    )
                    failure = ("submit_failed", "submit_failed")

        # Reload: submit committed/rolled back the session, expiring rows.
        current = await self.db.get(JobSchedule, schedule_id, populate_existing=True)
        if current is None:
            return {"success": False, "error": "job_schedule_not_found"}

        if failure is None:
            current.last_run_at = now_naive
            current.run_count = (current.run_count or 0) + 1
            current.next_run_at = next_run_after(cron, timezone, now_naive)
            current.consecutive_failures = 0
            current.last_error = None
            current.last_outcome = OUTCOME_FIRED
            current.updated_at = now_naive
            await self.db.commit()
            await self._record(
                current,
                now_naive,
                outcome=OUTCOME_FIRED,
                occurrence_at=occurrence,
                result_id=detail_result.id if detail_result is not None else None,
            )
            return {
                "success": True,
                "replayed": bool(getattr(detail_result, "replayed", False)),
                "job_id": str(detail_result.id) if detail_result is not None else None,
            }

        reason_code, detail = failure
        skipped_between = self._failure_outcome(
            current,
            cron=cron,
            timezone=timezone,
            scheduled_for=scheduled_for,
            now_naive=now_naive,
            reason_code=reason_code,
            detail=detail,
        )
        await self.db.commit()
        await self._record(
            current,
            now_naive,
            outcome=OUTCOME_FAILED,
            reason_code=reason_code,
            detail=detail,
            occurrence_at=occurrence,
            missed_count=skipped_between,
        )
        return {"success": False, "error": reason_code, "missed_count": skipped_between}
