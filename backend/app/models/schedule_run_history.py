# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Bounded per-run outcome history shared by server and job schedules."""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.time_utils import utc_now
from app.db.base import Base

SCHEDULE_KIND_SERVER = "server"
SCHEDULE_KIND_JOB = "job"

OUTCOME_FIRED = "fired"
OUTCOME_SKIPPED = "skipped"
OUTCOME_FAILED = "failed"


class ScheduleRunHistory(Base):
    """One evaluated schedule occurrence: fired, skipped, or failed with a reason."""

    __tablename__ = "schedule_run_history"
    __table_args__ = (
        Index(
            "ix_schedule_run_history_schedule",
            "schedule_kind",
            "schedule_id",
            "evaluated_at",
            "id",
        ),
        Index("ix_schedule_run_history_user", "user_id", "evaluated_at", "id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    schedule_kind = Column(String(20), nullable=False)
    # Generic identity of the owning schedule; the kind-specific FK below
    # enforces cascade cleanup when that schedule is deleted.
    schedule_id = Column(UUID(as_uuid=True), nullable=False)
    server_schedule_id = Column(
        UUID(as_uuid=True),
        ForeignKey("server_schedules.id", ondelete="CASCADE"),
        nullable=True,
    )
    job_schedule_id = Column(
        UUID(as_uuid=True),
        ForeignKey("job_schedules.id", ondelete="CASCADE"),
        nullable=True,
    )
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    outcome = Column(String(20), nullable=False)
    reason_code = Column(String(64), nullable=True)
    detail = Column(String(500), nullable=True)
    # Naive UTC instants, matching the schedule storage contract.
    occurrence_at = Column(DateTime, nullable=False)
    evaluated_at = Column(DateTime, nullable=False, default=utc_now)
    missed_count = Column(Integer, nullable=False, default=0, server_default="0")
    # Batch job created by a job-schedule firing, when one was created.
    result_id = Column(UUID(as_uuid=True), nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)

    def to_dict(self):
        return {
            "id": str(self.id),
            "schedule_kind": self.schedule_kind,
            "schedule_id": str(self.schedule_id),
            "outcome": self.outcome,
            "reason_code": self.reason_code,
            "detail": self.detail,
            "occurrence_at": self.occurrence_at.isoformat() if self.occurrence_at else None,
            "evaluated_at": self.evaluated_at.isoformat() if self.evaluated_at else None,
            "missed_count": self.missed_count or 0,
            "result_id": str(self.result_id) if self.result_id else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
