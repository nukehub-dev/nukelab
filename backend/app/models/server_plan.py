# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import uuid

from sqlalchemy import JSON, Boolean, Column, DateTime, Float, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.time_utils import utc_now
from app.db.base import Base


class ServerPlan(Base):
    __tablename__ = "server_plans"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(255), unique=True, nullable=False)
    slug = Column(String(255), unique=True, nullable=False, index=True)
    description = Column(Text, nullable=True)
    category = Column(String(50), default="cpu")

    # Resource limits
    cpu_limit = Column(Float, default=1.0)
    memory_limit = Column(String(50), default="2g")
    disk_limit = Column(String(50), default="10g")
    gpu_limit = Column(Integer, default=0)

    # Usage limits
    max_servers_per_user = Column(Integer, default=3)

    # Cost
    cost_per_hour = Column(Integer, default=1)
    cooldown_seconds = Column(Integer, default=0)

    # Features
    allow_scheduling = Column(Boolean, default=True)
    allow_snapshots = Column(Boolean, default=False)

    # Availability
    allow_servers = Column(Boolean, default=True, nullable=False)
    allow_batch_jobs = Column(Boolean, default=False, nullable=False)

    # Restrictions
    is_public = Column(Boolean, default=False)
    visible_to_roles = Column(JSON, default=list)
    # Recommended first-run starting plan (exactly one eligible starter wins
    # during default resolution; see onboarding_service).
    is_starter = Column(Boolean, default=False, nullable=False)

    # Status
    is_active = Column(Boolean, default=True)

    # Scheduling
    priority = Column(Integer, default=0)

    # Timestamps
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)

    # Relationships
    user_access = relationship(
        "UserPlanAccess", back_populates="plan", cascade="all, delete-orphan"
    )
    workspace_access = relationship(
        "WorkspacePlanAccess", back_populates="plan", cascade="all, delete-orphan"
    )

    def to_dict(self):
        return {
            "id": str(self.id),
            "name": self.name,
            "slug": self.slug,
            "description": self.description,
            "category": self.category,
            "cpu_limit": self.cpu_limit,
            "memory_limit": self.memory_limit,
            "disk_limit": self.disk_limit,
            "gpu_limit": self.gpu_limit,
            "max_servers_per_user": self.max_servers_per_user,
            "cost_per_hour": self.cost_per_hour,
            "cooldown_seconds": self.cooldown_seconds,
            "allow_scheduling": self.allow_scheduling,
            "allow_snapshots": self.allow_snapshots,
            "allow_servers": self.allow_servers,
            "allow_batch_jobs": self.allow_batch_jobs,
            "is_public": self.is_public,
            "visible_to_roles": self.visible_to_roles or [],
            "is_starter": bool(self.is_starter),
            "is_active": self.is_active,
            "priority": self.priority,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
