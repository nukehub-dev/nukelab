# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Owner-scoped workload secrets, immutable versions, and per-job pins.

Only ciphertext ever persists. A job pins the exact secret version resolved
at submission in ``batch_job_secret_uses``; admission/runtime revalidate that
pin (owner, status, current version, template scope) before delivery.
"""

import uuid

from sqlalchemy import (
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID

from app.core.time_utils import utc_now
from app.db.base import Base

SECRET_ACTIVE = "active"
SECRET_REVOKED = "revoked"
SECRET_STATUSES = (SECRET_ACTIVE, SECRET_REVOKED)

USE_AUTHORIZED = "authorized"
USE_STAGED = "staged"
USE_DELIVERED = "delivered"
USE_CLEANED = "cleaned"
USE_FAILED = "failed"
USE_STATES = (USE_AUTHORIZED, USE_STAGED, USE_DELIVERED, USE_CLEANED, USE_FAILED)


class WorkloadSecret(Base):
    """One owner-defined named secret with a single current version."""

    __tablename__ = "workload_secrets"
    __table_args__ = (
        Index("ix_workload_secrets_owner_status", "owner_id", "status", "created_at"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name = Column(String(120), nullable=False)
    environment_template_id = Column(
        UUID(as_uuid=True),
        ForeignKey("environment_templates.id", ondelete="SET NULL"),
        nullable=True,
    )
    status = Column(String(20), nullable=False, default=SECRET_ACTIVE, server_default="active")
    current_version = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)


class WorkloadSecretVersion(Base):
    """One immutable encrypted version of a workload secret."""

    __tablename__ = "workload_secret_versions"
    __table_args__ = (
        UniqueConstraint("secret_id", "version", name="uq_workload_secret_versions_secret_version"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    secret_id = Column(
        UUID(as_uuid=True),
        ForeignKey("workload_secrets.id", ondelete="CASCADE"),
        nullable=False,
    )
    version = Column(Integer, nullable=False)
    ciphertext = Column(Text, nullable=False)
    key_id = Column(String(64), nullable=False)
    created_at = Column(DateTime, nullable=False, default=utc_now)


class BatchJobSecretUse(Base):
    """The pinned secret version one job is authorized to receive."""

    __tablename__ = "batch_job_secret_uses"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    job_id = Column(
        UUID(as_uuid=True),
        ForeignKey("batch_jobs.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )
    secret_id = Column(
        UUID(as_uuid=True),
        ForeignKey("workload_secrets.id", ondelete="RESTRICT"),
        nullable=False,
    )
    secret_version = Column(Integer, nullable=False)
    state = Column(String(20), nullable=False, default=USE_AUTHORIZED, server_default="authorized")
    staged_at = Column(DateTime, nullable=True)
    cleaned_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)
