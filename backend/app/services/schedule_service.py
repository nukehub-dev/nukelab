# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Server schedule service for cron-based server scheduling.

Timing contract: ``next_run_at``/``last_run_at`` are naive UTC (the column
type), computed in the schedule's named timezone (see ``schedule_cron``).
Occurrences older than the misfire grace window are skipped with a missed
count instead of firing late, and failures back next_run_at off exponentially
instead of refiring on every scheduler tick.
"""

import contextlib
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import and_, inspect, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.container.factory import get_fresh_driver
from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.schedule_run_history import (
    OUTCOME_FAILED,
    OUTCOME_FIRED,
    OUTCOME_SKIPPED,
    SCHEDULE_KIND_SERVER,
)
from app.models.server import Server
from app.models.server_schedule import ServerSchedule
from app.services.notification_service import NotificationService, broadcast_server_status_change
from app.services.schedule_cron import (
    count_occurrences,
    is_misfire,
    next_run_after,
    next_run_after_failure,
    to_naive_utc,
    validate_timezone,
)
from app.services.schedule_cron import (
    get_next_run as _cron_next_run,
)
from app.services.schedule_cron import (
    validate_cron as _cron_validate,
)
from app.services.schedule_history_service import (
    list_schedule_runs,
    record_schedule_run_best_effort,
)
from app.services.server_lifecycle_service import ServerLifecycleService
from app.services.server_termination_service import ServerTerminationService

logger = get_logger(__name__)


def _validate_cron(cron_expression: str, timezone: str = "UTC") -> None:
    """Validate a cron expression (and timezone) using croniter."""
    _cron_validate(cron_expression, timezone)


def _get_next_run(
    cron_expression: str, timezone: str = "UTC", base: datetime | None = None
) -> datetime:
    """Next run time from cron expression, computed in ``timezone``.

    Returns naive UTC for storage. ``base`` may be a naive UTC instant or a
    timezone-aware datetime.
    """
    return _cron_next_run(cron_expression, timezone, base=base)


class ScheduleService:
    """Server schedule business logic"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def _record_run(self, schedule: ServerSchedule, **kwargs: Any) -> None:
        await record_schedule_run_best_effort(
            self.db,
            schedule_kind=SCHEDULE_KIND_SERVER,
            schedule_id=schedule.id,
            user_id=schedule.user_id,
            **kwargs,
        )

    async def get_schedules_for_server(
        self, server_id: str, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """Get all schedules for a server"""
        query = select(ServerSchedule).where(ServerSchedule.server_id == uuid.UUID(server_id))

        if user_id:
            query = query.where(ServerSchedule.user_id == uuid.UUID(user_id))

        query = query.order_by(ServerSchedule.created_at.desc())

        result = await self.db.execute(query)
        schedules = result.scalars().all()

        return [s.to_dict() for s in schedules]

    async def list_run_history(
        self, schedule_id: str, user_id: str, limit: int = 25
    ) -> list[dict[str, Any]]:
        """Run history for one owned schedule; raises ValueError when not owned."""
        schedule = await self.db.scalar(
            select(ServerSchedule).where(
                and_(
                    ServerSchedule.id == uuid.UUID(schedule_id),
                    ServerSchedule.user_id == uuid.UUID(user_id),
                )
            )
        )
        if schedule is None:
            raise ValueError("Schedule not found")
        return await list_schedule_runs(
            self.db,
            schedule_kind=SCHEDULE_KIND_SERVER,
            schedule_id=schedule.id,
            user_id=schedule.user_id,
            limit=limit,
        )

    async def create_schedule(
        self,
        server_id: str,
        user_id: str,
        action: str,
        cron_expression: str,
        timezone: str = "UTC",
        is_active: bool = True,
    ) -> ServerSchedule:
        """Create a new schedule for a server"""

        # Validate action
        if action not in ["start", "stop", "restart"]:
            raise ValueError(f"Invalid action: {action}. Must be start, stop, or restart")

        # Validate cron expression and timezone
        timezone = validate_timezone(timezone)
        _validate_cron(cron_expression, timezone)

        schedule = ServerSchedule(
            server_id=uuid.UUID(server_id),
            user_id=uuid.UUID(user_id),
            action=action,
            cron_expression=cron_expression,
            timezone=timezone,
            is_active=is_active,
            next_run_at=_get_next_run(cron_expression, timezone),
        )

        self.db.add(schedule)
        await self.db.commit()
        await self.db.refresh(schedule)

        return schedule

    async def update_schedule(
        self,
        schedule_id: str,
        user_id: str,
        action: str | None = None,
        cron_expression: str | None = None,
        timezone: str | None = None,
        is_active: bool | None = None,
    ) -> ServerSchedule:
        """Update an existing schedule"""

        result = await self.db.execute(
            select(ServerSchedule).where(
                and_(
                    ServerSchedule.id == uuid.UUID(schedule_id),
                    ServerSchedule.user_id == uuid.UUID(user_id),
                )
            )
        )
        schedule = result.scalar_one_or_none()

        if not schedule:
            raise ValueError("Schedule not found")

        timing_changed = False
        if action is not None:
            if action not in ["start", "stop", "restart"]:
                raise ValueError(f"Invalid action: {action}")
            schedule.action = action

        if cron_expression is not None:
            _validate_cron(cron_expression, timezone or schedule.timezone)
            schedule.cron_expression = cron_expression
            timing_changed = True

        if timezone is not None:
            schedule.timezone = validate_timezone(timezone)
            timing_changed = True

        if is_active is not None:
            schedule.is_active = is_active

        if timing_changed:
            schedule.consecutive_failures = 0
            schedule.last_error = None

        schedule.next_run_at = _get_next_run(schedule.cron_expression, schedule.timezone)

        await self.db.commit()
        await self.db.refresh(schedule)

        return schedule

    async def delete_schedule(self, schedule_id: str, user_id: str) -> bool:
        """Delete a schedule"""
        result = await self.db.execute(
            select(ServerSchedule).where(
                and_(
                    ServerSchedule.id == uuid.UUID(schedule_id),
                    ServerSchedule.user_id == uuid.UUID(user_id),
                )
            )
        )
        schedule = result.scalar_one_or_none()

        if not schedule:
            return False

        await self.db.delete(schedule)
        await self.db.commit()
        return True

    async def get_due_schedules(self, now: datetime | None = None) -> list[ServerSchedule]:
        """Get all schedules that are due to run"""
        due_before = to_naive_utc(now) if now is not None else utc_now()
        result = await self.db.execute(
            select(ServerSchedule).where(
                and_(
                    ServerSchedule.is_active,
                    ServerSchedule.next_run_at <= due_before,
                )
            )
        )
        return result.scalars().all()

    async def execute_schedule(
        self, schedule: ServerSchedule, now: datetime | None = None
    ) -> dict[str, Any]:
        """Execute through shared admission using one loop-owned runtime driver."""
        # Earlier actions may have rolled back read transactions, expiring every
        # ORM row in a scanner's list. ORM identity remains available without I/O.
        identity = inspect(schedule).identity
        schedule_id = identity[0] if identity else schedule.id
        schedule = await self.db.get(ServerSchedule, schedule_id, populate_existing=True)
        if schedule is None:
            return {"success": False, "error": "Schedule not found"}
        server_id, action = schedule.server_id, schedule.action
        cron, timezone = schedule.cron_expression, schedule.timezone
        now_naive = to_naive_utc(now) if now is not None else utc_now()
        scheduled_for = schedule.next_run_at

        # Misfire policy: an occurrence missed by more than the grace window
        # is skipped (counted), never fired late.
        if scheduled_for is not None and is_misfire(scheduled_for, now_naive):
            missed = count_occurrences(cron, timezone, scheduled_for, now_naive)
            schedule.missed_count = (schedule.missed_count or 0) + missed
            schedule.next_run_at = next_run_after(cron, timezone, now_naive)
            schedule.consecutive_failures = 0
            schedule.last_error = None
            schedule.last_outcome = OUTCOME_SKIPPED
            await self.db.commit()
            await self._record_run(
                schedule,
                outcome=OUTCOME_SKIPPED,
                reason_code="misfire",
                detail=f"Skipped {missed} missed occurrence(s)",
                occurrence_at=scheduled_for,
                evaluated_at=now_naive,
                missed_count=missed,
            )
            return {
                "success": False,
                "skipped": True,
                "error": "misfire_skipped",
                "missed_count": missed,
            }

        result = await self.db.execute(
            select(Server).where(Server.id == server_id).execution_options(populate_existing=True)
        )
        server = result.scalar_one_or_none()
        if server is None:
            schedule.is_active = False
            schedule.last_error = "Server not found"
            schedule.last_outcome = OUTCOME_FAILED
            schedule.consecutive_failures = (schedule.consecutive_failures or 0) + 1
            schedule.next_run_at = next_run_after(cron, timezone, now_naive)
            await self.db.commit()
            await self._record_run(
                schedule,
                outcome=OUTCOME_FAILED,
                reason_code="server_not_found",
                detail="Server not found",
                occurrence_at=scheduled_for or now_naive,
                evaluated_at=now_naive,
            )
            return {"success": False, "error": "Server not found"}
        owner_id, server_name, plan_id = server.user_id, server.name, server.plan_id
        original_status = server.status
        success, message = False, ""
        outcome = OUTCOME_SKIPPED
        outcome_reason: str | None = "not_needed"
        runtime = None
        try:
            # Paused semantics: start resumes in place, stop stops and
            # releases reservations, restart unpauses then restarts. The
            # lifecycle/termination services own those transitions.
            needs_action = (
                (action == "start" and original_status != "running")
                or (action == "stop" and original_status != "stopped")
                or (action == "restart" and original_status in ("running", "paused"))
            )
            if needs_action:
                outcome = OUTCOME_FIRED
                outcome_reason = None
                runtime = await get_fresh_driver()
                if action == "stop":
                    server = await ServerTerminationService(self.db, runtime).stop(
                        server_id, owner_id
                    )
                    server.stop_reason = "scheduled_stop"
                    # Billing intentionally happens outside admission/runtime locks.
                    if plan_id:
                        from app.models.server_plan import ServerPlan
                        from app.services.credit_service import CreditService

                        plan = await self.db.get(ServerPlan, plan_id)
                        if plan:
                            await CreditService(self.db).reconcile_server_billing(server, plan)
                    status, verb = "stopped", "stopped"
                else:
                    lifecycle = ServerLifecycleService(self.db, runtime)
                    if action == "start":
                        server = await lifecycle.start(server_id, owner_id=owner_id)
                        verb = "started"
                    else:
                        server = await lifecycle.restart(server_id, owner_id=owner_id)
                        verb = "restarted"
                    status = "running"
                success = True
                message = f"Server '{server_name}' {verb} by schedule"
                await NotificationService(self.db).create(
                    user_id=owner_id,
                    title="Schedule Executed",
                    message=message,
                    type="server",
                    severity="info",
                    action_url=f"/servers/{server_id}",
                    event_key="schedule_run",
                )
                # Bounded server-family system event for the committed
                # scheduled transition (best-effort; never raises).
                from app.services.system_webhook_service import (
                    EVENT_SERVER_STARTED,
                    EVENT_SERVER_STOPPED,
                    emit_server_system_webhook,
                )

                if action == "stop":
                    await emit_server_system_webhook(
                        self.db,
                        EVENT_SERVER_STOPPED,
                        server_id=str(server_id),
                        state="stopped",
                        outcome_code="scheduled_stop",
                    )
                else:
                    await emit_server_system_webhook(
                        self.db,
                        EVENT_SERVER_STARTED,
                        server_id=str(server_id),
                        state=status,
                        outcome_code="restarted" if action == "restart" else "scheduled_start",
                    )
                await broadcast_server_status_change(
                    owner_id,
                    str(server_id),
                    status,
                    *([{"stop_reason": "scheduled_stop"}] if action == "stop" else []),
                )
            # Refresh after the lifecycle boundary expired the scanner's ORM rows.
            current = await self.db.get(ServerSchedule, schedule_id, populate_existing=True)
            if current is not None:
                current.last_run_at = now_naive
                current.run_count = (current.run_count or 0) + 1
                current.next_run_at = _get_next_run(cron, timezone, base=now_naive)
                current.consecutive_failures = 0
                current.last_error = None
                current.last_outcome = outcome
                await self.db.commit()
                await self._record_run(
                    current,
                    outcome=outcome,
                    reason_code=outcome_reason,
                    detail=message or None,
                    occurrence_at=scheduled_for or now_naive,
                    evaluated_at=now_naive,
                )
            return {"success": success, "message": message}
        except Exception as exc:
            await self.db.rollback()
            code = getattr(exc, "code", "Scheduled action failed")
            logger.exception("Scheduled action failed", extra={"server_id": str(server_id)})
            # Failure backoff: advance to the next cron occurrence *and* past
            # the exponential backoff so the 60s scheduler tick cannot refire.
            try:
                current = await self.db.get(ServerSchedule, schedule_id, populate_existing=True)
                if current is not None:
                    failures = (current.consecutive_failures or 0) + 1
                    current.consecutive_failures = failures
                    current.last_error = str(code)[:500]
                    current.last_outcome = OUTCOME_FAILED
                    current.next_run_at = next_run_after_failure(
                        cron, timezone, now_naive, failures
                    )
                    await self.db.commit()
                    skipped_between = 0
                    if scheduled_for is not None and current.next_run_at is not None:
                        skipped_between = count_occurrences(
                            cron,
                            timezone,
                            scheduled_for,
                            current.next_run_at,
                            start_inclusive=False,
                            end_inclusive=False,
                        )
                    if skipped_between:
                        current.missed_count = (current.missed_count or 0) + skipped_between
                        await self.db.commit()
                    await record_schedule_run_best_effort(
                        self.db,
                        schedule_kind=SCHEDULE_KIND_SERVER,
                        schedule_id=schedule_id,
                        user_id=current.user_id,
                        outcome=OUTCOME_FAILED,
                        reason_code=str(code)[:64],
                        detail=str(code)[:500],
                        occurrence_at=scheduled_for or now_naive,
                        evaluated_at=now_naive,
                        missed_count=skipped_between,
                    )
            except Exception:
                with contextlib.suppress(Exception):
                    await self.db.rollback()
                logger.warning("Failed to persist schedule failure backoff")
            return {"success": False, "error": code}
        finally:
            if runtime is not None:
                with contextlib.suppress(Exception):
                    await runtime.close()
