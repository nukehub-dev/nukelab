# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Fenced pause/resume for interactive servers.

Billing freeze contract (coordinator decision, v2.5.0): a paused server does
NOT accrue hourly compute credits. The periodic billing task only bills
``running`` servers, final stop reconciliation subtracts the accumulated
``Server.paused_seconds``, and idle/max-runtime clocks are frozen by shifting
``last_activity``/``expires_at`` forward on resume. Resource reservations are
RETAINED while paused: quota usage, host pool accounting, exclusive GPU
devices and volume mounts all count ``paused`` as an active reserved state
(see ``RESERVED_SERVER_STATES`` in models/server.py) until resume-then-stop or
a direct stop/delete releases them.

Pause uses the same journal pattern as termination: an admission-locked,
fenced ``ServerLaunchOperation`` (action ``pause``/``unpause``) is claimed
before any runtime I/O, runtime identity is verified by container labels,
and the status flip is applied only after the runtime state is verified.
Uncertain outcomes keep the prior status, stamp ``recovery_required`` and
block further operations through the active-operation fence.
"""

import logging
import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.container.driver import ContainerDriver, ContainerDriverError
from app.core.time_utils import utc_now
from app.models.server import Server
from app.models.server_volume import ServerVolume
from app.models.user import User
from app.models.volume_operation import VolumeOperation
from app.services.admission_service import acquire_admission_lock
from app.services.server_launch_service import LaunchError
from app.services.server_operation_service import (
    claim_operation,
    create_operation,
    finish_operation,
    get_active,
)
from app.services.volume_operation_service import ACTIVE_STATES as ACTIVE_VOLUME_STATES
from app.services.worker_heartbeat import current_executor_id

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _PauseReservation:
    server_id: uuid.UUID
    owner_id: uuid.UUID
    operation_id: uuid.UUID
    fencing_token: uuid.UUID
    action: str
    container_id: str


class ServerPauseService:
    def __init__(self, db: AsyncSession, driver: ContainerDriver):
        self.db = db
        self.driver = driver

    async def _clean_session(self):
        if self.db.new or self.db.dirty or self.db.deleted:
            raise RuntimeError("Server pause requires a clean session")
        if self.db.in_transaction():
            await self.db.rollback()

    async def _mount_volume_ids(self, server: Server) -> list[uuid.UUID]:
        associations = (
            await self.db.scalars(
                select(ServerVolume.volume_id).where(ServerVolume.server_id == server.id)
            )
        ).all()
        ids = list(associations)
        if server.volume_id and server.volume_id not in ids:
            ids.append(server.volume_id)
        return ids

    async def _reserve(self, server_id, owner_id, action) -> _PauseReservation:
        await self._clean_session()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            conditions = [Server.id == server_id]
            if owner_id is not None:
                conditions.append(Server.user_id == owner_id)
            server = await self.db.scalar(
                select(Server)
                .where(*conditions)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if server is None:
                raise LaunchError("server_not_found", 404)
            if await get_active(self.db, server_id) is not None or server.status in (
                "starting",
                "stopping",
            ):
                raise LaunchError("launch_in_progress", 409)
            if action == "pause" and server.status != "running":
                raise LaunchError("server_not_running", 409)
            if action == "unpause" and server.status != "paused":
                raise LaunchError("server_not_paused", 409)
            if not server.container_id:
                raise LaunchError("runtime_unavailable", 503)
            if action == "unpause":
                # A snapshot backup may be capturing this server's volumes
                # while paused (frozen processes make that safe). Resuming
                # would let the workload write mid-capture, so refuse while
                # any non-mount writer guard is active on its volumes.
                volume_ids = await self._mount_volume_ids(server)
                if volume_ids:
                    busy = await self.db.scalar(
                        select(VolumeOperation.operation_id)
                        .where(
                            VolumeOperation.volume_id.in_(volume_ids),
                            VolumeOperation.kind != "mount",
                            VolumeOperation.state.in_(ACTIVE_VOLUME_STATES),
                        )
                        .limit(1)
                    )
                    if busy is not None:
                        raise LaunchError("volume_busy", 409)
            owner = await self.db.scalar(
                select(User)
                .where(User.id == server.user_id)
                .execution_options(populate_existing=True)
            )
            if owner is None:
                raise LaunchError("server_owner_unavailable", 409)
            associations = (
                await self.db.scalars(
                    select(ServerVolume)
                    .where(ServerVolume.server_id == server_id)
                    .order_by(ServerVolume.volume_id)
                    .execution_options(populate_existing=True)
                )
            ).all()
            mounts = [
                {
                    "volume_id": str(mount.volume_id),
                    "mount_path": mount.mount_path,
                    "mode": mount.mode,
                    "is_primary": mount.is_primary,
                }
                for mount in associations
            ]
            operation = await create_operation(
                self.db,
                server_id=server.id,
                owner_id=server.user_id,
                action=action,
                username=owner.username,
                mounts=mounts,
                resources={
                    "cpu": server.allocated_cpu,
                    "memory": server.allocated_memory,
                    "disk": server.allocated_disk,
                    "gpu": server.allocated_gpu,
                },
                previous_container_id=server.container_id,
                previous_status=server.status,
            )
            claimed = await claim_operation(
                self.db,
                operation.id,
                operation.fencing_token,
                executor_id=current_executor_id(),
            )
            if claimed is None:
                raise LaunchError("launch_in_progress", 409)
            return _PauseReservation(
                server.id,
                server.user_id,
                operation.id,
                operation.fencing_token,
                action,
                server.container_id,
            )

    async def _verify_runtime(self, reservation: _PauseReservation) -> dict:
        try:
            info = await self.driver.get_container_info(reservation.container_id)
        except ContainerDriverError as exc:
            if exc.status == 404:
                raise LaunchError("runtime_unavailable", 503) from exc
            raise LaunchError("runtime_unverified", 503) from exc
        if not isinstance(info, dict) or info.get("Id") != reservation.container_id:
            raise LaunchError("runtime_identity_mismatch", 503)
        config = info.get("Config")
        labels = config.get("Labels") if isinstance(config, dict) else None
        if (
            not isinstance(labels, dict)
            or labels.get("nukelab.server.id") != str(reservation.server_id)
            or labels.get("nukelab.user.id") != str(reservation.owner_id)
        ):
            raise LaunchError("runtime_identity_mismatch", 503)
        state = info.get("State")
        if not isinstance(state, dict) or type(state.get("Running")) is not bool:
            raise LaunchError("runtime_unverified", 503)
        return info

    @staticmethod
    def _is_paused(info: dict) -> bool:
        state = info.get("State") or {}
        return state.get("Paused") is True or state.get("Status") == "paused"

    async def _apply_runtime(self, reservation: _PauseReservation):
        info = await self._verify_runtime(reservation)
        paused = self._is_paused(info)
        if reservation.action == "pause":
            if paused:
                return  # Already frozen externally; converge idempotently.
            if not info["State"].get("Running"):
                raise LaunchError("runtime_unverified", 503)
            try:
                await self.driver.pause_container(reservation.container_id)
            except ContainerDriverError as exc:
                if exc.status not in (304, 409):
                    raise LaunchError("runtime_unverified", 503) from exc
            after = await self._verify_runtime(reservation)
            if not self._is_paused(after):
                raise LaunchError("runtime_unverified", 503)
        else:
            if not paused and info["State"].get("Running"):
                return  # Already running; converge idempotently.
            if paused or info["State"].get("Running"):
                try:
                    await self.driver.unpause_container(reservation.container_id)
                except ContainerDriverError as exc:
                    if exc.status not in (304, 409):
                        raise LaunchError("runtime_unverified", 503) from exc
            after = await self._verify_runtime(reservation)
            if self._is_paused(after) or not after["State"].get("Running"):
                raise LaunchError("runtime_unverified", 503)

    async def _finalize(self, reservation: _PauseReservation) -> Server:
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            server = await self.db.scalar(
                select(Server)
                .where(Server.id == reservation.server_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            active = await get_active(self.db, reservation.server_id)
            expected = "running" if reservation.action == "pause" else "paused"
            if (
                server is None
                or active is None
                or active.id != reservation.operation_id
                or active.fencing_token != reservation.fencing_token
                or server.status != expected
                or server.container_id != reservation.container_id
            ):
                raise LaunchError("launch_in_progress", 409)
            if (
                await finish_operation(
                    self.db,
                    reservation.operation_id,
                    reservation.fencing_token,
                    "succeeded",
                    runtime_verified=True,
                )
                is None
            ):
                raise LaunchError("launch_in_progress", 409)
            if reservation.action == "pause":
                server.status = "paused"
                server.paused_at = utc_now()
            else:
                server.fold_pause(utc_now())
                server.status = "running"
                server.stopped_at = None
                server.stop_reason = None
            server.status_reason = None
            await self.db.flush()
            return server

    async def _uncertain(self, reservation: _PauseReservation):
        await self.db.rollback()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            server = await self.db.scalar(
                select(Server)
                .where(Server.id == reservation.server_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            active = await get_active(self.db, reservation.server_id)
            if (
                active is None
                or active.id != reservation.operation_id
                or active.fencing_token != reservation.fencing_token
            ):
                return
            if server is not None and server.container_id == reservation.container_id:
                server.status_reason = "recovery_required"
            await finish_operation(
                self.db,
                reservation.operation_id,
                reservation.fencing_token,
                "uncertain",
                reason_code="recovery_required",
            )

    async def _transition(self, server_id, owner_id, action) -> Server:
        reservation = await self._reserve(server_id, owner_id, action)
        try:
            await self._apply_runtime(reservation)
            return await self._finalize(reservation)
        except BaseException as exc:
            try:
                await self._uncertain(reservation)
            except Exception:
                logger.exception("Server pause transition requires reconciliation")
            if not isinstance(exc, Exception):
                raise
            if isinstance(exc, LaunchError) and exc.code == "launch_in_progress":
                raise
            raise LaunchError("recovery_required", 503) from exc

    async def pause(self, server_id: uuid.UUID, owner_id: uuid.UUID | None = None) -> Server:
        """Freeze a running server in place, retaining all reservations."""
        return await self._transition(server_id, owner_id, "pause")

    async def resume(self, server_id: uuid.UUID, owner_id: uuid.UUID | None = None) -> Server:
        """Thaw a paused server; paused time is excluded from billing/clocks."""
        return await self._transition(server_id, owner_id, "unpause")
