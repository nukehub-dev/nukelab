# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Saved batch job template: one owner's reusable submit payload.

A template stores current logical ids (revision/plan/volume/secret), never
frozen plan/revision snapshots. Submitting from a template goes through the
normal submit path, which freezes whatever the current plan/revision look
like at that moment, so the admission ``plan_changed`` check (a job's frozen
snapshot versus the live plan) never trips on template age. There is
deliberately no ``scheduled_for`` column: templates are timeless and the
start time remains a per-submission choice in the dialog.
"""

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.time_utils import utc_now
from app.db.base import Base


class BatchJobTemplate(Base):
    """Owner-scoped named payload reused to prefill a new job submission."""

    __tablename__ = "batch_job_templates"
    __table_args__ = (
        UniqueConstraint("owner_id", "name", name="uq_batch_job_templates_owner_name"),
        Index("ix_batch_job_templates_owner_history", "owner_id", "created_at", "id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    owner_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    name = Column(String(120), nullable=False)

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
    max_runtime_seconds = Column(Integer, nullable=False)
    # Volume-relative paths expected under /work (mirrors the submit payload).
    outputs = Column(JSONB, nullable=False, default=list, server_default="[]")
    # Logical read-only mounts only: [{volume_id, mount_path}]. Unlike a job
    # row's frozen snapshot these carry no display/visibility/access copies;
    # submit re-derives and re-authorizes them.
    input_volumes = Column(JSONB, nullable=False, default=list, server_default="[]")
    retry_policy = Column(JSONB, nullable=True)
    # Logical workload-secret reference only. Submit/clone re-pins the
    # secret's current version; a template whose secret was revoked stays
    # readable here and fails truthfully (422 secret_unavailable) at submit.
    secret_id = Column(
        UUID(as_uuid=True),
        ForeignKey("workload_secrets.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at = Column(DateTime, nullable=False, default=utc_now)
    updated_at = Column(DateTime, nullable=False, default=utc_now, onupdate=utc_now)

    def to_dict(self):
        def _logical_inputs(raw):
            inputs = []
            for entry in raw or []:
                if isinstance(entry, dict) and entry.get("volume_id") and entry.get("mount_path"):
                    inputs.append(
                        {"volume_id": str(entry["volume_id"]), "mount_path": entry["mount_path"]}
                    )
            return inputs

        return {
            "id": str(self.id),
            "owner_id": str(self.owner_id),
            "name": self.name,
            "revision_id": str(self.revision_id) if self.revision_id else None,
            "plan_id": str(self.plan_id) if self.plan_id else None,
            "volume_id": str(self.volume_id) if self.volume_id else None,
            "argv": list(self.argv or []),
            "max_runtime_seconds": self.max_runtime_seconds,
            "outputs": [entry for entry in (self.outputs or []) if isinstance(entry, str)],
            "input_volumes": _logical_inputs(self.input_volumes),
            "retry_policy": self.retry_policy,
            "secret_id": str(self.secret_id) if self.secret_id else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
