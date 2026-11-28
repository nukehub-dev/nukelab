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

import hashlib
import os
import re
import shutil
import subprocess
from dataclasses import dataclass

from app.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_DEFAULT_STORAGE_PATH = "/var/lib/docker/volumes"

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
    deterministic project assignment, the project-inherit flag, and a positive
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
        """Run the read-only xfs_quota state query without changing anything."""
        try:
            result = subprocess.run(
                ["xfs_quota", "-x", "-c", "state", mountpoint],
                capture_output=True,
                text=True,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def probe_volume_quota(
        self, volume_name: str, *, expected_limit_bytes: int | None = None
    ) -> XfsVolumeQuotaProof:
        """Prove the exact volume path is governed by its own project hard limit.

        This is a read-only check. It verifies all of the links that make a
        declared cap real for the container mount at ``/work``:

        - the volume path exists on XFS with ``prjquota``/``pquota`` enabled;
        - the path is on the same backing filesystem as the configured storage
          path, when one is configured;
        - the deterministic project ID is assigned to the path and the
          project-inherit flag is set so new files count against it;
        - the project quota report has a positive hard byte limit, matching the
          declared volume cap when one is supplied.

        A failed proof never mutates XFS state. Callers that require kernel
        enforcement must refuse to start work without ``enforced=True``.
        """
        project_id = self._project_id(volume_name)
        if not self.enabled:
            return XfsVolumeQuotaProof(
                False, "xfs_quota_disabled", volume_name, project_id=project_id
            )

        volume_path = self._get_volume_path(volume_name)
        if not volume_path or not os.path.isdir(volume_path):
            return XfsVolumeQuotaProof(
                False,
                "volume_path_unavailable",
                volume_name,
                volume_path=volume_path,
                project_id=project_id,
            )

        if shutil.which("xfs_quota") is None:
            return XfsVolumeQuotaProof(
                False,
                "xfs_quota_missing",
                volume_name,
                volume_path=volume_path,
                project_id=project_id,
            )
        if shutil.which("xfs_io") is None:
            return XfsVolumeQuotaProof(
                False,
                "xfs_io_missing",
                volume_name,
                volume_path=volume_path,
                project_id=project_id,
            )
        if not self._is_xfs(volume_path):
            return XfsVolumeQuotaProof(
                False,
                "storage_not_xfs",
                volume_name,
                volume_path=volume_path,
                project_id=project_id,
            )

        mount = _mount_record(volume_path)
        if mount is None or mount.fs_type != "xfs":
            return XfsVolumeQuotaProof(
                False,
                "storage_not_xfs",
                volume_name,
                volume_path=volume_path,
                project_id=project_id,
            )

        expected_mount = self._expected_mount_record()
        if expected_mount is None:
            return XfsVolumeQuotaProof(
                False,
                "storage_path_unavailable",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
            )
        if mount.device != expected_mount.device:
            # The selected volume is not on the operator's expected backing
            # filesystem, so a quota observed there proves the wrong target.
            return XfsVolumeQuotaProof(
                False,
                "storage_backing_mismatch",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
            )
        if not {"prjquota", "pquota"} & expected_mount.options:
            return XfsVolumeQuotaProof(
                False,
                "project_quota_not_enabled",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
            )
        if not _has_effective_cap_sys_admin():
            return XfsVolumeQuotaProof(
                False,
                "cap_sys_admin_missing",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
            )
        if not self._xfs_quota_can_query(mount.mountpoint):
            return XfsVolumeQuotaProof(
                False,
                "xfs_quota_unusable",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
            )
        if not self._project_entry_matches(project_id, volume_path):
            return XfsVolumeQuotaProof(
                False,
                "project_assignment_mismatch",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
            )

        identity = self._read_project_identity(volume_path)
        if identity is None:
            return XfsVolumeQuotaProof(
                False,
                "project_assignment_unreadable",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
            )
        observed_project_id, inherits_project = identity
        if observed_project_id != project_id:
            return XfsVolumeQuotaProof(
                False,
                "project_assignment_mismatch",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
                inherits_project=inherits_project,
            )
        if not inherits_project:
            return XfsVolumeQuotaProof(
                False,
                "project_inheritance_missing",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
            )

        usage = self._read_project_quota(project_id, mount.mountpoint)
        if usage is None:
            return XfsVolumeQuotaProof(
                False,
                "quota_report_unavailable",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
                inherits_project=True,
            )
        used_bytes, hard_limit_bytes = usage
        if hard_limit_bytes <= 0:
            return XfsVolumeQuotaProof(
                False,
                "quota_hard_limit_missing",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
                inherits_project=True,
                hard_limit_bytes=hard_limit_bytes,
                used_bytes=used_bytes,
            )
        if expected_limit_bytes is not None and hard_limit_bytes != expected_limit_bytes:
            return XfsVolumeQuotaProof(
                False,
                "quota_limit_mismatch",
                volume_name,
                volume_path=volume_path,
                mountpoint=mount.mountpoint,
                device=mount.device,
                project_id=project_id,
                inherits_project=True,
                hard_limit_bytes=hard_limit_bytes,
                used_bytes=used_bytes,
            )

        return XfsVolumeQuotaProof(
            True,
            "enforced",
            volume_name,
            volume_path=volume_path,
            mountpoint=mount.mountpoint,
            device=mount.device,
            project_id=project_id,
            inherits_project=True,
            hard_limit_bytes=hard_limit_bytes,
            used_bytes=used_bytes,
        )

    def _expected_mount_record(self) -> _MountRecord | None:
        """Resolve the operator's expected backing filesystem, if configured."""
        configured = settings.volume_storage_path
        if not configured:
            return None
        if not os.path.isdir(configured):
            return None
        return _mount_record(configured)

    def _project_entry_matches(self, project_id: int, volume_path: str) -> bool:
        """Return whether the custom projects file maps the ID to this path."""
        expected = f"{project_id}:{volume_path}"
        try:
            with open(self.projects_file, encoding="utf-8") as projects:
                return any(line.strip() == expected for line in projects)
        except OSError:
            return False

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
        """Return (used bytes, hard limit bytes) for one project, read-only."""
        try:
            result = self._run_xfs_quota(
                f"report -p -b -N -L {project_id} -U {project_id}",
                mountpoint=mountpoint,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) < 4:
                continue
            raw_id = parts[0].lstrip("#")
            if raw_id.isdigit() and int(raw_id) != project_id:
                continue
            used = _parse_quota_value(parts[1])
            hard = _parse_quota_value(parts[3])
            if used is None or hard is None:
                continue
            return used, hard
        return None

    def _get_volume_path(self, volume_name: str) -> str | None:
        """Resolve the host filesystem path for a named volume."""
        candidates = []

        if settings.volume_storage_path:
            candidates.append(os.path.join(settings.volume_storage_path, volume_name, "_data"))

        candidates.append(f"/var/lib/docker/volumes/{volume_name}/_data")
        candidates.append(f"/var/lib/containers/storage/volumes/{volume_name}/_data")
        candidates.append(
            f"{os.path.expanduser('~')}/.local/share/containers/storage/volumes/{volume_name}/_data"
        )

        for path in candidates:
            if os.path.exists(os.path.dirname(path)):
                return path

        return candidates[0] if candidates else None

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
        """Deterministically generate a unique project ID for a volume.

        Uses MD5 (not Python's randomized hash()) so IDs are stable
        across process restarts.
        """
        h = int(hashlib.md5(volume_name.encode("utf-8"), usedforsecurity=False).hexdigest(), 16)
        return self.project_id_start + (h % 1_000_000)

    def _write_project_entry(self, project_id: int, volume_path: str) -> bool:
        """Append or update the project definition in the custom projects file.

        Returns False if the file cannot be written.
        """
        projects_file = self.projects_file

        parent = os.path.dirname(projects_file)
        if parent and not os.path.exists(parent):
            try:
                os.makedirs(parent, exist_ok=True)
            except OSError:
                logger.error("Cannot create directory %s for XFS project files", parent)
                return False

        if os.path.exists(projects_file) and not os.access(projects_file, os.W_OK):
            logger.error("XFS project file %s is not writable", projects_file)
            return False
        if parent and not os.access(parent, os.W_OK):
            logger.error("XFS project directory %s is not writable", parent)
            return False

        _update_line(projects_file, f"{project_id}:{volume_path}")
        return True

    def _remove_project_entry(self, project_id: int) -> None:
        """Remove a project definition from the custom projects file."""
        _remove_line(self.projects_file, f"{project_id}:")

    def _run_xfs_quota(self, *commands: str, mountpoint: str) -> subprocess.CompletedProcess:
        """Run xfs_quota with -D pointing to our custom projects file."""
        cmd = [
            "xfs_quota",
            "-x",
            "-D",
            self.projects_file,
            "-c",
            " ".join(commands),
            mountpoint,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=30)

    def set_quota(self, volume_name: str, bytes_limit: int) -> bool:
        """Apply an XFS project quota hard limit to a volume directory.

        Returns True if quota was set, False if XFS is unavailable or failed.
        Logs errors but never raises — callers should check the return value.
        """
        if not self.enabled:
            return False
        if not self._xfs_quota_available():
            return False

        volume_path = self._get_volume_path(volume_name)
        if not volume_path:
            logger.warning("Cannot resolve host path for volume %s", volume_name)
            return False

        try:
            os.makedirs(volume_path, exist_ok=True)
        except OSError as e:
            logger.error("Cannot create volume directory %s: %s", volume_path, e)
            return False

        project_id = self._project_id(volume_name)
        mountpoint = self._find_mountpoint(volume_path)

        if not self._write_project_entry(project_id, volume_path):
            logger.error("Cannot write XFS project files for %s", volume_name)
            return False

        # Set project inheritance flag on the directory
        try:
            subprocess.run(
                ["xfs_io", "-c", "chattr +P", volume_path],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except Exception as e:
            logger.warning("xfs_io chattr +P failed for %s: %s", volume_name, e)

        # Initialize the project in xfs_quota (numeric ID + path)
        result = self._run_xfs_quota(
            f"project -s -p {volume_path} {project_id}",
            mountpoint=mountpoint,
        )
        if result.returncode != 0:
            logger.error(
                "xfs_quota project setup failed for %s (mount=%s): %s",
                volume_name,
                mountpoint,
                result.stderr.strip(),
            )
            return False

        # Set hard byte limit
        result = self._run_xfs_quota(
            f"limit -p bhard={bytes_limit} {project_id}",
            mountpoint=mountpoint,
        )
        if result.returncode != 0:
            logger.error(
                "xfs_quota limit failed for %s (mount=%s): %s",
                volume_name,
                mountpoint,
                result.stderr.strip(),
            )
            return False

        logger.info(
            "XFS quota set: volume=%s project=%s mount=%s limit=%s bytes",
            volume_name,
            project_id,
            mountpoint,
            bytes_limit,
        )
        return True

    def remove_quota(self, volume_name: str) -> bool:
        """Remove the XFS project quota for a volume."""
        if not self.enabled:
            return False
        if not self._xfs_quota_available():
            return False

        volume_path = self._get_volume_path(volume_name)
        if not volume_path:
            return False

        project_id = self._project_id(volume_name)
        mountpoint = self._find_mountpoint(volume_path)

        result = self._run_xfs_quota(
            f"limit -p bhard=0 {project_id}",
            mountpoint=mountpoint,
        )
        if result.returncode != 0:
            logger.warning(
                "xfs_quota clear failed for %s: %s",
                volume_name,
                result.stderr.strip(),
            )

        self._remove_project_entry(project_id)
        logger.info("XFS quota removed: volume=%s", volume_name)
        return True

    def update_quota(self, volume_name: str, bytes_limit: int) -> bool:
        """Update an existing XFS project quota limit."""
        return self.set_quota(volume_name, bytes_limit)

    def get_quota_usage(self, volume_name: str) -> dict | None:
        """Return current usage and limit for a volume's project quota."""
        if not self.enabled or not self._xfs_quota_available():
            return None

        volume_path = self._get_volume_path(volume_name)
        if not volume_path:
            return None

        project_id = self._project_id(volume_name)
        mountpoint = self._find_mountpoint(volume_path)

        result = self._run_xfs_quota(
            f"report -p -b -N -L {project_id} -U {project_id}",
            mountpoint=mountpoint,
        )
        if result.returncode != 0:
            return None

        lines = result.stdout.strip().splitlines()
        for line in lines:
            parts = line.split()
            if len(parts) >= 4:
                try:
                    used = _parse_quota_value(parts[1])
                    soft = _parse_quota_value(parts[2])
                    hard = _parse_quota_value(parts[3])
                    if used is not None and hard is not None:
                        return {
                            "used_bytes": used,
                            "soft_limit_bytes": soft,
                            "hard_limit_bytes": hard,
                        }
                except ValueError:
                    continue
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


def _update_line(filepath: str, line_prefix: str) -> None:
    """Upsert a line in a text file (matched by prefix before ':')."""
    key = line_prefix.split(":", 1)[0]
    lines = []
    found = False

    if os.path.exists(filepath):
        with open(filepath) as f:
            for line in f:
                stripped = line.strip()
                if stripped.startswith(key + ":"):
                    lines.append(line_prefix + "\n")
                    found = True
                else:
                    lines.append(line)

    if not found:
        lines.append(line_prefix + "\n")

    with open(filepath, "w") as f:
        f.writelines(lines)


def _remove_line(filepath: str, prefix: str) -> None:
    """Remove lines starting with the given prefix from a text file."""
    if not os.path.exists(filepath):
        return

    with open(filepath) as f:
        lines = f.readlines()

    with open(filepath, "w") as f:
        for line in lines:
            if not line.strip().startswith(prefix):
                f.write(line)


# Singleton
xfs_quota_service = XfsQuotaService()
