# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Admin system webhook endpoint views and requests.

Response models never carry the signing secret or its ciphertext; the
plaintext secret appears only in the create/rotate responses, exactly once.
"""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field


class SystemWebhookCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=255)
    url: str = Field(min_length=1, max_length=2048)
    notify_jobs: bool = False
    notify_servers: bool = False
    notify_recovery: bool = False
    notify_alerts: bool = False
    is_active: bool = True


class SystemWebhookUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=255)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    notify_jobs: bool | None = None
    notify_servers: bool | None = None
    notify_recovery: bool | None = None
    notify_alerts: bool | None = None
    is_active: bool | None = None


class SystemWebhookEndpointView(BaseModel):
    id: UUID
    name: str
    url: str
    notify_jobs: bool
    notify_servers: bool
    notify_recovery: bool
    notify_alerts: bool
    is_active: bool
    last_delivery_at: datetime | None = None
    last_delivery_status: str | None = None
    last_delivery_error: str | None = None
    created_by: UUID | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class SystemWebhookSecretResponse(BaseModel):
    """Create/rotate response carrying the one-time plaintext secret."""

    endpoint: SystemWebhookEndpointView
    secret: str


class SystemWebhookListResponse(BaseModel):
    items: list[SystemWebhookEndpointView]
    total: int
