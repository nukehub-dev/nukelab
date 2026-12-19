# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Public composed server-snapshot contracts.

Responses expose only bounded metadata: ids, mount paths, backup ids and
status. Provenance manifests and volume contents are never returned here;
restore revalidates the stored provenance through the approved recreation
flow instead of trusting client-supplied selections.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class ServerSnapshotCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str | None = Field(default=None, max_length=255)


class ServerSnapshotRestoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(
        min_length=1,
        max_length=64,
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]*$",
        description="Name for the recreated server",
    )
    plan_id: UUID


class SnapshotVolumeBinding(BaseModel):
    mount_path: str
    mode: str
    backup_id: UUID | None = None
    source_volume_id: UUID | None = None


class ServerSnapshotResponse(BaseModel):
    id: UUID
    server_id: UUID
    owner_id: UUID
    name: str | None = None
    status: str
    reason_code: str | None = None
    plan_id: UUID | None = None
    has_provenance: bool = False
    volumes: list[SnapshotVolumeBinding] = []
    created_at: datetime | None = None
    updated_at: datetime | None = None
    completed_at: datetime | None = None


class ServerSnapshotPage(BaseModel):
    items: list[ServerSnapshotResponse]
    total: int
    page: int
    page_size: int
