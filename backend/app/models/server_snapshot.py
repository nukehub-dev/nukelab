# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import JSONB, UUID

from app.core.time_utils import utc_now
from app.db.base import Base


class ServerSnapshot(Base):
    """A composed, owner-private point-in-time capture of one server.

    A snapshot bundles the server's verified launch provenance (for the
    approved recreation flow) with one completed offline ``VolumeBackup``
    per mounted volume. It is in ``pending`` while those backups run, then
    transitions to ``ready`` (all backups completed) or ``failed``. Deleting
    a snapshot removes only this row; the underlying volume backups follow
    the normal volume-backup retention lifecycle.
    """

    __tablename__ = "server_snapshots"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    server_id = Column(
        UUID(as_uuid=True),
        ForeignKey("servers.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    owner_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_by = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    name = Column(String(255), nullable=True)

    # Immutable launch/provenance capture at snapshot time:
    # {source_launch_id, revision_id, environment_id, generation, manifest,
    #  actual_runtime_identity, actual_toolchain_identity}
    provenance = Column(JSONB, nullable=False, default=dict)
    plan_id = Column(
        UUID(as_uuid=True), ForeignKey("server_plans.id", ondelete="SET NULL"), nullable=True
    )

    # mount_path -> {backup_id, source_volume_id, mode, source_display_name,
    #               max_size_bytes}
    volume_backups = Column(JSONB, nullable=False, default=dict)

    status = Column(String(50), default="pending", nullable=False, index=True)
    reason_code = Column(String(64), nullable=True)

    created_at = Column(DateTime, default=utc_now, nullable=False)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now, nullable=False)
    completed_at = Column(DateTime, nullable=True)

    def __repr__(self):
        return f"<ServerSnapshot {self.id}: {self.status}>"
