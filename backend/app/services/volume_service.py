# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Volume management service with quota enforcement.
"""

import re
import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.config import settings
from app.container.client import get_container_client
from app.container.driver import ContainerDriverError
from app.core.logging import get_logger
from app.models.shared_workspace import SharedWorkspace, WorkspaceMember
from app.models.volume import Volume
from app.models.workspace_volume import WorkspaceVolume
from app.services.volume_mutation_service import guarded_volume_metadata
from app.services.xfs_quota_service import VOLUME_ID_LABEL, xfs_quota_service

logger = get_logger(__name__)

# Docker volume names must start with an alphanumeric character and contain
# only letters, numbers, underscores, dots, and hyphens.
_DOCKER_VOLUME_NAME_PATTERN = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]*$")
_MAX_VOLUME_NAME_LEN = 255


def _sanitize_docker_name_component(value: str) -> str:
    """Sanitize a string for use as a Docker volume name component.

    Lowercases the value, replaces invalid characters with hyphens, and
    strips leading/trailing separators so joined names remain valid.
    """
    value = value.lower()
    value = re.sub(r"[^a-z0-9_.-]+", "-", value)
    value = re.sub(r"^[_.-]+|[_.-]+$", "", value)
    return value


def make_docker_resource_name(
    prefix: str,
    user_identifier: str,
    server_name: str,
    suffix: str | None = "data",
    max_len: int = 240,
) -> str:
    """Build a Docker-compatible resource name from components.

    Each component is sanitized and lowercased. The resulting name always
    starts with an alphanumeric character and only contains characters
    allowed in Docker names. It is truncated if it exceeds `max_len`.

    ``user_identifier`` should be the user's UUID so that two users whose
    sanitized usernames collide still get distinct Docker resource names.

    Pass ``suffix=None`` to omit the suffix segment (useful for container
    names that follow the ``nukelab-server-{user_id}-{server_name}`` pattern).
    """
    safe_prefix = _sanitize_docker_name_component(prefix) or "nukelab"
    safe_user = _sanitize_docker_name_component(user_identifier) or "user"
    safe_server_name = _sanitize_docker_name_component(server_name) or "server"
    safe_suffix = _sanitize_docker_name_component(suffix) if suffix else None

    if safe_suffix:
        base = f"{safe_prefix}-{safe_user}-{safe_server_name}-{safe_suffix}"
        reserved_len = len(f"{safe_prefix}-{safe_user}--{safe_suffix}")
    else:
        base = f"{safe_prefix}-{safe_user}-{safe_server_name}"
        reserved_len = len(f"{safe_prefix}-{safe_user}-")

    if len(base) > max_len:
        # Truncate the server-name component while preserving prefix and suffix.
        allowed_server_len = max_len - reserved_len
        safe_server_name = safe_server_name[: max(1, allowed_server_len)]
        if safe_suffix:
            base = f"{safe_prefix}-{safe_user}-{safe_server_name}-{safe_suffix}"
        else:
            base = f"{safe_prefix}-{safe_user}-{safe_server_name}"
    return base


def make_toolchain_volume_name(image: str, max_len: int = 240) -> str:
    """Build a shared Docker volume name for a toolchain image.

    The name is derived only from the image reference so that every server
    using the same toolchain image mounts the same volume. This avoids
    copying several gigabytes of toolchain files for every server spawn.

    A short deterministic hash of the FULL image reference is appended so
    that two long references sharing a truncated prefix cannot collide and
    mount the wrong toolchain into a user's container.
    """
    import hashlib

    safe_prefix = _sanitize_docker_name_component("nukelab-toolchain") or "nukelab-toolchain"
    safe_image = _sanitize_docker_name_component(image) or "toolchain"
    digest = hashlib.sha256(image.encode("utf-8")).hexdigest()[:12]
    suffix = f"-{digest}"
    base = f"{safe_prefix}-{safe_image}"
    if len(base) + len(suffix) > max_len:
        base = base[: max_len - len(suffix)].rstrip("_.-")
    return base + suffix


def parse_size_bytes(value: str) -> int:
    """Parse a human-readable size string into bytes.

    Interactive launch validation and batch-job plan disk accounting share
    these byte semantics.
    """
    value = value.lower()
    multipliers = {
        "b": 1,
        "k": 1024,
        "m": 1024**2,
        "g": 1024**3,
        "t": 1024**4,
    }

    for suffix, multiplier in multipliers.items():
        if value.endswith(suffix):
            return int(float(value[:-1]) * multiplier)

    return int(value)


class VolumeService:
    """Docker volume management with database tracking"""

    def __init__(self, db: AsyncSession):
        self.db = db

    def _get_volume_storage_paths(self, name: str, mountpoint: str | None = None) -> list[str]:
        """Build a list of possible volume storage paths to try."""
        import os

        paths = []

        if settings.volume_storage_path:
            paths.append(os.path.join(settings.volume_storage_path, name, "_data"))

        if mountpoint:
            paths.append(mountpoint)

        paths.append(f"/var/lib/docker/volumes/{name}/_data")
        paths.append(f"/var/lib/containers/storage/volumes/{name}/_data")
        paths.append(
            f"{os.path.expanduser('~')}/.local/share/containers/storage/volumes/{name}/_data"
        )

        return paths

    async def create_volume(
        self,
        name: str,
        display_name: str,
        owner_id: str,
        max_size_bytes: int | None = None,
        description: str | None = None,
        visibility: str = "private",
    ) -> Volume:
        """Create a new volume record and Docker volume"""
        if (
            not name
            or len(name) > _MAX_VOLUME_NAME_LEN
            or not _DOCKER_VOLUME_NAME_PATTERN.match(name)
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid Docker volume name: {name!r}",
            )

        container_client = await get_container_client()

        volume_id = uuid.uuid4()

        # Create Docker volume
        try:
            await container_client.create_volume(
                name,
                labels={
                    "nukelab.managed": "true",
                    "nukelab.user.id": owner_id,
                    VOLUME_ID_LABEL: str(volume_id),
                },
            )
        except ContainerDriverError as e:
            logger.warning(
                "Docker volume creation failed",
                extra={"volume_name": name, "error": e.message},
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Failed to create Docker volume: {e.message}",
            ) from e

        # Create database record
        volume = Volume(
            id=volume_id,
            name=name,
            display_name=display_name,
            owner_id=owner_id,
            max_size_bytes=max_size_bytes,
            description=description,
            visibility=visibility,
            status="active",
        )
        self.db.add(volume)
        # Apply the declared quota before the row can become visible to batch
        # admission. Otherwise a job could select an active volume while its
        # kernel limit was still being installed.
        await self.db.flush()

        # Set XFS project quota if enabled and limit specified
        if max_size_bytes:
            quota_ok = await self._set_volume_quota(
                container_client, volume.id, name, max_size_bytes
            )
            if not quota_ok and settings.xfs_quota_enabled:
                if settings.batch_jobs_require_storage_enforcement:
                    await self.db.rollback()
                    await self._discard_uncommitted_volume(container_client, name, volume_id)
                    raise HTTPException(
                        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                        detail={"code": "volume_quota_unavailable"},
                    )
                logger.warning(
                    "XFS quota could not be set for volume %s; "
                    "falling back to periodic du-based enforcement",
                    name,
                )

        await self.db.commit()
        await self.db.refresh(volume)
        return volume

    @staticmethod
    async def _set_volume_quota(driver, volume_id, name: str, max_size_bytes: int) -> bool:
        """Install the volume quota, treating probe/command faults as failure."""
        try:
            return await xfs_quota_service.set_volume_quota(driver, volume_id, name, max_size_bytes)
        except Exception:
            logger.exception("XFS quota application failed for volume %s", name)
            return False

    @staticmethod
    async def _discard_uncommitted_volume(container_client, name: str, volume_id) -> None:
        """Remove only an uncommitted volume that is still owned by this request."""
        try:
            runtime = await container_client.get_volume(name)
            if runtime is not None:
                labels = runtime.get("Labels") or {}
                if runtime.get("Name") != name or labels.get(VOLUME_ID_LABEL) != str(volume_id):
                    return
                await container_client.delete_volume(name)
                if await container_client.get_volume(name) is not None:
                    return
            await xfs_quota_service.remove_volume_quota(name, volume_id)
        except ContainerDriverError:
            logger.exception("Failed to remove uncommitted runtime volume %s", name)

    async def get_volume(self, volume_id: str) -> Volume | None:
        """Get volume by ID"""
        from sqlalchemy.orm import selectinload

        result = await self.db.execute(
            select(Volume)
            .options(selectinload(Volume.server_mounts))
            .options(selectinload(Volume.owner))
            .where(Volume.id == volume_id)
        )
        return result.scalar_one_or_none()

    async def get_volume_by_name(self, name: str) -> Volume | None:
        """Get volume by Docker name"""
        result = await self.db.execute(select(Volume).where(Volume.name == name))
        return result.scalar_one_or_none()

    async def list_volumes(
        self, user_id: str, include_workspace_volumes: bool = True
    ) -> list[Volume]:
        """List volumes accessible to user (owned or in workspaces)"""
        conditions = [Volume.owner_id == user_id]

        if include_workspace_volumes:
            # Also include volumes from workspaces the user is a member of
            workspace_volume_query = (
                select(WorkspaceVolume.volume_id)
                .join(SharedWorkspace, WorkspaceVolume.workspace_id == SharedWorkspace.id)
                .join(WorkspaceMember, WorkspaceMember.workspace_id == SharedWorkspace.id)
                .where(or_(WorkspaceMember.user_id == user_id, SharedWorkspace.owner_id == user_id))
            )

            result = await self.db.execute(workspace_volume_query)
            workspace_volume_ids = [row[0] for row in result.all()]

            if workspace_volume_ids:
                conditions.append(Volume.id.in_(workspace_volume_ids))

        # Also include public volumes
        conditions.append(Volume.visibility == "public")

        query = (
            select(Volume)
            .options(
                selectinload(Volume.workspace_associations),
                selectinload(Volume.server_mounts),
                selectinload(Volume.owner),
            )
            .where(or_(*conditions))
        )
        result = await self.db.execute(query)
        return result.scalars().all()

    async def list_all_volumes(
        self,
        page: int = 1,
        limit: int = 20,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        search: str | None = None,
        status: str | None = None,
        visibility: str | None = None,
        owner_id: str | None = None,
    ) -> dict[str, Any]:
        """List ALL volumes (admin view) with pagination, sorting, and filtering."""
        from app.models.user import User

        query = select(Volume).options(
            selectinload(Volume.owner),
            selectinload(Volume.workspace_associations),
            # server_count in to_dict() is 0 unless server_mounts is loaded
            selectinload(Volume.server_mounts),
        )

        count_query = select(func.count()).select_from(Volume)

        # Apply status filter
        if status:
            query = query.where(Volume.status == status)
            count_query = count_query.where(Volume.status == status)

        # Apply visibility filter
        if visibility:
            query = query.where(Volume.visibility == visibility)
            count_query = count_query.where(Volume.visibility == visibility)

        # Apply owner filter
        if owner_id:
            query = query.where(Volume.owner_id == owner_id)
            count_query = count_query.where(Volume.owner_id == owner_id)

        # Apply search (volume name/display_name or owner username)
        if search:
            search_pattern = f"%{search}%"
            search_filter = or_(
                Volume.name.ilike(search_pattern),
                Volume.display_name.ilike(search_pattern),
                User.username.ilike(search_pattern),
            )
            query = query.join(User, Volume.owner_id == User.id).where(search_filter)
            count_query = count_query.join(User, Volume.owner_id == User.id).where(search_filter)
        else:
            # Still join User for sorting by username
            query = query.join(User, Volume.owner_id == User.id)

        # Get total count
        total_result = await self.db.execute(count_query)
        total = total_result.scalar() or 0

        # Apply sorting
        sort_column_map = {
            "name": Volume.name,
            "display_name": Volume.display_name,
            "created_at": Volume.created_at,
            "size_bytes": Volume.size_bytes,
            "username": User.username,
        }
        sort_column = sort_column_map.get(sort_by, Volume.created_at)

        if sort_order == "desc":
            query = query.order_by(sort_column.desc())
        else:
            query = query.order_by(sort_column.asc())

        # Apply pagination
        offset = (page - 1) * limit
        query = query.offset(offset).limit(limit)

        result = await self.db.execute(query)
        volumes = result.scalars().all()

        return {
            "volumes": [v.to_dict() for v in volumes],
            "total": total,
            "page": page,
            "limit": limit,
        }

    def validate_max_size(self, volume: Volume, max_size_bytes: int | None) -> None:
        """Validate that max_size_bytes is not below the volume's current size.

        Raises ValueError with a descriptive message if the limit would be
        set below the actual used bytes.
        """
        if max_size_bytes is not None and volume.size_bytes is not None:
            if max_size_bytes < volume.size_bytes:
                raise ValueError(
                    f"Cannot set volume limit ({max_size_bytes} bytes) "
                    f"below current volume size ({volume.size_bytes} bytes). "
                    f"Free up {volume.size_bytes - max_size_bytes} bytes first."
                )

    @guarded_volume_metadata
    async def update_volume(
        self,
        volume_id: str,
        display_name: str | None = None,
        description: str | None = None,
        visibility: str | None = None,
        max_size_bytes: int | None = None,
        status: str | None = None,
    ) -> Volume | None:
        """Update volume metadata"""
        volume = await self.get_volume(volume_id)
        if not volume:
            return None

        if display_name is not None:
            volume.display_name = display_name
        if description is not None:
            volume.description = description
        if visibility is not None:
            volume.visibility = visibility
        if max_size_bytes is not None:
            quota_ok = True
            if settings.xfs_quota_enabled:
                driver = await get_container_client()
                quota_ok = await self._set_volume_quota(
                    driver, volume.id, volume.name, max_size_bytes
                )
            if not quota_ok and settings.xfs_quota_enabled:
                if settings.batch_jobs_require_storage_enforcement:
                    # Never persist a cap that the kernel does not enforce.
                    raise HTTPException(
                        status_code=503,
                        detail={"code": "volume_quota_unavailable"},
                    )
                logger.warning(
                    "XFS quota could not be updated for volume %s; "
                    "falling back to periodic du-based enforcement",
                    volume.name,
                )
            volume.max_size_bytes = max_size_bytes
        if status is not None:
            volume.status = status

        await self.db.commit()
        await self.db.refresh(volume)
        return volume

    async def delete_volume(self, volume_id: str) -> bool:
        """Delete only an unattached volume; retain uncertainty instead of orphaning data."""
        from sqlalchemy import delete

        from app.models.server import Server
        from app.models.server_volume import ServerVolume
        from app.models.volume_operation import VolumeOperation
        from app.services.admission_service import acquire_admission_lock
        from app.services.volume_operation_service import (
            ACTIVE_STATES,
            acquire_volume_operations,
            transition_volume_operation,
        )

        if self.db.new or self.db.dirty or self.db.deleted:
            raise RuntimeError("Volume deletion requires a clean session")
        if self.db.in_transaction():
            await self.db.commit()
        identifier, operation_id = uuid.UUID(str(volume_id)), uuid.uuid4()
        async with self.db.begin():
            await acquire_admission_lock(self.db)
            volume = await self.db.get(
                Volume, identifier, populate_existing=True, with_for_update=True
            )
            if volume is None:
                return False
            if volume.status == "restoring" or await self.db.scalar(
                select(VolumeOperation.operation_id)
                .where(
                    VolumeOperation.volume_id == identifier,
                    VolumeOperation.state.in_(ACTIVE_STATES),
                )
                .limit(1)
            ):
                raise HTTPException(409, {"code": "volume_busy"})
            if await self.db.scalar(
                select(ServerVolume.server_id).where(ServerVolume.volume_id == identifier).limit(1)
            ) or await self.db.scalar(
                select(Server.id).where(Server.volume_id == identifier).limit(1)
            ):
                raise ValueError("Volume is still mounted or selected by a server")
            guard = (
                await acquire_volume_operations(
                    self.db,
                    volume_ids=[identifier],
                    owner_id=volume.owner_id,
                    operation_id=operation_id,
                    kind="writer",
                )
            )[0]
            token, name, previous_status = guard.fencing_token, volume.name, volume.status
            volume.status = "deleting"
        mutating = False
        try:
            driver = await get_container_client()
            from app.services.volume_recovery_runtime import (
                RuntimeRecoveryError,
                VolumeRecoveryRuntime,
            )

            try:
                await VolumeRecoveryRuntime(driver).assert_detached(name)
            except RuntimeRecoveryError as error:
                raise ValueError(error.code) from error
            await xfs_quota_service.remember_volume_quota(driver, name, identifier)
            mutating = True
            try:
                await driver.delete_volume(name)
            except ContainerDriverError as error:
                if error.status != 404:
                    raise
            if await driver.get_volume(name) is not None:
                raise ContainerDriverError("Volume removal could not be verified")
            async with self.db.begin():
                await transition_volume_operation(
                    self.db,
                    operation_id=operation_id,
                    volume_id=identifier,
                    fencing_token=token,
                    state="succeeded",
                    executor_terminated=True,
                )
                await self.db.execute(
                    delete(VolumeOperation).where(
                        VolumeOperation.volume_id == identifier,
                        VolumeOperation.state.not_in(ACTIVE_STATES),
                    )
                )
                current = await self.db.get(Volume, identifier, populate_existing=True)
                await self.db.delete(current)
            try:
                await xfs_quota_service.remove_volume_quota(name, identifier)
            except Exception:
                logger.exception("Failed to remove quota after verified volume deletion")
            return True
        except BaseException as error:
            await self.db.rollback()
            async with self.db.begin():
                await transition_volume_operation(
                    self.db,
                    operation_id=operation_id,
                    volume_id=identifier,
                    fencing_token=token,
                    state="recovery_required" if mutating else "failed",
                    executor_terminated=not mutating,
                )
                if not mutating:
                    current = await self.db.get(Volume, identifier)
                    current.status = previous_status
            if not isinstance(error, Exception):
                raise
            if isinstance(error, ValueError) and not mutating:
                raise
            raise HTTPException(503, {"code": "volume_recovery_required"}) from error

    async def update_volume_size(self, volume_id: str) -> int | None:
        """Update volume size from filesystem"""
        volume = await self.get_volume(volume_id)
        if not volume:
            return None

        size_bytes, _source = await self.measure_volume_size(volume.name)
        if size_bytes is not None:
            volume.size_bytes = size_bytes
            await self.db.commit()

            # Warn if volume is near limit (90%)
            if volume.max_size_bytes and volume.max_size_bytes > 0:
                usage_pct = int((size_bytes / volume.max_size_bytes) * 100)
                if usage_pct >= 90:
                    from app.services.notification_service import NotificationService

                    notif_service = NotificationService(self.db)
                    await notif_service.volume_near_limit(
                        user_id=volume.owner_id,
                        volume_name=volume.display_name or volume.name,
                        usage_pct=usage_pct,
                    )
        return size_bytes

    async def get_volume_size(self, name: str, mountpoint: str | None = None) -> int | None:
        """Get volume size in bytes (requires du command)"""
        import os
        import subprocess

        paths_to_try = self._get_volume_storage_paths(name, mountpoint)

        for path in paths_to_try:
            if os.path.exists(path):
                try:
                    result = subprocess.run(
                        ["du", "-sb", path], capture_output=True, text=True, timeout=10
                    )
                    if result.returncode == 0:
                        return int(result.stdout.split()[0])
                except Exception:
                    continue

        return None

    async def measure_volume_size(self, volume_name: str) -> tuple[int | None, str | None]:
        """Measure volume disk usage: XFS project quota report when available
        (fast, no disk walk), otherwise fall back to du -sb.

        Returns (size_bytes, source) where source is "xfs" or "du",
        or (None, None) when the volume cannot be measured.
        """
        if xfs_quota_service._xfs_quota_available():
            xfs_data = xfs_quota_service.get_quota_usage(volume_name)
            if xfs_data is not None:
                return xfs_data["used_bytes"], "xfs"

        size_bytes = await self.get_volume_size(volume_name)
        if size_bytes is not None:
            return size_bytes, "du"

        return None, None

    async def check_volumes_quota(
        self, volume_ids: list[str], plan_disk_limit: str
    ) -> dict[str, Any]:
        """Batch quota check: fetches all volumes once, updates sizes once,
        and performs both per-volume and aggregate checks in-memory.

        This eliminates the N+1 pattern of calling check_quota() and
        check_aggregate_quota() separately for the same volumes.
        """
        # 1. Batch fetch all volumes
        result = await self.db.execute(select(Volume).where(Volume.id.in_(volume_ids)))
        volumes = {str(v.id): v for v in result.scalars().all()}

        if missing := set(volume_ids) - set(volumes):
            return {
                "allowed": False,
                "reason": f"Volume(s) not found: {', '.join(sorted(missing))}",
            }

        # 2. Update sizes once per volume on the ORM objects
        # (caller is responsible for committing the session)
        for vid in volume_ids:
            volume = volumes[vid]
            size_bytes, _source = await self.measure_volume_size(volume.name)
            if size_bytes is not None and volume.size_bytes != size_bytes:
                volume.size_bytes = size_bytes

        # 3. Parse plan limit once
        plan_bytes = self._parse_memory(plan_disk_limit)

        # 4. Per-volume checks
        for vid in volume_ids:
            volume = volumes[vid]
            if volume.size_bytes and volume.size_bytes > plan_bytes:
                over_by = volume.size_bytes - plan_bytes
                return {
                    "allowed": False,
                    "reason": (
                        f"Volume '{volume.display_name or volume.name}' "
                        f"({self._human_size(volume.size_bytes)}) exceeds plan limit "
                        f"({plan_disk_limit}). Free up {self._human_size(over_by)} or upgrade your plan."
                    ),
                }

        # 5. Aggregate check
        total_bytes = sum(
            v.max_size_bytes if v.max_size_bytes is not None else (v.size_bytes or 0)
            for v in volumes.values()
        )

        if total_bytes > plan_bytes:
            over_by = total_bytes - plan_bytes
            return {
                "allowed": False,
                "reason": (
                    f"Total mounted volume capacity ({self._human_size(total_bytes)}) exceeds "
                    f"plan limit ({plan_disk_limit}). "
                    f"Free up {self._human_size(over_by)} or upgrade your plan."
                ),
                "total_size": total_bytes,
                "plan_limit": plan_bytes,
                "over_by": over_by,
            }

        return {"allowed": True}

    async def record_mount(self, volume_id: str):
        """Update last_mounted_at when a server mounts this volume"""
        volume = await self.get_volume(volume_id)
        if volume:
            volume.last_mounted_at = datetime.now(UTC).replace(tzinfo=None)

    async def mark_home_volume(self, volume_id: str):
        """Persistently mark a volume as having been used as a home directory.
        This flag survives server deletion so users are always warned before sharing."""
        volume = await self.get_volume(volume_id)
        if volume:
            if not volume.labels:
                volume.labels = {}
            if not volume.labels.get("was_home_volume"):
                volume.labels["was_home_volume"] = True
                await self.db.commit()

    def _parse_memory(self, memory_str: str) -> int:
        """Parse memory string to bytes"""
        return parse_size_bytes(memory_str)

    def _human_size(self, size_bytes: int) -> str:
        """Convert bytes to human readable string"""
        for unit in ["B", "KB", "MB", "GB", "TB"]:
            if size_bytes < 1024.0:
                return f"{size_bytes:.1f} {unit}"
            size_bytes /= 1024.0
        return f"{size_bytes:.1f} PB"
