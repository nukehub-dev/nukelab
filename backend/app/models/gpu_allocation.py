# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import uuid

from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID

from app.core.time_utils import utc_now
from app.db.base import Base


class GpuAllocation(Base):
    """Exclusive reservation of one physical GPU device for a server or job.

    One owner can hold several rows (one per allocated device). Exactly one
    of ``server_id``/``job_id`` is set per row (CHECK ``ck_...``); the UNIQUE
    constraint on device is the race-safety guard: concurrent spawns and job
    admissions cannot reserve the same device twice.
    """

    __tablename__ = "gpu_allocations"
    __table_args__ = (
        CheckConstraint(
            "(server_id IS NOT NULL) <> (job_id IS NOT NULL)",
            name="ck_gpu_allocations_exactly_one_owner",
        ),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    server_id = Column(UUID(as_uuid=True), nullable=True, index=True)
    job_id = Column(
        UUID(as_uuid=True),
        ForeignKey("batch_jobs.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    device = Column(String(100), unique=True, nullable=False)
    created_at = Column(DateTime, default=utc_now)
