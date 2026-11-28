# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Opt-in real XFS project quota over-cap write gate.

Enable this test only on a dedicated target storage directory:

    NUKELAB_XFS_PRJQUOTA_TEST_PATH=/path/on/xfs-with-prjquota \
        ./nukelabctl test backend tests/services/test_xfs_quota_prjquota_runtime.py -q

The path must be a writable directory on an XFS filesystem mounted with
``prjquota`` (or ``pquota``), and the test process needs ``xfsprogs`` plus
CAP_SYS_ADMIN/root. Without the variable the test skips so the default suite
does not depend on host storage configuration.

The test records the configured and observed hard limit, proves a bounded write
below the cap succeeds, proves a bounded write just over the cap fails, and
removes the project and fixture directory afterwards.
"""

from __future__ import annotations

import errno
import os
import shutil
import uuid
from pathlib import Path

import pytest

from app.config import settings
from app.services.xfs_quota_service import XfsQuotaService

TARGET_ENV = "NUKELAB_XFS_PRJQUOTA_TEST_PATH"
CAP_BYTES = 8 * 1024**2
BELOW_CAP_BYTES = 512 * 1024
OVER_CAP_ATTEMPTS = 16


def _target_path() -> Path:
    raw = os.environ.get(TARGET_ENV)
    if not raw:
        pytest.skip(f"set {TARGET_ENV} to a dedicated XFS prjquota test directory")
    target = Path(raw)
    if not target.is_dir():
        pytest.skip(f"{TARGET_ENV} is not an existing directory: {target}")
    return target


def test_project_quota_blocks_writes_above_cap_and_allows_writes_below(
    monkeypatch,
):
    target = _target_path()
    marker = uuid.uuid4().hex
    volume_name = f"nukelab-quota-{marker}"
    volume_path = target / volume_name / "_data"
    projects_file = target / f".nukelab-projects-{marker}"

    service = XfsQuotaService()
    service.enabled = True
    service.projects_file = str(projects_file)
    # Keep the deterministic name-derived ID local to this fixture.
    service.project_id_start = 1_000_000 + (uuid.uuid4().int % 100_000)
    monkeypatch.setattr(settings, "volume_storage_path", str(target))
    monkeypatch.setattr(service, "_get_volume_path", lambda _name: str(volume_path))
    monkeypatch.setattr(service, "_xfs_quota_available", lambda: True)

    try:
        assert service.set_quota(volume_name, CAP_BYTES) is True, (
            f"could not install an XFS project quota on {target}; verify xfsprogs, "
            "prjquota/pquota mount options, and CAP_SYS_ADMIN"
        )

        proof = service.probe_volume_quota(volume_name, expected_limit_bytes=CAP_BYTES)
        assert proof.enforced is True, f"quota proof failed: {proof.reason}"
        observed = service.get_quota_usage(volume_name)
        assert observed is not None, "could not read the installed project quota"
        assert observed["hard_limit_bytes"] == CAP_BYTES, (
            f"configured {CAP_BYTES} bytes but observed {observed['hard_limit_bytes']}"
        )

        volume_path.mkdir(parents=True, exist_ok=True)
        below = volume_path / "below-cap.bin"
        with below.open("wb") as handle:
            handle.write(b"x" * BELOW_CAP_BYTES)
            handle.flush()
            os.fsync(handle.fileno())
        assert below.stat().st_size == BELOW_CAP_BYTES

        over = volume_path / "over-cap.bin"
        failure: OSError | None = None
        try:
            with over.open("wb") as handle:
                chunk = b"x" * (1024 * 1024)
                for _ in range(OVER_CAP_ATTEMPTS):
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as error:
            failure = error
        assert failure is not None, (
            f"writing {OVER_CAP_ATTEMPTS} MiB into an {CAP_BYTES}-byte project cap succeeded"
        )
        assert failure.errno in (errno.EDQUOT, errno.ENOSPC), (
            f"expected EDQUOT/ENOSPC, observed errno={failure.errno} ({failure})"
        )

        observed_after = service.get_quota_usage(volume_name)
        assert observed_after is not None
        assert observed_after["used_bytes"] <= CAP_BYTES, (
            f"project usage {observed_after['used_bytes']} exceeded cap {CAP_BYTES}"
        )
    finally:
        service.remove_quota(volume_name)
        shutil.rmtree(volume_path.parent, ignore_errors=True)
        projects_file.unlink(missing_ok=True)
