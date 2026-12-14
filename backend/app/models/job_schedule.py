# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Recurring batch job schedule: a frozen submit payload plus cron timing."""

import uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Index, Integer, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

# Frozen read-only input mounts [{volume_id, mount_path}] fired with the job.
from app.core.time_utils import utc_now
from app.db.base import Base


class JobSchedule(Base):
    """Owner-scoped recurring submission of one frozen batch-job payload."""

    __tablename__ = "job_schedules"
    __table_args__ = (
        Index("ix_job_schedules_user_next_run", "user_id", "next_run_at", "id"),
        Index(
            "ix_job_schedules_due",
            "next_run_at",
            "id",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(120), nullable=False)
    cron_expression = Column(String(100), nullable=False)
    timezone = Column(String(50), default="UTC")
    is_active = Column(Boolean, nullable=False, default=True, server_default="true")

    # Frozen submit payload, revalidated through the normal submit path at
    # every firing. Mirrors BatchJob FK behaviour.
    revision_id = Column(
        UUID(as_uuid=True),
        ForeignKey("environment_revisions.id", ondelete="RESTRICT"),
        nullable=False,
    )
    plan_id = Column(
        UUID(as_uuid=True),
        ForeignKey("server_plans.id", ondelete="SET NULL"),
        nullable=True,
    )
    volume_id = Column(
        UUID(as_uuid=True),
        ForeignKey("volumes.id", ondelete="SET NULL"),
        nullable=True,
    )
    argv = Column(JSONB, nullable=False)
    input_volumes = Column(JSONB, nullable=False, default=list, server_default="[]")
    max_runtime_seconds = Column(Integer, nullable=False)

    # Naive UTC timing/outcome fields, matching server_schedules.
    last_run_at = Column(DateTime, nullable=True)
    next_run_at = Column(DateTime, nullable=True)
    run_count = Column(Integer, nullable=False, default=0, server_default="0")
    missed_count = Column(Integer, nullable=False, default=0, server_default="0")
    consecutive_failures = Column(Integer, nullable=False, default=0, server_default="0")
    last_error = Column(String(500), nullable=True)
    last_outcome = Column(String(20), nullable=True)

    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    def to_dict(self):
        return {
            "id": str(self.id),
            "user_id": str(self.user_id),
            "name": self.name,
            "cron_expression": self.cron_expression,
            "timezone": self.timezone,
            "is_active": self.is_active,
            "revision_id": str(self.revision_id) if self.revision_id else None,
            "plan_id": str(self.plan_id) if self.plan_id else None,
            "volume_id": str(self.volume_id) if self.volume_id else None,
            "argv": list(self.argv or []),
            "input_volumes": [
                {"volume_id": entry.get("volume_id"), "mount_path": entry.get("mount_path")}
                for entry in (self.input_volumes or [])
                if isinstance(entry, dict)
            ],
            "max_runtime_seconds": self.max_runtime_seconds,
            "last_run_at": self.last_run_at.isoformat() if self.last_run_at else None,
            "next_run_at": self.next_run_at.isoformat() if self.next_run_at else None,
            "run_count": self.run_count or 0,
            "missed_count": self.missed_count or 0,
            "consecutive_failures": self.consecutive_failures or 0,
            "last_error": self.last_error,
            "last_outcome": self.last_outcome,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
