# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Composed server snapshots: launch provenance plus one offline backup per mount.

Creation requires the source server to be stopped or paused (a paused
workload is frozen, so capture cannot observe writes; resume is refused
while a snapshot backup guard is active). Backups are reserved through the
existing ``VolumeBackupService`` async flow; the snapshot row starts
``pending`` and transitions to ``ready``/``failed`` when every backup
reaches a terminal state (checked on read and from the volume completion
hooks). Restore reserves a fresh destination volume per backup, drives each
restore to completion, then recreates through the approved
``submit_pinned`` flow with explicit restored-volume bindings — no launch
logic is forked here.
"""

import copy
import logging
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Permission
from app.core.security import has_permission
from app.models.server import Server
from app.models.server_launch_record import ServerLaunchRecord
from app.models.server_plan import ServerPlan
from app.models.server_snapshot import ServerSnapshot
from app.models.server_volume import ServerVolume
from app.models.user import User
from app.models.volume import Volume
from app.models.volume_backup import VolumeBackup
from app.schemas.server_snapshot import (
    ServerSnapshotPage,
    ServerSnapshotResponse,
    SnapshotVolumeBinding,
)
from app.services.admission_service import acquire_admission_lock
from app.services.server_operation_service import get_active

logger = logging.getLogger(__name__)

_FAILED_BACKUP_STATES = ("failed", "recovery_required", "deleted", "delete_failed")
_RESTORE_DISPLAY_NAME_MAX = 255


class SnapshotError(ValueError):
    def __init__(self, code: str, status_code: int = 409):
        self.code = code
        self.status_code = status_code
        super().__init__(code)


def _default_dispatch(kind: str, operation_id) -> None:
    try:
        from app.tasks import enqueue_volume_recovery

        enqueue_volume_recovery(kind, str(operation_id))
    except Exception:
        logger.warning("Snapshot recovery dispatch deferred for operation %s", operation_id)


class ServerSnapshotService:
    def __init__(self, db: AsyncSession, backup_service=None, driver=None, dispatch=None):
        self.db = db
        self.backup_service = backup_service
        self.driver = driver
        self._dispatch = dispatch or _default_dispatch

    # -- helpers ---------------------------------------------------------

    async def _reset(self):
        if self.db.in_transaction() or self.db.new or self.db.dirty or self.db.deleted:
            await self.db.rollback()

    async def _actor(self, owner_id):
        actor = await self.db.get(User, owner_id, populate_existing=True)
        if (
            actor is None
            or not actor.is_active
            or not has_permission(actor, Permission.SERVERS_WRITE_OWN)
        ):
            raise SnapshotError("permission_revoked", 403)
        # Backup reservation additionally requires volume write authority;
        # VolumeBackupService enforces it again at reserve/restore time.
        return actor

    async def _owned_server(self, owner_id, server_id) -> Server:
        server = await self.db.scalar(
            select(Server)
            .where(Server.id == server_id, Server.user_id == owner_id)
            .execution_options(populate_existing=True)
        )
        if server is None:
            raise SnapshotError("server_not_found", 404)
        return server

    async def _owned_snapshot(self, owner_id, server_id, snapshot_id) -> ServerSnapshot:
        row = await self.db.scalar(
            select(ServerSnapshot)
            .where(
                ServerSnapshot.id == snapshot_id,
                ServerSnapshot.server_id == server_id,
                ServerSnapshot.owner_id == owner_id,
            )
            .execution_options(populate_existing=True)
        )
        if row is None:
            raise SnapshotError("snapshot_not_found", 404)
        return row

    async def _mounts(self, server: Server, username: str) -> list[dict]:
        rows = (
            await self.db.scalars(
                select(ServerVolume)
                .where(ServerVolume.server_id == server.id)
                .order_by(ServerVolume.is_primary.desc(), ServerVolume.mount_path)
                .execution_options(populate_existing=True)
            )
        ).all()
        mounts = []
        for row in rows:
            volume = await self.db.get(Volume, row.volume_id, populate_existing=True)
            if volume is None:
                continue
            mounts.append(
                {
                    "volume_id": volume.id,
                    "mount_path": row.mount_path,
                    "mode": row.mode,
                    "is_primary": bool(row.is_primary),
                    "display_name": volume.display_name or volume.name,
                    "max_size_bytes": volume.max_size_bytes,
                }
            )
        if not mounts and server.volume_id:
            volume = await self.db.get(Volume, server.volume_id, populate_existing=True)
            if volume is not None:
                mounts.append(
                    {
                        "volume_id": volume.id,
                        "mount_path": f"/home/{username}",
                        "mode": server.volume_mode or "read_write",
                        "is_primary": True,
                        "display_name": volume.display_name or volume.name,
                        "max_size_bytes": volume.max_size_bytes,
                    }
                )
        return mounts

    async def _provenance(self, server: Server) -> dict:
        record = await self.db.scalar(
            select(ServerLaunchRecord)
            .where(ServerLaunchRecord.server_id == server.id)
            .order_by(ServerLaunchRecord.generation.desc())
            .limit(1)
            .execution_options(populate_existing=True)
        )
        if record is None:
            return {}
        return {
            "source_launch_id": str(record.id),
            "revision_id": str(record.revision_id),
            "environment_id": str(server.environment_id) if server.environment_id else None,
            "generation": record.generation,
            "manifest": copy.deepcopy(record.manifest),
            "actual_runtime_identity": copy.deepcopy(record.actual_runtime_identity),
            "actual_toolchain_identity": copy.deepcopy(record.actual_toolchain_identity),
        }

    def describe(self, row: ServerSnapshot) -> ServerSnapshotResponse:
        bindings = row.volume_backups if isinstance(row.volume_backups, dict) else {}
        volumes = []
        for mount_path in sorted(bindings):
            binding = bindings.get(mount_path) or {}
            if not isinstance(binding, dict):
                continue
            try:
                backup_id = (
                    uuid.UUID(str(binding.get("backup_id"))) if binding.get("backup_id") else None
                )
            except (ValueError, TypeError):
                backup_id = None
            try:
                source_volume_id = (
                    uuid.UUID(str(binding.get("source_volume_id")))
                    if binding.get("source_volume_id")
                    else None
                )
            except (ValueError, TypeError):
                source_volume_id = None
            volumes.append(
                SnapshotVolumeBinding(
                    mount_path=mount_path,
                    mode=str(binding.get("mode") or "read_write"),
                    backup_id=backup_id,
                    source_volume_id=source_volume_id,
                )
            )
        provenance = row.provenance if isinstance(row.provenance, dict) else {}
        return ServerSnapshotResponse(
            id=row.id,
            server_id=row.server_id,
            owner_id=row.owner_id,
            name=row.name,
            status=row.status,
            reason_code=row.reason_code,
            plan_id=row.plan_id,
            has_provenance=bool(provenance.get("source_launch_id") or provenance.get("manifest")),
            volumes=volumes,
            created_at=row.created_at,
            updated_at=row.updated_at,
            completed_at=row.completed_at,
        )

    # -- finalization ------------------------------------------------------

    async def _backup_status(self, owner_id, backup_id):
        """Return (status, reason_code) for one backup, or (None, code)."""
        if self.backup_service is not None and hasattr(self.backup_service, "get_backup"):
            try:
                result = await self.backup_service.get_backup(owner_id, backup_id)
                return result.status, getattr(result, "reason_code", None)
            except Exception as error:
                code = getattr(error, "code", None)
                if code == "backup_not_found":
                    return None, "artifact_missing"
                # Fall through to the direct row read below.
        row = await self.db.get(VolumeBackup, backup_id, populate_existing=True)
        if row is None:
            return None, "artifact_missing"
        return row.status, row.reason_code

    async def refresh_snapshot(self, row: ServerSnapshot) -> ServerSnapshot:
        """Advance a pending snapshot from its backups' terminal states.

        Flushes only; the caller owns the transaction/commit.
        """
        if row.status != "pending":
            return row
        bindings = row.volume_backups if isinstance(row.volume_backups, dict) else {}
        if not bindings:
            return row
        failed_reason = None
        all_completed = True
        for binding in bindings.values():
            if not isinstance(binding, dict) or not binding.get("backup_id"):
                failed_reason = "backup_failed"
                all_completed = False
                break
            try:
                backup_id = uuid.UUID(str(binding["backup_id"]))
            except (ValueError, TypeError):
                failed_reason = "backup_failed"
                all_completed = False
                break
            status, reason = await self._backup_status(row.owner_id, backup_id)
            if status == "completed":
                continue
            all_completed = False
            if status is None:
                failed_reason = reason or "artifact_missing"
                break
            if status in _FAILED_BACKUP_STATES:
                failed_reason = reason or "backup_failed"
                break
        if failed_reason is not None:
            row.status = "failed"
            row.reason_code = failed_reason
            from app.core.time_utils import utc_now

            row.completed_at = utc_now()
            await self.db.flush()
        elif all_completed:
            row.status = "ready"
            row.reason_code = None
            from app.core.time_utils import utc_now

            row.completed_at = utc_now()
            await self.db.flush()
        return row

    async def refresh(self, row: ServerSnapshot) -> ServerSnapshot:
        """Refresh one snapshot in its own transaction and commit."""
        if row.status != "pending":
            return row
        snapshot_id = row.id
        await self._reset()
        async with self.db.begin():
            current = await self.db.get(
                ServerSnapshot, snapshot_id, populate_existing=True, with_for_update=True
            )
            if current is None:
                return row
            await self.refresh_snapshot(current)
            return current

    async def finalize_for_backup(self, backup_id) -> int:
        """Transition pending snapshots waiting on ``backup_id`` (hook entry)."""
        await self._reset()
        rows = list(
            await self.db.scalars(
                select(ServerSnapshot)
                .where(ServerSnapshot.status == "pending")
                .order_by(ServerSnapshot.created_at)
                .limit(200)
                .execution_options(populate_existing=True)
            )
        )
        targets = []
        for row in rows:
            bindings = row.volume_backups if isinstance(row.volume_backups, dict) else {}
            ids = {
                str(binding.get("backup_id"))
                for binding in bindings.values()
                if isinstance(binding, dict) and binding.get("backup_id")
            }
            if str(backup_id) in ids:
                targets.append(row.id)
        await self._reset()
        finalized = 0
        for snapshot_id in targets:
            async with self.db.begin():
                await acquire_admission_lock(self.db)
                current = await self.db.get(
                    ServerSnapshot, snapshot_id, populate_existing=True, with_for_update=True
                )
                if current is None or current.status != "pending":
                    continue
                before = current.status
                await self.refresh_snapshot(current)
                if current.status != before:
                    finalized += 1
        return finalized

    # -- create --------------------------------------------------------------

    async def create_snapshot(
        self, actor_id, server_id, name: str | None = None
    ) -> ServerSnapshotResponse:
        from app.services.volume_backup_service import BackupError

        if self.backup_service is None:
            raise SnapshotError("storage_unavailable", 503)
        server = await self._owned_server(actor_id, server_id)
        actor = await self._actor(actor_id)
        if not server.plan_id:
            raise SnapshotError("snapshot_not_allowed", 403)
        plan = await self.db.get(ServerPlan, server.plan_id, populate_existing=True)
        if plan is None or not plan.allow_snapshots:
            raise SnapshotError("snapshot_not_allowed", 403)
        if server.status not in ("stopped", "paused"):
            raise SnapshotError("server_not_offline", 409)
        if await get_active(self.db, server_id) is not None:
            raise SnapshotError("launch_in_progress", 409)
        mounts = await self._mounts(server, actor.username)
        if not mounts:
            raise SnapshotError("volume_unavailable", 409)
        provenance = await self._provenance(server)
        server_name = server.name
        server_plan_id = server.plan_id
        owner_id = actor.id

        # Preflight every volume before reserving any backup, so a known
        # ineligible volume aborts without leaving orphan reservations.
        for mount in mounts:
            eligibility = await self.backup_service.eligibility(owner_id, mount["volume_id"])
            if not getattr(eligibility, "eligible", False):
                reason = getattr(eligibility, "reason_code", None) or "volume_busy"
                status_code = (
                    503 if reason in ("storage_unavailable", "helper_unavailable") else 409
                )
                raise SnapshotError(reason, status_code)

        await self._reset()
        async with self.db.begin():
            row = ServerSnapshot(
                server_id=server_id,
                owner_id=owner_id,
                created_by=actor_id,
                name=name,
                provenance=provenance,
                plan_id=server_plan_id,
                volume_backups={},
                status="pending",
            )
            self.db.add(row)
            await self.db.flush()
            snapshot_id = row.id

        reserved: list[uuid.UUID] = []
        bindings: dict[str, dict] = {}
        try:
            for mount in mounts:
                await self._reset()
                result = await self.backup_service.reserve_backup(
                    owner_id,
                    mount["volume_id"],
                    None,
                    f"Server snapshot {server_name}"[:255],
                )
                reserved.append(result.id)
                try:
                    self._dispatch("backup", result.id)
                except Exception:
                    logger.warning("Snapshot backup dispatch deferred")
                bindings[mount["mount_path"]] = {
                    "backup_id": str(result.id),
                    "source_volume_id": str(mount["volume_id"]),
                    "mode": mount["mode"],
                    "source_display_name": mount["display_name"],
                    "max_size_bytes": mount["max_size_bytes"],
                }
                await self._reset()
                async with self.db.begin():
                    current = await self.db.get(
                        ServerSnapshot, snapshot_id, populate_existing=True, with_for_update=True
                    )
                    if current is not None:
                        current.volume_backups = bindings
                        await self.db.flush()
        except BackupError as error:
            await self._fail_snapshot(snapshot_id, error.code, reserved)
            raise SnapshotError(error.code, error.status_code) from error
        except Exception:
            await self._fail_snapshot(snapshot_id, "backup_failed", reserved)
            raise

        await self._reset()
        row = await self.db.get(ServerSnapshot, snapshot_id, populate_existing=True)
        return self.describe(row)

    async def _fail_snapshot(self, snapshot_id, reason_code, reserved_backups):
        from app.core.time_utils import utc_now

        # Best-effort cleanup of already-reserved backups that reached a
        # deletable state; still-pending ones follow normal backup retention
        # and remain discoverable/deletable from volume backup history.
        for backup_id in reserved_backups:
            request_delete = getattr(self.backup_service, "request_delete", None)
            if request_delete is None:
                continue
            try:
                await self._reset()
                result = await request_delete(await self._snapshot_owner(snapshot_id), backup_id)
                if getattr(result, "status", None) == "deleting":
                    try:
                        self._dispatch("delete", backup_id)
                    except Exception:
                        pass
            except Exception:
                logger.warning("Snapshot cleanup of backup %s deferred", backup_id)
        await self._reset()
        try:
            async with self.db.begin():
                row = await self.db.get(
                    ServerSnapshot, snapshot_id, populate_existing=True, with_for_update=True
                )
                if row is not None and row.status == "pending":
                    row.status = "failed"
                    row.reason_code = reason_code
                    row.completed_at = utc_now()
                    await self.db.flush()
        except Exception:
            await self._reset()
            logger.warning("Snapshot failure marking deferred for %s", snapshot_id)

    async def _snapshot_owner(self, snapshot_id):
        row = await self.db.get(ServerSnapshot, snapshot_id, populate_existing=True)
        owner_id = row.owner_id if row is not None else None
        await self._reset()
        return owner_id

    # -- read / delete ---------------------------------------------------------

    async def list_snapshots(
        self, owner_id, server_id, *, page: int = 1, page_size: int = 25
    ) -> ServerSnapshotPage:
        await self._owned_server(owner_id, server_id)
        conditions = [
            ServerSnapshot.owner_id == owner_id,
            ServerSnapshot.server_id == server_id,
        ]
        total = await self.db.scalar(
            select(func.count()).select_from(ServerSnapshot).where(*conditions)
        )
        rows = list(
            await self.db.scalars(
                select(ServerSnapshot)
                .where(*conditions)
                .order_by(ServerSnapshot.created_at.desc(), ServerSnapshot.id)
                .offset((page - 1) * page_size)
                .limit(page_size)
                .execution_options(populate_existing=True)
            )
        )
        snapshot_ids = [row.id for row in rows]
        await self._reset()
        items = []
        for snapshot_id in snapshot_ids:
            # Re-load per row: refresh() resets/commits the session, which
            # expires instances loaded above; touching their attributes
            # would lazy-load outside a greenlet and fail.
            current = await self.db.get(ServerSnapshot, snapshot_id, populate_existing=True)
            if current is None:
                continue
            refreshed = await self.refresh(current)
            items.append(refreshed.id)
        if items:
            await self._reset()
            refreshed = []
            for snapshot_id in items:
                current = await self.db.get(ServerSnapshot, snapshot_id, populate_existing=True)
                if current is not None:
                    refreshed.append(self.describe(current))
            items = refreshed
        else:
            items = []
        return ServerSnapshotPage(
            items=items, total=int(total or 0), page=page, page_size=page_size
        )

    async def get_snapshot(self, owner_id, server_id, snapshot_id) -> ServerSnapshotResponse:
        await self._owned_server(owner_id, server_id)
        row = await self._owned_snapshot(owner_id, server_id, snapshot_id)
        row = await self.refresh(row)
        await self._reset()
        current = await self.db.get(ServerSnapshot, snapshot_id, populate_existing=True)
        return self.describe(current or row)

    async def delete_snapshot(self, owner_id, server_id, snapshot_id) -> None:
        """Remove the snapshot row only.

        Referenced volume backups are NOT deleted eagerly: they follow the
        existing volume-backup retention lifecycle and stay manageable from
        the owner's backup history.
        """
        await self._owned_server(owner_id, server_id)
        row = await self._owned_snapshot(owner_id, server_id, snapshot_id)
        snapshot_id = row.id
        await self._reset()
        async with self.db.begin():
            current = await self.db.get(
                ServerSnapshot, snapshot_id, populate_existing=True, with_for_update=True
            )
            if current is not None:
                await self.db.delete(current)
                await self.db.flush()

    # -- restore -----------------------------------------------------------------

    async def restore_snapshot(self, actor_id, server_id, snapshot_id, *, name, plan_id):
        """Recreate a server from a ready snapshot via the approved flow.

        Reserves one restored destination volume per captured backup, drives
        each restore to completion, then submits through
        ``ServerRecreationService.prepare`` + ``ServerLaunchService.submit_pinned``
        with explicit restored-volume bindings (fresh GPU allocation and all
        launch policy checks come from that shared path). Returns the launch
        outcome (``Server`` or queued acceptance) for the caller to render.
        """
        from app.schemas.server_launch import NormalizedVolumeMount
        from app.schemas.server_provenance import (
            RecreationSource,
            ServerRecreateRequest,
        )
        from app.services.server_recreation_service import (
            ProvenanceError,
            ServerRecreationService,
        )
        from app.services.volume_backup_service import BackupError

        if self.backup_service is None:
            raise SnapshotError("storage_unavailable", 503)
        server = await self._owned_server(actor_id, server_id)
        server_name = server.name
        row = await self._owned_snapshot(actor_id, server_id, snapshot_id)
        row = await self.refresh(row)
        if row.status != "ready":
            raise SnapshotError("snapshot_not_ready", 409)
        provenance = row.provenance if isinstance(row.provenance, dict) else {}
        bindings = row.volume_backups if isinstance(row.volume_backups, dict) else {}
        if not bindings:
            raise SnapshotError("snapshot_incomplete", 409)

        source_launch_id = provenance.get("source_launch_id")
        manifest = provenance.get("manifest")
        if not source_launch_id and not manifest:
            raise SnapshotError("provenance_unavailable", 409)
        source = RecreationSource(
            source_launch_id=uuid.UUID(str(source_launch_id)) if source_launch_id else None,
            manifest=manifest if not source_launch_id else None,
        )

        recreation = ServerRecreationService(self.db, actor_id)
        try:
            preview = await recreation.preview(source)
        except ProvenanceError as error:
            raise SnapshotError(error.code, error.status_code) from error
        requirements = preview.volume_requirements
        if {r.mount_path for r in requirements} != set(bindings):
            raise SnapshotError("snapshot_incomplete", 409)

        destinations: dict[str, uuid.UUID] = {}
        for requirement in requirements:
            mount_path = requirement.mount_path
            binding = bindings[mount_path]
            backup_id = uuid.UUID(str(binding["backup_id"]))
            max_size_bytes = binding.get("max_size_bytes")
            if not max_size_bytes:
                raise SnapshotError("snapshot_incomplete", 409)
            display_name = (str(binding.get("source_display_name") or f"{server_name} restored"))[
                :_RESTORE_DISPLAY_NAME_MAX
            ]
            await self._reset()
            try:
                result = await self.backup_service.reserve_restore(
                    actor_id, backup_id, display_name, int(max_size_bytes), None
                )
                if result.status == "pending":
                    try:
                        self._dispatch("restore", result.id)
                    except Exception:
                        logger.warning("Snapshot restore dispatch deferred")
                    # The composed restore must finish its volumes before the
                    # recreation launch can bind them, so drive completion
                    # synchronously here; the celery dispatch above is the
                    # durable backstop if this request dies mid-restore.
                    result = await self.backup_service.execute_restore(result.id)
            except BackupError as error:
                raise SnapshotError(error.code, error.status_code) from error
            if result.status != "completed" or not result.destination_volume_id:
                raise SnapshotError("snapshot_restore_incomplete", 409)
            destinations[mount_path] = uuid.UUID(str(result.destination_volume_id))

        await self._reset()
        request = ServerRecreateRequest(
            source_launch_id=source.source_launch_id,
            manifest=source.manifest,
            name=name,
            plan_id=plan_id,
            volume_mounts=[
                NormalizedVolumeMount(
                    volume_id=str(destinations[requirement.mount_path]),
                    mount_path=requirement.mount_path,
                    mode=requirement.mode,
                )
                for requirement in requirements
            ],
        )
        try:
            normalized, revision_id = await recreation.prepare(request)
        except ProvenanceError as error:
            raise SnapshotError(error.code, error.status_code) from error

        if self.driver is None:
            raise SnapshotError("runtime_unavailable", 503)
        from app.services.server_launch_service import ServerLaunchService

        return await ServerLaunchService(self.db, self.driver).submit_pinned(
            actor_id, normalized, revision_id
        )


async def finalize_snapshots_for_backup(db, backup_id, backup_service=None) -> int:
    """Hook entry point used by volume completion paths (best-effort)."""
    service = ServerSnapshotService(db, backup_service=backup_service)
    return await service.finalize_for_backup(backup_id)
