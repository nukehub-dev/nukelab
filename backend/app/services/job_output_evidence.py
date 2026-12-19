# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Declared batch-job output paths and terminal evidence collection.

Declared outputs are volume-relative paths (the job's ``/work`` directory):
callers declare e.g. ``results/out.json`` and the file is inspected under the
job volume's ``_data`` root. Validation is strict and shared by the submit
schema and the service layer; evidence collection only stats regular files
inside the volume and never reads file contents.
"""

import os
import re
from pathlib import Path

from app.config import settings

MAX_DECLARED_OUTPUTS = 50
MAX_DECLARED_OUTPUT_PATH_BYTES = 1024

_DRIVE_RE = re.compile(r"^[A-Za-z]:")


def validate_declared_outputs(value) -> list[str]:
    """Validate and normalize declared output paths, preserving order.

    Raises ``ValueError`` with a stable message for any unsafe or oversized
    entry. Duplicate paths are collapsed to their first occurrence.
    """
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("outputs must be a list of relative paths")
    if len(value) > MAX_DECLARED_OUTPUTS:
        raise ValueError(f"outputs exceeds the maximum of {MAX_DECLARED_OUTPUTS} entries")
    normalized: list[str] = []
    seen: set[str] = set()
    for entry in value:
        if not isinstance(entry, str) or not entry or entry != entry.strip():
            raise ValueError("each declared output must be a non-empty relative path")
        if "\\" in entry or "\x00" in entry or _DRIVE_RE.match(entry):
            raise ValueError("declared outputs must use relative POSIX paths")
        if entry.startswith("/") or entry.endswith("/"):
            raise ValueError("declared outputs must be relative file paths under /work")
        try:
            encoded = entry.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError("declared outputs must be valid UTF-8 paths") from exc
        if len(encoded) > MAX_DECLARED_OUTPUT_PATH_BYTES:
            raise ValueError("declared output path is too long")
        if any(ord(char) < 32 or ord(char) == 127 for char in entry):
            raise ValueError("declared output paths must not contain control characters")
        parts = entry.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise ValueError("declared outputs must not contain empty, '.' or '..' components")
        if entry not in seen:
            seen.add(entry)
            normalized.append(entry)
    return normalized


def volume_storage_root() -> Path:
    """Resolve the daemon volume root the way the volume file API does."""
    configured = os.environ.get("VOLUME_STORAGE_PATH") or settings.volume_storage_path
    return Path(configured) if configured else Path("/var/lib/docker/volumes")


def volume_base_path(volume_name: str, *, storage_root: Path | str | None = None) -> Path:
    root = Path(storage_root) if storage_root is not None else volume_storage_root()
    return root / volume_name / "_data"


def collect_output_evidence(
    volume_name: str | None,
    declared_outputs,
    *,
    storage_root: Path | str | None = None,
) -> list[dict]:
    """Stat each declared output inside the volume without reading contents.

    ``exists`` is true only for a regular file whose fully resolved path
    stays inside the volume ``_data`` root; anything missing, a directory,
    an escaping symlink, or an unreadable entry is reported as absent with
    ``size_bytes=None`` so no size is invented for it.
    """
    declared = list(declared_outputs or [])
    if volume_name is None:
        return [{"path": path, "exists": False, "size_bytes": None} for path in declared]
    base = volume_base_path(volume_name, storage_root=storage_root)
    try:
        base_resolved = base.resolve()
    except OSError:
        return [{"path": path, "exists": False, "size_bytes": None} for path in declared]
    evidence: list[dict] = []
    for path in declared:
        item = {"path": path, "exists": False, "size_bytes": None}
        # Declared paths were validated at submission, but re-check containment
        # after symlink resolution so a swapped symlink cannot leak a stat
        # from outside the volume.
        try:
            target = (base_resolved / path).resolve()
            target.relative_to(base_resolved)
            if target.is_file():
                item = {"path": path, "exists": True, "size_bytes": int(target.stat().st_size)}
        except (OSError, RuntimeError, ValueError):
            item = {"path": path, "exists": False, "size_bytes": None}
        evidence.append(item)
    return evidence


__all__ = [
    "MAX_DECLARED_OUTPUTS",
    "MAX_DECLARED_OUTPUT_PATH_BYTES",
    "collect_output_evidence",
    "validate_declared_outputs",
    "volume_base_path",
    "volume_storage_root",
]
