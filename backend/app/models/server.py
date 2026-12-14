# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import uuid
from datetime import datetime, timedelta

from sqlalchemy import JSON, Column, DateTime, Float, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.time_utils import utc_now
from app.db.base import Base

# Server statuses that hold live resource reservations (quota usage, host pool
# accounting, exclusive GPU devices and volume mounts). "paused" is included:
# pausing freezes hourly compute billing but retains every reservation until
# the server is resumed and stopped, or stopped/deleted directly. See
# services/server_pause_service.py and the billing freeze contract there.
RESERVED_SERVER_STATES = ("running", "starting", "stopping", "paused")


class Server(Base):
    __tablename__ = "servers"
    __table_args__ = (UniqueConstraint("user_id", "name", name="uq_servers_owner_name"),)

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(255), nullable=False)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"))
    environment_id = Column(UUID(as_uuid=True), nullable=True)
    plan_id = Column(UUID(as_uuid=True), nullable=True)

    # Docker
    container_id = Column(String(255), nullable=True)
    image = Column(String(255), nullable=True)
    volume_id = Column(
        UUID(as_uuid=True), ForeignKey("volumes.id", ondelete="SET NULL"), nullable=True
    )
    volume_mode = Column(String(20), default="read_write")  # read_write, read_only
    status = Column(String(50), default="pending", nullable=False)

    # Resources
    allocated_cpu = Column(Float, default=1.0)
    allocated_memory = Column(String(50), default="2g")
    allocated_disk = Column(String(50), default="10g")
    allocated_gpu = Column(Integer, default=0)

    # Networking
    internal_port = Column(Integer, default=3000)
    external_url = Column(String(500), nullable=True)

    # Health tracking
    health_status = Column(String(20), default="unknown")
    health_check_config = Column(JSON, default=dict)
    last_health_check = Column(DateTime, nullable=True)

    # State tracking
    status_reason = Column(String(255), nullable=True)
    stopped_by = Column(UUID(as_uuid=True), nullable=True)
    stop_reason = Column(String(255), nullable=True)

    # Pause accounting: while status == "paused" the wall-clock interval from
    # paused_at is excluded from billed runtime (paused_seconds accumulates
    # completed pauses) and the idle/max-runtime clocks are frozen by shifting
    # last_activity/expires_at forward on resume. Null/0 outside a pause.
    paused_at = Column(DateTime, nullable=True)
    paused_seconds = Column(Float, default=0.0, nullable=False)

    # Billing and cost tracking
    total_cost = Column(Integer, default=0)
    last_billed_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=True)

    # Relationships
    user = relationship("User", back_populates="servers")
    volume = relationship("Volume")
    volume_mounts = relationship(
        "ServerVolume", back_populates="server", cascade="all, delete-orphan"
    )

    # Timestamps
    started_at = Column(DateTime, nullable=True)
    stopped_at = Column(DateTime, nullable=True)
    last_activity = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)

    def fold_pause(self, now: datetime) -> float:
        """Close the current pause (if any) at ``now`` and freeze clocks forward.

        Accumulates the paused interval into ``paused_seconds`` for billing
        reconciliation and shifts ``expires_at``/``last_activity`` by the same
        delta so idle shutdown and max-runtime enforcement observe a paused
        interval as if time had not passed. Returns the folded seconds.
        """
        if self.paused_at is None:
            return 0.0
        delta = max(0.0, (now - self.paused_at).total_seconds())
        self.paused_seconds = (self.paused_seconds or 0.0) + delta
        self.paused_at = None
        shift = timedelta(seconds=delta)
        if self.expires_at is not None:
            self.expires_at = self.expires_at + shift
        if self.last_activity is not None:
            self.last_activity = self.last_activity + shift
        return delta

    def __repr__(self):
        return f"<Server {self.name} ({self.status})>"
