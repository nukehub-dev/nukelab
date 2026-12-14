# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Metadata-only workload-secret DTOs. Values and ciphertext never appear."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class WorkloadSecretCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    value: str = Field(min_length=1, max_length=8192)
    environment_template_id: UUID | None = None


class WorkloadSecretRotateRequest(BaseModel):
    value: str = Field(min_length=1, max_length=8192)


class WorkloadSecretDetail(BaseModel):
    id: UUID
    name: str
    environment_template_id: UUID | None = None
    status: str
    current_version: int
    created_at: datetime
    updated_at: datetime


class WorkloadSecretListResponse(BaseModel):
    items: list[WorkloadSecretDetail]
