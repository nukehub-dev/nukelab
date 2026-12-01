# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Project ownership tests with real file locking and a fake quota driver."""

import multiprocessing
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import settings
from app.services import xfs_quota_service as xfs
from app.services.xfs_quota_service import VOLUME_ID_LABEL, XfsQuotaService

_LIMIT = 8 * 1024**2


class FakeQuotaKernel:
    def __init__(self, service, monkeypatch):
        self.projects = {}
        self.limits = {}
        self.fail = None
        self.commands = []
        monkeypatch.setattr(service, "_project_quota_state", self.read)
        monkeypatch.setattr(service, "_read_project_identity", self.identity)
        monkeypatch.setattr(service, "_run_xfs_quota", self.run)

    def identity(self, path):
        return self.projects.get(path, (0, False))

    def read(self, project, _mount):
        return (0, 0, self.limits[project]) if project in self.limits else ()

    def run(self, command, *, mountpoint, project_file=None):
        self.commands.append(command)
        if self.fail and command.startswith(self.fail):
            return subprocess.CompletedProcess([], 1, "", "quota operation failed")
        if command.startswith("project "):
            number, path = Path(project_file).read_text().strip().split(":", 1)
            self.projects[path] = (int(number), True)
        else:
            _action, _projects, limit, project = command.split()
            self.limits[int(project)] = int(limit.removeprefix("bhard="))
        return subprocess.CompletedProcess([], 0, "", "")


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "xfs_quota_enabled", True)
    monkeypatch.setattr(settings, "volume_storage_path", str(tmp_path))
    monkeypatch.setattr(settings, "xfs_projects_file", str(tmp_path / "projects"))
    monkeypatch.setattr(settings, "xfs_project_id_start", 10000)
    service = XfsQuotaService()
    monkeypatch.setattr(service, "_xfs_quota_available", lambda: True)
    monkeypatch.setattr(service, "_xfs_quota_can_query", lambda _mount: True)
    monkeypatch.setattr(service, "_project_id", lambda _name: 10000)
    monkeypatch.setattr(xfs.shutil, "which", lambda tool: tool)
    monkeypatch.setattr(xfs, "_has_effective_cap_sys_admin", lambda: True)
    monkeypatch.setattr(xfs, "_read_project_inode", lambda _path: 0)
    monkeypatch.setattr(
        xfs,
        "_mount_record",
        lambda _path: xfs._MountRecord(
            str(tmp_path), "/dev/fixture", "xfs", frozenset({"prjquota"})
        ),
    )
    return service, FakeQuotaKernel(service, monkeypatch), tmp_path


def create(root, name, identifier, **overrides):
    path = root / name / "_data"
    path.mkdir(parents=True)
    return {
        "Name": name,
        "Driver": "local",
        "Mountpoint": str(path),
        "Options": None,
        "Labels": {VOLUME_ID_LABEL: identifier},
        **overrides,
    }


def set_and_prove(service, volume, identifier, cap=_LIMIT):
    assert service.set_quota(volume["Name"], cap, identifier, volume)
    return service.probe_volume_quota(
        volume["Name"], volume_id=identifier, daemon_volume=volume, expected_limit_bytes=cap
    )


