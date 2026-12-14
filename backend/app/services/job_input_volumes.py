# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Read-only batch-job input volume mounts: bounds and frozen-snapshot parsing.

A job keeps exactly one read/write output volume at ``/work``. Extra input
volumes mount read-only at ``/{mount_path}`` where ``mount_path`` is exactly
``inputs/<slug>`` (one slug segment: lowercase alphanumerics, ``-`` and ``_``,
starting alphanumeric), at most :data:`MAX_INPUT_VOLUMES` per job. Paths and
volume ids must be unique within a submission, and the output volume may
never also be listed as an input.
"""

from __future__ import annotations

import re
import uuid
from typing import Any

MAX_INPUT_VOLUMES = 4
INPUT_MOUNT_PATH_RE = re.compile(r"inputs/[a-z0-9][a-z0-9_-]*\Z")


def input_mount_target(mount_path: str) -> str:
    """Container target for a validated relative mount path."""
    return "/" + mount_path


def parse_input_volumes(
    raw: Any,
    *,
    output_volume_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """Normalize request/snapshot entries to ``[{volume_id, mount_path}]``.

    Accepts pydantic entries, plain dicts (frozen snapshots), or objects with
    ``volume_id``/``mount_path`` attributes. Raises ``ValueError`` for any
    malformed entry: too many mounts, a non-matching or duplicate mount
    path, a duplicate volume, or the output volume listed as an input.
    """
    if raw is None:
        return []
    if not isinstance(raw, (list, tuple)):
        raise ValueError("input_volumes must be a list")
    if len(raw) > MAX_INPUT_VOLUMES:
        raise ValueError("too many input volumes")
    parsed: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    seen_volumes: set[uuid.UUID] = set()
    for entry in raw:
        if isinstance(entry, dict):
            volume_id = entry.get("volume_id")
            mount_path = entry.get("mount_path")
        else:
            volume_id = getattr(entry, "volume_id", None)
            mount_path = getattr(entry, "mount_path", None)
        if isinstance(volume_id, str):
            try:
                volume_id = uuid.UUID(volume_id)
            except ValueError:
                raise ValueError("invalid input volume id") from None
        if not isinstance(volume_id, uuid.UUID):
            raise ValueError("invalid input volume id")
        if not isinstance(mount_path, str) or not INPUT_MOUNT_PATH_RE.fullmatch(mount_path):
            raise ValueError("invalid input mount path")
        if mount_path in seen_paths:
            raise ValueError("duplicate input mount path")
        if volume_id in seen_volumes:
            raise ValueError("duplicate input volume")
        if output_volume_id is not None and volume_id == output_volume_id:
            raise ValueError("output volume cannot be an input volume")
        seen_paths.add(mount_path)
        seen_volumes.add(volume_id)
        parsed.append({"volume_id": volume_id, "mount_path": mount_path})
    return parsed


def frozen_input_volumes(
    raw: Any,
    *,
    output_volume_id: uuid.UUID | None = None,
) -> list[dict[str, Any]]:
    """Parse a frozen snapshot, returning ``[]`` for legacy/malformed rows.

    Admission revalidates every entry against the live volumes under its
    lock, so a malformed frozen row must fail there rather than silently
    mount nothing; callers that need the failure use
    :func:`parse_input_volumes` directly.
    """
    try:
        return parse_input_volumes(raw, output_volume_id=output_volume_id)
    except ValueError:
        return []
