# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""XFS project quota integration for kernel-enforced volume size limits.

Provides real-time disk enforcement by assigning a unique XFS project ID to each
volume directory and setting a hard byte limit. Works alongside the periodic
du-based enforcement task (which serves as fallback on non-XFS filesystems).

Requirements:
    - Host filesystem must be XFS mounted with prjquota/pquota
    - xfsprogs installed inside the backend container (xfs_quota, xfs_io)
    - Container must have CAP_SYS_ADMIN to run xfs_quota

Setup on host (replace /data/docker with your Docker data-root):
    mount -o remount,prjquota /data/docker
    # or in fstab:
    /dev/sdXn /data/docker xfs defaults,prjquota 0 0
"""

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from anyio import to_thread

from app.config import settings
from app.container.driver import ContainerDriverError
from app.core.logging import get_logger

logger = get_logger(__name__)

_DEFAULT_STORAGE_PATH = "/var/lib/docker/volumes"
VOLUME_ID_LABEL = "nukelab.volume.id"
_PROJECT_ID_SPAN = 1_000_000
_XFS_REPORT_BLOCK_BYTES = 1024
_MAX_ALLOCATION_ATTEMPTS = 128
_MAX_LEGACY_VOLUME_ENTRIES = 4096
_PROJECT_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,254}")


# XFS_XFLAG_PROJINHERIT: children created under the volume root inherit its
# project ID and therefore its project quota.
_XFS_PROJINHERIT_FLAG = 0x200


@dataclass(frozen=True, slots=True)
class XfsQuotaProbe:
    """Read-only result of checking the configured volume storage path."""

    available: bool
    reason: str
    path: str


@dataclass(frozen=True, slots=True)
class XfsVolumeQuotaProof:
    """Read-only proof for one named volume's project quota.

    ``enforced`` is true only after the exact volume path is shown to have the
    exclusive project assignment, the project-inherit flag, and a positive
    hard byte limit tied to that same project on the expected XFS mount.
    """

    enforced: bool
    reason: str
    volume_name: str
    volume_path: str | None = None
    mountpoint: str | None = None
    device: str | None = None
    project_id: int | None = None
    inherits_project: bool = False
    hard_limit_bytes: int | None = None
    used_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class _MountRecord:
    mountpoint: str
    device: str
    fs_type: str
    options: frozenset[str]


@dataclass(frozen=True, slots=True)
class _QuotaTarget:
    path: str
    mount: _MountRecord
    filesystem: str
    inode: int


@dataclass(frozen=True, slots=True)
class _ProjectOwner:
    filesystem: str
    project_id: int
    volume_id: str
    path: str
    inode: int

    def matches(self, target: _QuotaTarget, volume_id: str) -> bool:
        return (
            self.filesystem == target.filesystem
            and self.path == target.path
            and self.inode == target.inode
            and self.volume_id == volume_id
        )


class XfsQuotaService:
    """Manage XFS project quotas for volume directories."""

    def __init__(self):
        self.enabled = settings.xfs_quota_enabled
        self.project_id_start = settings.xfs_project_id_start
        self.projects_file = settings.xfs_projects_file
        self._xfs_checked = False
        self._xfs_available = False

    def _is_xfs(self, path: str) -> bool:
        """Check if the given path resides on an XFS filesystem."""
        try:
            result = subprocess.run(
                ["stat", "-f", "-c", "%T", path],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return result.returncode == 0 and "xfs" in result.stdout.lower()
        except Exception:
            return False

    def _has_cap_sys_admin(self) -> bool:
        """Check if we have CAP_SYS_ADMIN (required for xfs_quota)."""
        try:
            result = subprocess.run(
                ["xfs_quota", "-x", "-c", "state", "/"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            return not (result.returncode != 0 and "permission" in result.stderr.lower())
        except Exception:
            return False

    def _xfs_quota_available(self) -> bool:
        """Check if xfs_quota binary is available and the volume path is on XFS."""
        if self._xfs_checked:
            return self._xfs_available

        try:
            result = subprocess.run(
                ["which", "xfs_quota"],
                capture_output=True,
                timeout=5,
            )
            if result.returncode != 0:
                self._xfs_checked = True
                self._xfs_available = False
                return False
        except Exception:
            self._xfs_checked = True
            self._xfs_available = False
            return False

        check_path = settings.volume_storage_path or _DEFAULT_STORAGE_PATH
        is_xfs = self._is_xfs(check_path)

        if not is_xfs:
            self._xfs_checked = True
            self._xfs_available = False
            logger.warning(
                "XFS project quotas not available: path %s is not XFS",
                check_path,
            )
            return False

        has_cap = self._has_cap_sys_admin()
        self._xfs_available = has_cap
        self._xfs_checked = True

        if has_cap:
            logger.info("XFS project quotas available on %s", check_path)
        else:
            logger.warning(
                "XFS project quotas not available: xfs_quota found but "
                "CAP_SYS_ADMIN missing (run container privileged or add cap)"
            )

        return self._xfs_available

    def probe_configured_storage(self) -> XfsQuotaProbe:
        """Report whether the configured storage path can enforce write limits.

        This is a read-only preflight. It never creates directories, writes the
        projects file, applies a project ID or changes a quota. The result is
        intentionally not cached so an operator can repair the host and retry
        without restarting the backend.
        """
        configured = settings.volume_storage_path or _DEFAULT_STORAGE_PATH
        if not settings.xfs_quota_enabled:
            return XfsQuotaProbe(False, "xfs_quota_disabled", configured)
        existing = _existing_ancestor(configured)
        if existing is None:
            return XfsQuotaProbe(False, "storage_path_unavailable", configured)
        if shutil.which("xfs_quota") is None:
            return XfsQuotaProbe(False, "xfs_quota_missing", configured)
        if not self._is_xfs(existing):
            return XfsQuotaProbe(False, "storage_not_xfs", configured)
        mountpoint = self._find_mountpoint(existing)
        if not {"prjquota", "pquota"} & self._mount_options(mountpoint):
            return XfsQuotaProbe(False, "project_quota_not_enabled", configured)
        if not _has_effective_cap_sys_admin():
            return XfsQuotaProbe(False, "cap_sys_admin_missing", configured)
        if not self._xfs_quota_can_query(mountpoint):
            return XfsQuotaProbe(False, "xfs_quota_unusable", configured)
        return XfsQuotaProbe(True, "enforced", configured)

    @staticmethod
    def _mount_options(mountpoint: str) -> set[str]:
        """Return the kernel mount options for a mountpoint (read-only)."""
        try:
            target = os.path.realpath(mountpoint)
            with open("/proc/self/mounts", encoding="utf-8") as mounts:
                for line in mounts:
                    fields = line.split()
                    if len(fields) >= 4 and os.path.realpath(_unescape_mount(fields[1])) == target:
                        return set(fields[3].split(","))
        except OSError:
            pass
        return set()

    @staticmethod
    def _xfs_quota_can_query(mountpoint: str) -> bool:
        """Verify that the kernel is actually enforcing project quotas."""
        try:
            result = subprocess.run(
                ["xfs_quota", "-x", "-c", "state -p", mountpoint],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return (
            result.returncode == 0
            and not result.stderr
            and re.search(r"(?m)^\s*Enforcement:[ \t]+ON[ \t]*$", result.stdout) is not None
        )

    def probe_volume_quota(
        self,
        volume_name: str,
        *,
        volume_id,
        daemon_volume: dict | None,
        expected_limit_bytes: int | None = None,
    ) -> XfsVolumeQuotaProof:
        """Read the hard limit only after proving daemon and project ownership."""
        if not self.enabled:
            return XfsVolumeQuotaProof(False, "xfs_quota_disabled", volume_name)
        target = self._volume_target(volume_name, str(volume_id), daemon_volume)
        if isinstance(target, str):
            return XfsVolumeQuotaProof(False, target, volume_name)
        for tool in ("xfs_quota", "xfs_io"):
            if shutil.which(tool) is None:
                return XfsVolumeQuotaProof(False, f"{tool}_missing", volume_name)
        if not _has_effective_cap_sys_admin():
            return XfsVolumeQuotaProof(False, "cap_sys_admin_missing", volume_name)

        details = {
            "volume_path": target.path,
            "mountpoint": target.mount.mountpoint,
            "device": target.mount.device,
        }
        try:
            # A first-time legacy probe may have no lock file. The verifier still
            # reads an atomic snapshot and legacy setup cannot change an existing
            # active volume while admission rechecks its writer exclusion.
            with self._ownership_lock(write=False):
                owners = self._read_owners()
                owner, error = self._find_owner(owners, target, str(volume_id))
                if error:
                    return XfsVolumeQuotaProof(False, error, volume_name, **details)
                if owner is None:
                    return XfsVolumeQuotaProof(
                        False, "project_assignment_mismatch", volume_name, **details
                    )
                details["project_id"] = owner.project_id
                identity = self._read_project_identity(target.path)
                if identity is None:
                    return XfsVolumeQuotaProof(
                        False, "project_assignment_unreadable", volume_name, **details
                    )
                if identity[0] != owner.project_id:
                    return XfsVolumeQuotaProof(
                        False, "project_assignment_mismatch", volume_name, **details
                    )
                if not identity[1]:
                    return XfsVolumeQuotaProof(
                        False, "project_inheritance_missing", volume_name, **details
                    )
                if not self._xfs_quota_can_query(target.mount.mountpoint):
                    return XfsVolumeQuotaProof(False, "xfs_quota_unusable", volume_name, **details)
                quota = self._read_project_quota(owner.project_id, target.mount.mountpoint)
        except (OSError, ValueError):
            return XfsVolumeQuotaProof(
                False, "project_ownership_unavailable", volume_name, **details
            )
        if quota is None:
            return XfsVolumeQuotaProof(
                False, "quota_report_unavailable", volume_name, inherits_project=True, **details
            )
        used_bytes, hard_limit_bytes = quota
        reason = "enforced"
        if hard_limit_bytes <= 0:
            reason = "quota_hard_limit_missing"
        elif expected_limit_bytes is not None and hard_limit_bytes != expected_limit_bytes:
            reason = "quota_limit_mismatch"
        return XfsVolumeQuotaProof(
            reason == "enforced",
            reason,
            volume_name,
            inherits_project=True,
            used_bytes=used_bytes,
            hard_limit_bytes=hard_limit_bytes,
            **details,
        )

    def _expected_mount_record(self) -> _MountRecord | None:
        return _mount_record(settings.volume_storage_path or _DEFAULT_STORAGE_PATH)

    def _volume_target(
        self, volume_name: str, volume_id: str, daemon_volume: dict | None
    ) -> _QuotaTarget | str:
        """Resolve the ordinary local Docker root that will be mounted at /work."""
        if not isinstance(daemon_volume, dict) or not _PROJECT_NAME.fullmatch(volume_name):
            return "volume_mount_unverified"
        storage = os.path.abspath(settings.volume_storage_path or _DEFAULT_STORAGE_PATH)
        path = os.path.join(storage, volume_name, "_data")
        labels = daemon_volume.get("Labels")
        if labels is None:
            labels = {}
        if (
            daemon_volume.get("Name") != volume_name
            or daemon_volume.get("Driver") != "local"
            or daemon_volume.get("Options") not in (None, {})
            or daemon_volume.get("Scope", "local") != "local"
            or daemon_volume.get("Mountpoint") != path
            or not isinstance(labels, dict)
            or labels.get(VOLUME_ID_LABEL, volume_id) != volume_id
            or os.path.realpath(path) != path
        ):
            return "volume_mount_unverified"

        try:
            volume_stat = os.stat(path)
            root_stat = os.stat(storage)
            if not os.path.isdir(path):
                return "volume_path_unavailable"
            expected_mount, mount = self._expected_mount_record(), _mount_record(path)
            filesystem = str(os.statvfs(path).f_fsid)
        except OSError:
            return "volume_path_unavailable"
        if mount is None or mount.fs_type != "xfs":
            return "storage_not_xfs"
        if expected_mount is None:
            return "storage_path_unavailable"
        if (
            volume_stat.st_dev != root_stat.st_dev
            or mount.device != expected_mount.device
            or mount.mountpoint != expected_mount.mountpoint
        ):
            return "storage_backing_mismatch"
        if not {"prjquota", "pquota"} & mount.options:
            return "project_quota_not_enabled"
        return _QuotaTarget(path, mount, filesystem, volume_stat.st_ino)

    @contextmanager
    def _ownership_lock(self, *, write: bool):
        lock_path = Path(self.projects_file + ".lock")
        if write:
            lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = lock_path.open("a+b" if write else "rb")
        except FileNotFoundError:
            if write:
                raise
            yield
            return
        with handle:
            if write:
                deadline = time.monotonic() + 4
                while True:
                    try:
                        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        break
                    except BlockingIOError:
                        if time.monotonic() >= deadline:
                            raise
                        time.sleep(0.02)
            else:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            yield

    def _read_owners(self) -> list[_ProjectOwner]:
        try:
            with open(self.projects_file + ".owners", encoding="utf-8") as source:
                rows = json.load(source)
        except FileNotFoundError:
            return []
        if not isinstance(rows, dict) or rows.get("version") != 1:
            raise ValueError("Unsupported XFS project registry")
        try:
            owners = [_ProjectOwner(**row) for row in rows["owners"]]
        except (TypeError, KeyError) as error:
            raise ValueError("Unreadable XFS project owner records") from error
        for owner in owners:
            if (
                not isinstance(owner.filesystem, str)
                or type(owner.project_id) is not int
                or not 0 < owner.project_id <= 0xFFFFFFFF
                or not isinstance(owner.volume_id, str)
                or not owner.volume_id
                or not isinstance(owner.path, str)
                or not os.path.isabs(owner.path)
                or type(owner.inode) is not int
                or owner.inode <= 0
            ):
                raise ValueError("Invalid XFS project owner record")
        keys = {(owner.filesystem, owner.project_id) for owner in owners}
        volumes = {(owner.filesystem, owner.volume_id) for owner in owners}
        paths = {(owner.filesystem, owner.path) for owner in owners}
        if len(owners) != len(keys) or len(owners) != len(volumes) or len(owners) != len(paths):
            raise ValueError("Conflicting XFS project owner records")
        return owners

    def _write_owners(self, owners: list[_ProjectOwner]) -> None:
        contents = json.dumps({"version": 1, "owners": [asdict(owner) for owner in owners]})
        self._write_project_file(Path(self.projects_file + ".owners"), contents)

    @staticmethod
    def _write_project_file(path: Path, contents: str) -> None:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=path.name + ".", delete=False, encoding="utf-8"
        ) as handle:
            temporary = Path(handle.name)
            try:
                handle.write(contents)
                handle.flush()
                os.fsync(handle.fileno())
                os.replace(temporary, path)
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                temporary.unlink(missing_ok=True)

    def _read_legacy_projects(self) -> list[tuple[int, str]]:
        """Read the previous mapping without changing or normalizing it in place."""
        rows = []
        try:
            with open(self.projects_file, encoding="utf-8") as legacy:
                for line in legacy:
                    entry = line.strip()
                    if not entry or entry.startswith("#"):
                        continue
                    number, sep, path = entry.partition(":")
                    if not sep or not number.isdecimal() or not os.path.isabs(path):
                        raise ValueError("Unreadable legacy XFS project mapping")
                    rows.append((int(number), os.path.realpath(path)))
        except FileNotFoundError:
            pass
        return rows

    def _find_owner(
        self, owners: list[_ProjectOwner], target: _QuotaTarget, volume_id: str
    ) -> tuple[_ProjectOwner | None, str | None]:
        for owner in owners:
            if owner.filesystem != target.filesystem:
                continue
            if owner.path == target.path or owner.volume_id == volume_id:
                if owner.matches(target, volume_id):
                    return owner, None
                return None, "project_ownership_conflict"

        legacy = self._read_legacy_projects()
        ids = [number for number, path in legacy if path == target.path]
        if not ids:
            return None, None
        if len(ids) != 1 or ids[0] <= 0 or sum(number == ids[0] for number, _ in legacy) != 1:
            return None, "project_ownership_conflict"
        project_id = ids[0]
        if any(
            owner.filesystem == target.filesystem and owner.project_id == project_id
            for owner in owners
        ):
            return None, "project_ownership_conflict"
        identity = self._read_project_identity(target.path)
        if not identity or identity != (project_id, True):
            return None, "project_assignment_mismatch"
        if not self._legacy_project_exclusive(target, project_id):
            return None, "project_ownership_conflict"
        return _ProjectOwner(
            target.filesystem, project_id, volume_id, target.path, target.inode
        ), None

    @staticmethod
    def _legacy_project_exclusive(target: _QuotaTarget, project_id: int) -> bool:
        """Detect older hash collisions even when the second write erased its mapping."""
        storage = Path(target.path).parent.parent
        with os.scandir(storage) as names:
            for index, entry in enumerate(names):
                if index >= _MAX_LEGACY_VOLUME_ENTRIES:
                    return False
                path = Path(entry.path) / "_data"
                if path == Path(target.path) or not path.is_dir():
                    continue
                if str(os.statvfs(path).f_fsid) != target.filesystem:
                    continue
                identity = _read_project_inode(path)
                if identity is None or identity == project_id:
                    return False
        return True

    @staticmethod
    def _read_project_identity(volume_path: str) -> tuple[int, bool] | None:
        """Read the directory's project ID and inherit flag with xfs_io."""
        try:
            result = subprocess.run(
                ["xfs_io", "-c", "stat", volume_path],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        project_match = re.search(r"fsxattr\.projid\s*=\s*(\d+)", result.stdout)
        flags_match = re.search(r"fsxattr\.xflags\s*=\s*(0x[0-9a-fA-F]+|\d+)", result.stdout)
        if project_match is None or flags_match is None:
            return None
        try:
            project_id = int(project_match.group(1))
            xflags = int(flags_match.group(1), 0)
        except ValueError:
            return None
        return project_id, bool(xflags & _XFS_PROJINHERIT_FLAG)

    def _read_project_quota(self, project_id: int, mountpoint: str) -> tuple[int, int] | None:
        state = self._project_quota_state(project_id, mountpoint)
        if state is None or state == ():
            return None
        used, _soft, hard = state
        return used, hard

    def _project_quota_state(
        self, project_id: int, mountpoint: str
    ) -> tuple[int, int, int] | tuple[()] | None:
        """Return the exact numeric quota row, absent row, or unavailable report."""
        try:
            result = self._run_xfs_quota(
                f"report -p -b -N -L {project_id} -U {project_id}",
                mountpoint=mountpoint,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0 or getattr(result, "stderr", ""):
            return None
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 4 or parts[0].lstrip("#") != str(project_id):
                continue
            used, soft, hard = (_parse_quota_value(value) for value in parts[1:4])
            if used is None or soft is None or hard is None:
                return None
            # Without -h, xfs_quota reports block counters in KiB.
            return (
                used * _XFS_REPORT_BLOCK_BYTES,
                soft * _XFS_REPORT_BLOCK_BYTES,
                hard * _XFS_REPORT_BLOCK_BYTES,
            )
        return ()

    def _find_mountpoint(self, path: str) -> str:
        """Find the filesystem mountpoint for a given path."""
        path = os.path.abspath(path)
        if not os.path.exists(path):
            while path and not os.path.exists(path):
                path = os.path.dirname(path)
            if not path:
                return "/"

        st = os.lstat(path)
        current_dev = st.st_dev

        while True:
            parent = os.path.dirname(path)
            if parent == path:
                return path
            try:
                parent_dev = os.lstat(parent).st_dev
            except OSError:
                return path
            if parent_dev != current_dev:
                return path
            path = parent

    def _project_id(self, volume_name: str) -> int:
        """Choose the first candidate; ownership is allocated under the filesystem lock."""
        digest = hashlib.md5(volume_name.encode("utf-8"), usedforsecurity=False)
        return self.project_id_start + (int(digest.hexdigest(), 16) % _PROJECT_ID_SPAN)

    def _allocate_project(
        self, owners: list[_ProjectOwner], target: _QuotaTarget, volume_name: str
    ) -> int | None:
        used = {owner.project_id for owner in owners if owner.filesystem == target.filesystem}
        used.update(number for number, _ in self._read_legacy_projects())
        candidate = self._project_id(volume_name) - self.project_id_start
        deadline = time.monotonic() + 4
        for offset in range(_MAX_ALLOCATION_ATTEMPTS):
            number = self.project_id_start + (candidate + offset) % _PROJECT_ID_SPAN
            if number in used or not 0 < number <= 0xFFFFFFFF:
                continue
            state = self._project_quota_state(number, target.mount.mountpoint)
            if state is None or time.monotonic() >= deadline:
                return None
            if state == ():
                return number
        return None

    def _run_xfs_quota(
        self, command: str, *, mountpoint: str, project_file: str | None = None
    ) -> subprocess.CompletedProcess:
        cmd = ["xfs_quota", "-x", "-D", project_file or "/dev/null", "-P", "/dev/null"]
        return subprocess.run(
            [*cmd, "-c", command, mountpoint], capture_output=True, text=True, timeout=10
        )

    async def set_volume_quota(self, driver, volume_id, volume_name: str, bytes_limit: int) -> bool:
        """Bind mutation to the exact inspected local volume and wait for its native work."""
        if not self.enabled:
            return False
        try:
            daemon_volume = await driver.get_volume(volume_name)
        except ContainerDriverError:
            return False
        return await to_thread.run_sync(
            self.set_quota, volume_name, bytes_limit, str(volume_id), daemon_volume
        )

    def set_quota(
        self,
        volume_name: str,
        bytes_limit: int,
        volume_id: str | None = None,
        daemon_volume: dict | None = None,
    ) -> bool:
        """Register exclusive ownership before changing any inode or hard limit."""
        if not self.enabled or not volume_id or not self._xfs_quota_available():
            return False
        target = self._volume_target(volume_name, volume_id, daemon_volume)
        if (
            isinstance(target, str)
            or bytes_limit < 0
            or bytes_limit % _XFS_REPORT_BLOCK_BYTES
            or not self._xfs_quota_can_query(target.mount.mountpoint)
        ):
            return False
        try:
            with self._ownership_lock(write=True):
                owners = self._read_owners()
                owner, error = self._find_owner(owners, target, volume_id)
                identity = self._read_project_identity(target.path)
                if error or identity is None:
                    return False
                if owner is None:
                    if identity != (0, False):
                        return False
                    labels = daemon_volume.get("Labels") or {}
                    if labels.get(VOLUME_ID_LABEL) != volume_id:
                        return False
                    number = self._allocate_project(owners, target, volume_name)
                    if number is None:
                        return False
                    owner = _ProjectOwner(
                        target.filesystem, number, volume_id, target.path, target.inode
                    )
                if owner not in owners:
                    self._write_owners([*owners, owner])

                # A killed setup may leave a claimed root with mixed descendants.
                # Reapply the whole project until the first positive hard limit;
                # regular resize then only changes the existing kernel limit.
                number = owner.project_id
                state = self._project_quota_state(number, target.mount.mountpoint)
                if state is None or identity[0] not in (0, number):
                    return False
                if identity != (number, True) or not state or not state[2]:
                    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8") as project:
                        project.write(f"{number}:{target.path}\n")
                        project.flush()
                        result = self._run_xfs_quota(
                            f"project -s {number}",
                            mountpoint=target.mount.mountpoint,
                            project_file=project.name,
                        )
                    if (
                        result.returncode != 0
                        or result.stderr
                        or self._read_project_identity(target.path) != (number, True)
                    ):
                        return False
                return self._set_hard_limit(number, target.mount.mountpoint, bytes_limit)
        except (OSError, ValueError, subprocess.SubprocessError):
            logger.warning("XFS quota operation failed for volume %s", volume_name, exc_info=True)
            return False

    def _set_hard_limit(self, project_id: int, mountpoint: str, bytes_limit: int) -> bool:
        result = self._run_xfs_quota(
            f"limit -p bhard={bytes_limit} {project_id}", mountpoint=mountpoint
        )
        if result.returncode != 0 or result.stderr:
            return False
        observed = self._project_quota_state(project_id, mountpoint)
        return observed is not None and (observed[2] if observed else 0) == bytes_limit

    async def remember_volume_quota(self, driver, volume_name: str, volume_id) -> None:
        """Record a legacy assignment while its daemon volume and inode still exist."""
        if not self.enabled:
            return
        try:
            daemon_volume = await driver.get_volume(volume_name)
            await to_thread.run_sync(
                self._remember_volume_quota, volume_name, str(volume_id), daemon_volume
            )
        except (ContainerDriverError, OSError, ValueError):
            logger.warning("Could not record legacy XFS quota for %s", volume_name, exc_info=True)

    def _remember_volume_quota(self, volume_name: str, volume_id: str, daemon_volume) -> None:
        with self._ownership_lock(write=True):
            target = self._volume_target(volume_name, volume_id, daemon_volume)
            if isinstance(target, str):
                return
            owners = self._read_owners()
            owner, _error = self._find_owner(owners, target, volume_id)
            if owner is not None and owner not in owners:
                self._write_owners([*owners, owner])

    def _remove_legacy_project(self, owner: _ProjectOwner) -> None:
        path = Path(self.projects_file)
        if (owner.project_id, owner.path) not in self._read_legacy_projects():
            return
        retained = []
        for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
            number, _, project_path = line.strip().partition(":")
            if (
                number.isdecimal()
                and int(number) == owner.project_id
                and os.path.realpath(project_path) == owner.path
            ):
                continue
            retained.append(line)
        self._write_project_file(path, "".join(retained))

    async def remove_volume_quota(self, volume_name: str, volume_id) -> bool:
        if not self.enabled:
            return False
        return await to_thread.run_sync(self.remove_quota, volume_name, volume_id)

    def remove_quota(self, volume_name: str, volume_id=None) -> bool:
        """Clear one registered quota after verified volume deletion and zero usage."""
        if not self.enabled or volume_id is None or not _PROJECT_NAME.fullmatch(volume_name):
            return False
        storage = os.path.abspath(settings.volume_storage_path or _DEFAULT_STORAGE_PATH)
        path = os.path.join(storage, volume_name, "_data")
        try:
            with self._ownership_lock(write=True):
                mount = self._expected_mount_record()
                if mount is None or mount.fs_type != "xfs" or os.path.lexists(path):
                    return False
                filesystem = str(os.statvfs(storage).f_fsid)
                owners = self._read_owners()
                owner = next(
                    (
                        owner
                        for owner in owners
                        if owner.filesystem == filesystem
                        and owner.volume_id == str(volume_id)
                        and owner.path == path
                    ),
                    None,
                )
                if owner is None:
                    return False
                target = _QuotaTarget(path, mount, filesystem, owner.inode)
                if not self._legacy_project_exclusive(target, owner.project_id):
                    return False
                state = self._project_quota_state(owner.project_id, mount.mountpoint)
                if state is None or (state and state[0]):
                    return False
                if not self._set_hard_limit(owner.project_id, mount.mountpoint, 0):
                    return False
                self._remove_legacy_project(owner)
                self._write_owners([item for item in owners if item != owner])
                return True
        except (OSError, ValueError, subprocess.SubprocessError):
            logger.warning("XFS quota removal failed for volume %s", volume_name, exc_info=True)
            return False

    def get_quota_usage(self, volume_name: str) -> dict | None:
        """Read verified project usage, falling back to the caller's disk walk."""
        if not self.enabled or not _PROJECT_NAME.fullmatch(volume_name):
            return None
        storage = os.path.abspath(settings.volume_storage_path or _DEFAULT_STORAGE_PATH)
        path = os.path.join(storage, volume_name, "_data")
        try:
            with self._ownership_lock(write=False):
                owners = self._read_owners()
                filesystem = str(os.statvfs(path).f_fsid)
                mount = _mount_record(path)
                if mount is None or mount.fs_type != "xfs" or os.path.realpath(path) != path:
                    return None
                target = _QuotaTarget(path, mount, filesystem, os.stat(path).st_ino)
                registered = next(
                    (
                        owner
                        for owner in owners
                        if owner.filesystem == filesystem and owner.path == path
                    ),
                    None,
                )
                owner, _error = self._find_owner(
                    owners, target, registered.volume_id if registered else ""
                )
                if owner is None or self._read_project_identity(path) != (owner.project_id, True):
                    return None
                state = self._project_quota_state(owner.project_id, mount.mountpoint)
                if state:
                    used, soft, hard = state
                    return {"used_bytes": used, "soft_limit_bytes": soft, "hard_limit_bytes": hard}
        except (OSError, ValueError):
            return None
        return None


def _read_project_inode(path: Path) -> int | None:
    """Get a sibling root project ID without spawning a process per legacy volume."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            # Linux FS_IOC_FSGETXATTR: five u32 fields plus 8 bytes of padding.
            attributes = fcntl.ioctl(fd, 0x801C581F, bytes(28))
            return int.from_bytes(attributes[12:16], byteorder=sys.byteorder)
        finally:
            os.close(fd)
    except OSError:
        return None


_CAP_SYS_ADMIN_BIT = 21


def _has_effective_cap_sys_admin() -> bool:
    """Read the effective capability set without changing process state."""
    try:
        with open("/proc/self/status", encoding="utf-8") as status:
            for line in status:
                if line.startswith("CapEff:"):
                    return bool(int(line.split()[1], 16) & (1 << _CAP_SYS_ADMIN_BIT))
    except (OSError, ValueError, IndexError):
        return False
    return False


def _existing_ancestor(path: str) -> str | None:
    """Return the nearest existing ancestor without creating anything."""
    current = os.path.abspath(path)
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            return None
        current = parent
    return current


def _mount_record(path: str) -> _MountRecord | None:
    """Return the containing mount's device, type and options (read-only)."""
    try:
        target = os.path.realpath(path)
        record: _MountRecord | None = None
        with open("/proc/self/mounts", encoding="utf-8") as mounts:
            for line in mounts:
                fields = line.split()
                if len(fields) < 4:
                    continue
                mountpoint = os.path.realpath(_unescape_mount(fields[1]))
                if target != mountpoint and not target.startswith(mountpoint.rstrip("/") + "/"):
                    continue
                if record is None or len(mountpoint) >= len(record.mountpoint):
                    record = _MountRecord(
                        mountpoint=mountpoint,
                        device=fields[0],
                        fs_type=fields[2],
                        options=frozenset(fields[3].split(",")),
                    )
        return record
    except OSError:
        return None


def _unescape_mount(value: str) -> str:
    """Decode the octal escapes used by /proc/self/mounts."""
    return (
        value.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def _parse_quota_value(value: str) -> int | None:
    """Parse a quota value from xfs_quota output."""
    if value.lower() in ("none", "0", "-"):
        return 0
    try:
        return int(value)
    except ValueError:
        return None


# Singleton
xfs_quota_service = XfsQuotaService()