def test_collision_resize_and_remove_are_bound_to_registered_owner(fixture):
    service, kernel, path = fixture
    left = create(path, "left", "left-id")
    right = create(path, "right", "right-id")
    proof_left = set_and_prove(service, left, "left-id")
    proof_right = set_and_prove(service, right, "right-id", 2 * _LIMIT)
    assert proof_left.enforced and proof_right.enforced
    assert (proof_left.project_id, proof_right.project_id) == (10000, 10001)

    assert not service.set_quota("left", 0, "stale-id", left)
    assert not service.remove_quota("left", "left-id")
    assert service.set_quota("left", _LIMIT // 2, "left-id", left)
    Path(left["Mountpoint"]).rmdir()
    assert not service.remove_quota("left", "right-id")
    assert kernel.limits == {10000: _LIMIT // 2, 10001: 2 * _LIMIT}

    kernel.fail = "limit"
    assert not service.remove_quota("left", "left-id")
    assert [owner.project_id for owner in service._read_owners()] == [10000, 10001]
    kernel.fail = None
    assert service.remove_quota("left", "left-id")
    assert kernel.limits == {10000: 0, 10001: 2 * _LIMIT}
    assert [owner.project_id for owner in service._read_owners()] == [10001]


@pytest.mark.parametrize("failure", ["write", "project", "limit", "after_limit"])
def test_setup_retries_resume_same_ownership_after_partial_mutation(fixture, monkeypatch, failure):
    service, kernel, path = fixture
    volume = create(path, "fixture", "fixture-id")
    with monkeypatch.context() as failed_setup:
        if failure == "write":

            def fail_write(_owners):
                raise OSError("simulated interrupted inventory write")

            failed_setup.setattr(service, "_write_owners", fail_write)
        elif failure == "after_limit":

            def fail_readback(*args, **kwargs):
                assert kernel.run(*args, **kwargs).returncode == 0
                raise OSError("simulated lost native response")

            failed_setup.setattr(
                service,
                "_set_hard_limit",
                lambda n, m, b: fail_readback(f"limit -p bhard={b} {n}", mountpoint=m),
            )
        else:
            kernel.fail = failure
        assert not service.set_quota("fixture", _LIMIT, "fixture-id", volume)
    owners = service._read_owners()
    assert len(owners) == int(failure != "write")
    if failure == "write":
        assert kernel.commands == []
    kernel.fail = None
    assert set_and_prove(service, volume, "fixture-id").project_id == 10000
    assert len(service._read_owners()) == 1


def _allocate_in_child(path, gate, result, volume, identifier):
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(settings, "xfs_quota_enabled", True)
        monkeypatch.setattr(settings, "xfs_project_id_start", 10000)
        monkeypatch.setattr(settings, "xfs_projects_file", str(path / "projects"))
        monkeypatch.setattr(settings, "volume_storage_path", str(path))
        service = XfsQuotaService()
        mount = xfs._MountRecord(str(path), "/dev/test", "xfs", frozenset({"prjquota"}))
        monkeypatch.setattr(xfs, "_mount_record", lambda _path: mount)
        monkeypatch.setattr(service, "_xfs_quota_available", lambda: True)
        monkeypatch.setattr(service, "_xfs_quota_can_query", lambda _mount: True)
        monkeypatch.setattr(service, "_project_id", lambda _name: 10000)
        FakeQuotaKernel(service, monkeypatch)
        gate.wait(timeout=10)
        result.put(service.set_quota(volume["Name"], _LIMIT, identifier, volume))


def test_two_processes_allocate_distinct_projects_on_same_filesystem(fixture):
    service, _kernel, path = fixture
    volumes = [create(path, f"fixture-{i}", f"id-{i}") for i in range(2)]
    context = multiprocessing.get_context("spawn")
    gate, result = context.Barrier(2), context.Queue()
    workers = [
        context.Process(target=_allocate_in_child, args=(path, gate, result, volume, f"id-{i}"))
        for i, volume in enumerate(volumes)
    ]
    for worker in workers:
        worker.start()
    try:
        assert [result.get(timeout=15) for _ in workers] == [True, True]
        assert sorted(owner.project_id for owner in service._read_owners()) == [10000, 10001]
    finally:
        for worker in workers:
            worker.join(timeout=10)
            if worker.is_alive():
                worker.kill()
                worker.join()
        result.close()


def test_legacy_owner_is_preserved_only_when_exclusive(fixture, monkeypatch):
    service, kernel, path = fixture
    left = create(path, "left", "left-id", Labels={})
    right = create(path, "right", "right-id", Labels={})
    Path(service.projects_file).write_text(f"12124:{left['Mountpoint']}\n")
    kernel.projects[left["Mountpoint"]] = (12124, True)
    kernel.projects[right["Mountpoint"]] = (12124, True)
    kernel.limits[12124] = _LIMIT
    monkeypatch.setattr(xfs, "_read_project_inode", lambda path: kernel.identity(str(path))[0])

    proof = service.probe_volume_quota("left", volume_id="left-id", daemon_volume=left)
    assert not proof.enforced and proof.reason == "project_ownership_conflict"
    assert not service.set_quota("left", 2 * _LIMIT, "left-id", left)
    assert not service.set_quota("right", 2 * _LIMIT, "right-id", right)
    assert kernel.commands == []
    assert service._read_owners() == []

    kernel.projects[right["Mountpoint"]] = (0, False)
    proof = service.probe_volume_quota("left", volume_id="left-id", daemon_volume=left)
    assert proof.enforced and proof.project_id == 12124
    assert service._read_owners() == []
    assert set_and_prove(service, left, "left-id", 2 * _LIMIT).project_id == 12124
    assert len(service._read_owners()) == 1
    assert Path(service.projects_file).read_text() == f"12124:{left['Mountpoint']}\n"


@pytest.mark.asyncio
async def test_deleted_legacy_quota_is_removed_only_after_ownership_proof(fixture, monkeypatch):
    service, kernel, root = fixture
    volume = create(root, "legacy", "legacy-id", Labels={})
    sibling = create(root, "sibling", "sibling-id", Labels={})
    legacy_path = Path(service.projects_file)
    sibling_mapping = f"12125:{sibling['Mountpoint']}\n"
    legacy_path.write_text(f"# legacy\n12124:{volume['Mountpoint']}\n{sibling_mapping}")
    kernel.projects[volume["Mountpoint"]] = (12124, True)
    kernel.projects[sibling["Mountpoint"]] = (12124, True)
    kernel.limits.update({12124: _LIMIT, 12125: 2 * _LIMIT})
    monkeypatch.setattr(xfs, "_read_project_inode", lambda path: kernel.identity(str(path))[0])
    driver = SimpleNamespace(get_volume=AsyncMock(return_value=volume))

    await service.remember_volume_quota(driver, "legacy", "legacy-id")
    assert service._read_owners() == []

    kernel.projects[sibling["Mountpoint"]] = (12125, True)
    await service.remember_volume_quota(driver, "legacy", "legacy-id")
    assert [owner.project_id for owner in service._read_owners()] == [12124]
    assert not await service.remove_volume_quota("legacy", "legacy-id")

    Path(volume["Mountpoint"]).rmdir()
    assert await service.remove_volume_quota("legacy", "legacy-id")
    assert kernel.limits == {12124: 0, 12125: 2 * _LIMIT}
    assert legacy_path.read_text() == f"# legacy\n{sibling_mapping}"
    assert service._read_owners() == []


@pytest.mark.parametrize(
    "overrides",
    [{"Mountpoint": "/unverified/_data"}, {"Options": {"device": "/other"}}, {"Driver": "nfs"}],
)
def test_unverified_daemon_volume_never_mutates_or_passes_proof(fixture, overrides):
    service, kernel, path = fixture
    volume = create(path, "fixture", "fixture-id", **overrides)
    assert not service.set_quota("fixture", _LIMIT, "fixture-id", volume)
    proof = service.probe_volume_quota("fixture", volume_id="fixture-id", daemon_volume=volume)
    assert proof.reason == "volume_mount_unverified"
    assert kernel.commands == []


def test_mount_with_replaced_inode_refuses_stale_mutation(fixture):
    service, kernel, path = fixture
    volume = create(path, "fixture", "fixture-id")
    set_and_prove(service, volume, "fixture-id")
    target = Path(volume["Mountpoint"])
    target.rename(target.with_name("retained"))
    target.mkdir()
    assert not service.set_quota("fixture", 2 * _LIMIT, "fixture-id", volume)
    assert kernel.limits[10000] == _LIMIT


def test_unrepresentable_cap_preserves_prior_quota(fixture):
    service, kernel, path = fixture
    volume = create(path, "fixture", "fixture-id")
    set_and_prove(service, volume, "fixture-id")
    assert not service.set_quota("fixture", _LIMIT + 1, "fixture-id", volume)
    assert kernel.limits == {10000: _LIMIT}
