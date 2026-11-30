# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Opt-in kernel XFS test on a dedicated mount with project quota enforcement."""

import errno
import os
import shutil
import uuid
from pathlib import Path

import pytest

from app.config import settings
from app.services.xfs_quota_service import VOLUME_ID_LABEL, XfsQuotaService

_MIB = 1024**2


def _dedicated_mount() -> Path:
    raw = os.environ.get("NUKELAB_XFS_PRJQUOTA_TEST_PATH")
    if not raw:
        pytest.skip("set NUKELAB_XFS_PRJQUOTA_TEST_PATH to a disposable XFS prjquota mount")
    path = Path(raw)
    if not path.is_dir():
        pytest.fail(f"XFS test mount does not exist: {path}")
    return path


def _write(path: Path, length_mib: int):
    with path.open("wb") as handle:
        for _ in range(length_mib):
            handle.write(b"x" * _MIB)
        handle.flush()
        os.fsync(handle.fileno())


def _prove_cap(path: Path, hard_limit: int):
    below = path / "below-cap"
    _write(below, 1)
    assert below.stat().st_size == _MIB
    with pytest.raises(OSError) as failure:
        _write(path / "above-cap", hard_limit // _MIB + 1)
    assert failure.value.errno in (errno.EDQUOT, errno.ENOSPC)
    below.unlink()
    (path / "above-cap").unlink()


def test_colliding_project_candidates_enforce_independent_caps(monkeypatch):
    mount = _dedicated_mount()
    storage = mount / f"nukelab-quota-{uuid.uuid4().hex}"
    storage.mkdir()
    monkeypatch.setattr(settings, "xfs_quota_enabled", True)
    monkeypatch.setattr(settings, "volume_storage_path", str(storage))
    monkeypatch.setattr(settings, "xfs_projects_file", str(storage / "projects"))
    service = XfsQuotaService()
    monkeypatch.setattr(service, "_project_id", lambda _name: 805679)
    work = {}
    for name, cap in (("left", 8 * _MIB), ("right", 16 * _MIB)):
        path = storage / name / "_data"
        path.mkdir(parents=True)
        identifier = str(uuid.uuid4())
        work[name] = (
            path,
            identifier,
            cap,
            {
                "Name": name,
                "Driver": "local",
                "Mountpoint": str(path),
                "Labels": {
                    VOLUME_ID_LABEL: identifier,
                },
            },
        )

    def prove(name, expected):
        _path, identifier, _initial, daemon_volume = work[name]
        proof = service.probe_volume_quota(
            name, volume_id=identifier, daemon_volume=daemon_volume, expected_limit_bytes=expected
        )
        assert proof.enforced, proof.reason
        return proof.project_id

    try:
        for name, (path, identifier, cap, daemon_volume) in work.items():
            assert service.set_quota(name, cap, identifier, daemon_volume)
            _prove_cap(path, cap)
        assert prove("left", 8 * _MIB) != prove("right", 16 * _MIB)
        left_path, left_id, _cap, left_daemon = work["left"]
        assert service.set_quota("left", 4 * _MIB, left_id, left_daemon)
        _prove_cap(left_path, 4 * _MIB)
        shutil.rmtree(left_path.parent)
        assert service.remove_quota("left", left_id)

        right_path, _id, cap, _daemon = work["right"]
        prove("right", cap)
        _prove_cap(right_path, cap)
    finally:
        for name, (path, identifier, _cap, _daemon) in work.items():
            shutil.rmtree(path.parent, ignore_errors=True)
            service.remove_quota(name, identifier)
        shutil.rmtree(storage)
