# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Schedule run-history recording with a bounded per-schedule retention cap.

Recording is best-effort from the firing paths: the schedule's own outcome
fields are already committed before history is attempted, so a history write
failure never changes whether an action fired. Retention keeps only the most
recent ``HISTORY_RETENTION_PER_SCHEDULE`` rows per schedule, pruned inline on
each insert (the same bounded-batch spirit as the log purge tasks).
"""

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.schedule_run_history import ScheduleRunHistory
from app.services.schedule_cron import to_naive_utc

logger = get_logger(__name__)

HISTORY_RETENTION_PER_SCHEDULE = 100


async def record_schedule_run(
    db: AsyncSession,
    *,
    schedule_kind: str,
    schedule_id: uuid.UUID,
    user_id: uuid.UUID,
    outcome: str,
    occurrence_at: datetime,
    reason_code: str | None = None,
    detail: str | None = None,
    missed_count: int = 0,
    result_id: uuid.UUID | None = None,
    evaluated_at: datetime | None = None,
) -> ScheduleRunHistory:
    """Insert one history row, prune beyond the cap, and commit."""
    evaluated = to_naive_utc(evaluated_at) if evaluated_at is not None else utc_now()
    row = ScheduleRunHistory(
        schedule_kind=schedule_kind,
        schedule_id=schedule_id,
        server_schedule_id=schedule_id if schedule_kind == "server" else None,
        job_schedule_id=schedule_id if schedule_kind == "job" else None,
        user_id=user_id,
        outcome=outcome,
        reason_code=(reason_code or "")[:64] or None,
        detail=(detail or "")[:500] or None,
        occurrence_at=to_naive_utc(occurrence_at),
        evaluated_at=evaluated,
        missed_count=max(0, int(missed_count or 0)),
        result_id=result_id,
        created_at=evaluated,
    )
    db.add(row)
    await db.flush()
    stale_ids = (
        await db.scalars(
            select(ScheduleRunHistory.id)
            .where(
                ScheduleRunHistory.schedule_kind == schedule_kind,
                ScheduleRunHistory.schedule_id == schedule_id,
            )
            .order_by(ScheduleRunHistory.evaluated_at.desc(), ScheduleRunHistory.id.desc())
            .offset(HISTORY_RETENTION_PER_SCHEDULE)
        )
    ).all()
    if stale_ids:
        await db.execute(delete(ScheduleRunHistory).where(ScheduleRunHistory.id.in_(stale_ids)))
    await db.commit()
    return row


async def record_schedule_run_best_effort(db: AsyncSession, **kwargs: Any) -> bool:
    """Record history without letting a history failure alter the firing outcome."""
    try:
        await record_schedule_run(db, **kwargs)
        return True
    except Exception:
        try:
            await db.rollback()
        except Exception:
            pass
        logger.warning(
            "Schedule run history recording failed",
            extra={"schedule_kind": kwargs.get("schedule_kind")},
        )
        return False


async def list_schedule_runs(
    db: AsyncSession,
    *,
    schedule_kind: str,
    schedule_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
    limit: int = 25,
) -> list[dict[str, Any]]:
    """Most recent run history for one schedule, newest first."""
    query = select(ScheduleRunHistory).where(
        ScheduleRunHistory.schedule_kind == schedule_kind,
        ScheduleRunHistory.schedule_id == schedule_id,
    )
    if user_id is not None:
        query = query.where(ScheduleRunHistory.user_id == user_id)
    query = query.order_by(
        ScheduleRunHistory.evaluated_at.desc(), ScheduleRunHistory.id.desc()
    ).limit(max(1, min(int(limit or 25), 100)))
    rows = (await db.scalars(query)).all()
    return [row.to_dict() for row in rows]
