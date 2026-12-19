# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Public queue metadata; persisted launch payloads are never serialized directly."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

QueueStatus = Literal["pending", "scheduled", "starting", "started", "failed", "cancelled"]

# Why a pending request cannot start in the current simulated dispatch wave.
# ``unknown`` means the simulation inputs were unavailable; it is not a guess
# that capacity (or any other single resource) is the blocker.
QueueBlockingReason = Literal["none", "capacity", "gpu", "volume_busy", "unknown"]


class QueueResources(BaseModel):
    cpu: float
    memory_mib: int
    disk_mib: int
    gpu_count: int = 0


class QueueRequestSummary(BaseModel):
    name: str
    plan_id: UUID
    environment_id: UUID
    resources: QueueResources


class QueueEntryResponse(BaseModel):
    id: UUID
    request: QueueRequestSummary
    status: QueueStatus
    position: int | None = Field(default=None, ge=1)
    # Fit simulation against currently available resources (see
    # ResourcePoolService.simulate_queue): pending entries are replayed in
    # effective-priority order, first-fit, against the free pool. ``eta_seconds``
    # is 0 only when the entry fits in that wave; otherwise it is null
    # (unknown) — no historical runtime/duration modelling is attempted.
    # ``ahead_count`` counts fitting entries ahead that are expected to start
    # before this one in that wave. Non-pending entries carry no estimate.
    eta_seconds: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Bounded start estimate in seconds for a pending request that fits "
            "the currently available pool, or null when it cannot be computed."
        ),
    )
    blocking_reason: QueueBlockingReason = Field(
        default="none",
        description=(
            "Primary blocker when the request does not fit now: capacity, gpu, "
            "volume_busy, or unknown when simulation inputs are unavailable."
        ),
    )
    ahead_count: int | None = Field(
        default=None,
        ge=0,
        description=(
            "Number of pending entries ahead of this one that fit the free pool "
            "and are expected to start before it under first-fit simulation."
        ),
    )
    reason_code: str | None = None
    message: str
    requested_at: datetime | None
    expires_at: datetime | None = None
    started_at: datetime | None = None
    server_id: UUID | None = None
    can_cancel: bool


class QueuePageResponse(BaseModel):
    items: list[QueueEntryResponse]
    total: int
    page: int
    page_size: int


class QueuedServerResponse(BaseModel):
    queued: Literal[True] = True
    queue_id: UUID
    queue_position: int | None = Field(default=None, ge=1)
    message: str
    request: QueueRequestSummary
