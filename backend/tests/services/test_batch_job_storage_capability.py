# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Kernel storage-limit capability: truthful probe and fail-closed pilot gates."""

import asyncio
import threading
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from app.config import settings
from app.models.batch_job import BatchJob
from app.schemas.batch_job import BatchJobSubmitRequest
from app.services import storage_capability_service as storage_module
from app.services import xfs_quota_service as xfs_module
from app.services.batch_job_admission_service import BatchJobAdmissionService
from app.services.batch_job_service import BatchJobService, JobError
from app.services.storage_capability_service import (
    SelectedVolumeStorageProof,
    StorageCapabilityService,
)
from app.services.xfs_quota_service import (
    XfsQuotaProbe,
    XfsQuotaService,
    XfsVolumeQuotaProof,
    _MountRecord,
    xfs_quota_service,
)
from tests.services.test_batch_job_admission import (
    _make_job,
    _make_resources,
    admission_driver,
)


def _probe(available: bool, reason: str = "storage_unavailable") -> XfsQuotaProbe:
    return XfsQuotaProbe(available=available, reason=reason, path="/data/volumes")


def _patch_probe(monkeypatch, probe: XfsQuotaProbe) -> None:
    monkeypatch.setattr(xfs_quota_service, "probe_configured_storage", lambda: probe)


def _selected_storage_proof(
    volume,
    plan,
    *,
    capacity_ok: bool = True,
    enforced: bool = True,
    stale_name: bool = False,
) -> SelectedVolumeStorageProof:
    plan_limit = StorageCapabilityService.plan_storage_bytes(plan)
    declared = volume.max_size_bytes
    usage = int(volume.size_bytes or 0)
    required = bool(settings.batch_jobs_require_storage_enforcement)
    return SelectedVolumeStorageProof(
        volume_id=volume.id,
        volume_name=f"{volume.name}-stale" if stale_name else volume.name,
        plan_limit_bytes=plan_limit,
        declared_limit_bytes=declared,
        known_usage_bytes=usage,
        capacity_bytes=max(usage, int(declared or 0)),
        capacity_ok=capacity_ok,
        required=required,
        enforced=enforced,
        reason_code=None if enforced else "storage_not_xfs",
        volume_updated_at=volume.updated_at,
    )


def _patch_selected_proof(
    monkeypatch,
    *,
    capacity_ok: bool = True,
    enforced: bool = True,
    stale_name: bool = False,
) -> None:
    monkeypatch.setattr(settings, "xfs_quota_enabled", enforced)

    async def probe(volume, *, plan_limit_bytes, driver):
        return _selected_storage_proof(
            volume,
            SimpleNamespace(disk_limit=str(plan_limit_bytes)),
            capacity_ok=capacity_ok,
            enforced=enforced,
            stale_name=stale_name,
        )

    monkeypatch.setattr(StorageCapabilityService, "probe_selected_volume_async", probe)


@pytest.fixture(autouse=True)
def pilot_settings(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_allowed_user_ids", "")
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)


def test_xfs_probe_success_is_read_only(monkeypatch, tmp_path):
    service = XfsQuotaService()
    monkeypatch.setattr(settings, "xfs_quota_enabled", True)
    monkeypatch.setattr(settings, "volume_storage_path", str(tmp_path))
    monkeypatch.setattr(xfs_module.shutil, "which", lambda _name: "/usr/bin/xfs_quota")
    monkeypatch.setattr(service, "_is_xfs", lambda _path: True)
    monkeypatch.setattr(service, "_find_mountpoint", lambda _path: str(tmp_path))
    monkeypatch.setattr(service, "_mount_options", lambda _path: {"prjquota"})
    monkeypatch.setattr(xfs_module, "_has_effective_cap_sys_admin", lambda: True)
    monkeypatch.setattr(service, "_xfs_quota_can_query", lambda _path: True)
    monkeypatch.setattr(
        service,
        "_write_owners",
        lambda *_args: (_ for _ in ()).throw(AssertionError("probe must not write")),
    )
    monkeypatch.setattr(
        service,
        "_run_xfs_quota",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("probe must not mutate")),
    )

    probe = service.probe_configured_storage()

    assert probe.available is True
    assert probe.reason == "enforced"
    assert probe.path == str(tmp_path)


@pytest.mark.parametrize(
    "which,is_xfs,options,has_cap,can_query,expected",
    [
        (None, True, {"prjquota"}, True, True, "xfs_quota_missing"),
        ("/usr/bin/xfs_quota", False, {"prjquota"}, True, True, "storage_not_xfs"),
        ("/usr/bin/xfs_quota", True, {"rw"}, True, True, "project_quota_not_enabled"),
        ("/usr/bin/xfs_quota", True, {"prjquota"}, False, True, "cap_sys_admin_missing"),
        ("/usr/bin/xfs_quota", True, {"prjquota"}, True, False, "xfs_quota_unusable"),
    ],
)
def test_xfs_probe_reports_conservative_reasons(
    monkeypatch, tmp_path, which, is_xfs, options, has_cap, can_query, expected
):
    service = XfsQuotaService()
    monkeypatch.setattr(settings, "xfs_quota_enabled", True)
    monkeypatch.setattr(settings, "volume_storage_path", str(tmp_path))
    monkeypatch.setattr(xfs_module.shutil, "which", lambda _name: which)
    monkeypatch.setattr(service, "_is_xfs", lambda _path: is_xfs)
    monkeypatch.setattr(service, "_find_mountpoint", lambda _path: str(tmp_path))
    monkeypatch.setattr(service, "_mount_options", lambda _path: options)
    monkeypatch.setattr(xfs_module, "_has_effective_cap_sys_admin", lambda: has_cap)
    monkeypatch.setattr(service, "_xfs_quota_can_query", lambda _path: can_query)

    probe = service.probe_configured_storage()

    assert probe.available is False
    assert probe.reason == expected


def test_xfs_probe_disabled_by_default(monkeypatch):
    monkeypatch.setattr(settings, "xfs_quota_enabled", False)
    probe = XfsQuotaService().probe_configured_storage()
    assert probe.available is False
    assert probe.reason == "xfs_quota_disabled"


def test_xfs_probe_helpers_are_read_only(tmp_path):
    assert xfs_module._unescape_mount("a\\040b\\011c") == "a b\tc"
    assert xfs_module._existing_ancestor(str(tmp_path / "missing" / "child")) == str(tmp_path)
    assert isinstance(xfs_module._has_effective_cap_sys_admin(), bool)
    assert isinstance(XfsQuotaService._mount_options("/"), set)


@pytest.mark.parametrize("enforcement", ["ON", "OFF"])
def test_xfs_quota_query_uses_read_only_state_command(monkeypatch, enforcement):
    calls = []

    def fake_run(command, **kwargs):
        calls.append((command, kwargs))
        return SimpleNamespace(
            returncode=0, stdout=f"  Accounting: ON\n  Enforcement: {enforcement}\n", stderr=""
        )

    monkeypatch.setattr(xfs_module.subprocess, "run", fake_run)
    assert XfsQuotaService._xfs_quota_can_query("/data") is (enforcement == "ON")
    assert calls[0][0] == ["xfs_quota", "-x", "-c", "state -p", "/data"]


@pytest.mark.asyncio
async def test_capabilities_report_unenforced_storage_without_blocking_by_default(
    db_session, test_user, monkeypatch
):
    _patch_probe(monkeypatch, _probe(False))

    capabilities = await BatchJobService(db_session).capabilities(test_user)

    assert capabilities.can_submit is True
    assert capabilities.reason_code is None
    assert capabilities.storage_limits_enforced is False
    assert capabilities.storage_enforcement_required is False


@pytest.mark.asyncio
async def test_capabilities_fail_closed_when_enforcement_is_required(
    db_session, test_user, monkeypatch
):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    _patch_probe(monkeypatch, _probe(False))

    capabilities = await BatchJobService(db_session).capabilities(test_user)

    assert capabilities.enabled is True
    assert capabilities.can_submit is False
    assert capabilities.reason_code == "storage_limits_unenforced"
    assert capabilities.storage_limits_enforced is False
    assert capabilities.storage_enforcement_required is True


@pytest.mark.asyncio
async def test_capabilities_allow_required_and_enforced_storage(db_session, test_user, monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    _patch_probe(monkeypatch, _probe(True, reason="enforced"))

    capabilities = await BatchJobService(db_session).capabilities(test_user)

    assert capabilities.can_submit is True
    assert capabilities.reason_code is None
    assert capabilities.storage_limits_enforced is True
    assert capabilities.storage_enforcement_required is True


@pytest.mark.asyncio
async def test_submit_fails_closed_without_creating_a_job(db_session, test_user, monkeypatch):
    resources = await _make_resources(db_session, test_user)
    request = BatchJobSubmitRequest(
        name="unenforced",
        revision_id=resources.revision.id,
        plan_id=resources.plan.id,
        volume_id=resources.volume.id,
        argv=["true"],
        max_runtime_seconds=300,
    )
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    _patch_probe(monkeypatch, _probe(False))

    with pytest.raises(JobError) as failure:
        await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)

    assert failure.value.code == "storage_limits_unenforced"
    assert failure.value.status_code == 503
    assert (
        await db_session.scalar(
            select(func.count()).select_from(BatchJob).where(BatchJob.user_id == test_user.id)
        )
        == 0
    )

    _patch_probe(monkeypatch, _probe(True, reason="enforced"))
    detail = await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)
    assert detail.state == "queued"


@pytest.mark.asyncio
async def test_submit_keeps_current_behavior_when_enforcement_is_not_required(
    db_session, test_user, monkeypatch
):
    resources = await _make_resources(db_session, test_user)
    request = BatchJobSubmitRequest(
        name="unenforced-default",
        revision_id=resources.revision.id,
        plan_id=resources.plan.id,
        volume_id=resources.volume.id,
        argv=["true"],
        max_runtime_seconds=300,
    )
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    _patch_probe(monkeypatch, _probe(False))

    detail = await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)

    assert detail.state == "queued"
    assert detail.billing.mode == "zero_cost"


@pytest.mark.asyncio
async def test_admission_keeps_job_queued_when_required_storage_is_unenforced(
    db_session, test_user, monkeypatch
):
    fixture = await _make_job(db_session, test_user)
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    _patch_probe(monkeypatch, _probe(False))
    service = BatchJobAdmissionService(db_session, admission_driver())

    assert await service.admit(fixture.job_id, executor_id=uuid.uuid4()) is None

    job = await db_session.get(BatchJob, fixture.job_id, populate_existing=True)
    assert job.state == "queued"
    assert job.reason_code == "storage_limits_unenforced"
    assert job.reservation_active is False
    await db_session.refresh(test_user)
    detail = await BatchJobService(db_session).get(test_user, fixture.job_id)
    assert detail.reason_message == "Writable storage limits are not kernel-enforced on this host."

    _patch_probe(monkeypatch, _probe(True, reason="enforced"))
    _patch_selected_proof(monkeypatch)
    admission = await service.admit(fixture.job_id, executor_id=uuid.uuid4())
    assert admission is not None
    assert admission.job_id == fixture.job_id


@pytest.mark.asyncio
async def test_admission_defers_when_selected_volume_quota_is_unproven(
    db_session, test_user, monkeypatch
):
    fixture = await _make_job(db_session, test_user)
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    _patch_probe(monkeypatch, _probe(True, reason="enforced"))
    _patch_selected_proof(monkeypatch, enforced=False)

    service = BatchJobAdmissionService(db_session, admission_driver())
    assert await service.admit(fixture.job_id, executor_id=uuid.uuid4()) is None

    job = await db_session.get(BatchJob, fixture.job_id, populate_existing=True)
    assert job.state == "queued"
    assert job.reason_code == "storage_limits_unenforced"
    assert job.reservation_active is False


@pytest.mark.asyncio
async def test_admission_fails_when_selected_volume_capacity_exceeds_plan(
    db_session, test_user, monkeypatch
):
    fixture = await _make_job(db_session, test_user)
    _patch_selected_proof(monkeypatch, capacity_ok=False)

    service = BatchJobAdmissionService(db_session, admission_driver())
    assert await service.admit(fixture.job_id, executor_id=uuid.uuid4()) is None

    job = await db_session.get(BatchJob, fixture.job_id, populate_existing=True)
    assert job.state == "failed"
    assert job.reason_code == "quota_exceeded"
    assert job.reservation_active is False


@pytest.mark.asyncio
async def test_admission_retries_when_selected_volume_changes_after_proof(
    db_session, test_user, monkeypatch
):
    fixture = await _make_job(db_session, test_user)
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    _patch_probe(monkeypatch, _probe(True, reason="enforced"))
    _patch_selected_proof(monkeypatch, stale_name=True)

    service = BatchJobAdmissionService(db_session, admission_driver())
    assert await service.admit(fixture.job_id, executor_id=uuid.uuid4()) is None

    job = await db_session.get(BatchJob, fixture.job_id, populate_existing=True)
    assert job.state == "queued"
    assert job.reason_code == "waiting_capacity"
    assert job.reservation_active is False


def test_storage_capability_probe_returns_sanitized_reason(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    _patch_probe(monkeypatch, _probe(False, reason="storage_not_xfs"))

    capability = StorageCapabilityService.probe()

    assert capability.enforced is False
    assert capability.required is False
    assert capability.reason_code == "storage_not_xfs"


def test_storage_probe_exception_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    monkeypatch.setattr(
        xfs_quota_service,
        "probe_configured_storage",
        lambda: (_ for _ in ()).throw(RuntimeError("broken probe")),
    )

    capability = StorageCapabilityService.probe()

    assert capability.enforced is False
    assert capability.required is True
    assert capability.reason_code == "storage_probe_failed"


MIB = 1024**2


def _selected_volume(
    *, max_size_bytes: int | None, size_bytes: int = 0, name: str | None = None
) -> SimpleNamespace:
    return SimpleNamespace(
        id=uuid.uuid4(),
        name=name or f"selected-{uuid.uuid4().hex[:8]}",
        max_size_bytes=max_size_bytes,
        size_bytes=size_bytes,
    )


def _volume_proof(
    enforced: bool,
    reason: str = "enforced",
    *,
    project_id: int = 12345,
    hard_limit_bytes: int | None = 100 * MIB,
    used_bytes: int | None = 0,
    mountpoint: str = "/data",
    device: str = "/dev/sdb1",
) -> XfsVolumeQuotaProof:
    return XfsVolumeQuotaProof(
        enforced=enforced,
        reason=reason,
        volume_name="selected",
        mountpoint=mountpoint,
        device=device,
        project_id=project_id,
        inherits_project=enforced,
        hard_limit_bytes=hard_limit_bytes,
        used_bytes=used_bytes,
    )


def _patch_volume_probe(monkeypatch, proof: XfsVolumeQuotaProof) -> list[tuple]:
    calls: list[tuple] = []

    def fake(name, *, expected_limit_bytes=None, **_kwargs):
        calls.append((name, expected_limit_bytes))
        return proof

    monkeypatch.setattr(xfs_quota_service, "probe_volume_quota", fake)
    return calls


def test_selected_volume_cap_that_fits_is_proven(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    volume = _selected_volume(max_size_bytes=512 * MIB, size_bytes=128 * MIB)
    calls = _patch_volume_probe(monkeypatch, _volume_proof(True))

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.ready is True
    assert proof.capacity_ok is True
    assert proof.enforced is True
    assert proof.reason_code is None
    assert proof.capacity_bytes == 512 * MIB
    assert proof.project_id == 12345
    assert proof.mountpoint == "/data"
    assert calls == [(volume.name, 512 * MIB)]


def test_selected_volume_declared_cap_above_plan_fails(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    volume = _selected_volume(max_size_bytes=3 * 1024 * MIB)

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.ready is False
    assert proof.capacity_ok is False
    assert proof.reason_code == "volume_capacity_exceeded"


def test_selected_volume_known_usage_above_plan_fails_even_with_fitting_cap(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    volume = _selected_volume(max_size_bytes=512 * MIB, size_bytes=2 * 1024 * MIB)

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.ready is False
    assert proof.capacity_ok is False
    assert proof.reason_code == "volume_capacity_exceeded"


def test_selected_volume_missing_cap_optional_mode_counts_known_usage(monkeypatch):
    """Legacy volumes: optional mode keeps interactive-launch byte semantics."""
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    volume = _selected_volume(max_size_bytes=None, size_bytes=256 * MIB)
    calls = _patch_volume_probe(monkeypatch, _volume_proof(False, "quota_hard_limit_missing"))

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.ready is True
    assert proof.capacity_ok is True
    assert proof.declared_limit_bytes is None
    assert proof.capacity_bytes == 256 * MIB
    assert proof.enforced is False
    assert proof.reason_code is None
    # Optional mode does not add native quota probes to the default path.
    assert calls == []


def test_selected_volume_missing_cap_required_mode_blocks(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    volume = _selected_volume(max_size_bytes=None, size_bytes=256 * MIB)
    calls = _patch_volume_probe(monkeypatch, _volume_proof(True))

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.ready is False
    assert proof.capacity_ok is True
    assert proof.enforced is False
    assert proof.reason_code == "volume_cap_missing"
    assert calls == []


def test_selected_volume_quota_never_applied_required_mode_blocks(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    volume = _selected_volume(max_size_bytes=512 * MIB)
    _patch_volume_probe(monkeypatch, _volume_proof(False, "quota_hard_limit_missing"))

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.ready is False
    assert proof.capacity_ok is True
    assert proof.enforced is False
    assert proof.reason_code == "quota_hard_limit_missing"


def test_selected_volume_quota_never_applied_optional_mode_is_compatible(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    volume = _selected_volume(max_size_bytes=512 * MIB)
    calls = _patch_volume_probe(monkeypatch, _volume_proof(False, "quota_hard_limit_missing"))

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.ready is True
    assert proof.capacity_ok is True
    assert proof.enforced is False
    assert proof.reason_code is None
    assert calls == []


@pytest.mark.parametrize(
    "declared,used,plan",
    [
        (None, 2 * 1024 * MIB, 1024 * MIB),
        (-1, 0, 1024 * MIB),
        (512 * MIB, -1, 1024 * MIB),
        (512 * MIB, 0, 0),
    ],
)
def test_selected_volume_invalid_accounting_fails_closed(monkeypatch, declared, used, plan):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    volume = _selected_volume(max_size_bytes=declared, size_bytes=used)

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=plan)

    assert proof.ready is False
    assert proof.capacity_ok is False
    assert proof.reason_code == "volume_capacity_exceeded"


def test_selected_volume_probe_exception_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    volume = _selected_volume(max_size_bytes=512 * MIB)

    def broken(*_args, **_kwargs):
        raise RuntimeError("xfs tools broke")

    monkeypatch.setattr(xfs_quota_service, "probe_volume_quota", broken)

    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.ready is False
    assert proof.capacity_ok is True
    assert proof.enforced is False
    assert proof.reason_code == "storage_probe_failed"


def test_selected_volume_snapshot_matches_unchanged_inputs(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    volume = _selected_volume(max_size_bytes=512 * MIB, size_bytes=128 * MIB)
    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)

    assert proof.matches(volume, plan_limit_bytes=1024 * MIB) is True
    assert proof.matches(volume, plan_limit_bytes=2048 * MIB) is False

    volume.max_size_bytes = 768 * MIB
    assert proof.matches(volume, plan_limit_bytes=1024 * MIB) is False
    volume.max_size_bytes = 512 * MIB
    volume.size_bytes = 129 * MIB
    assert proof.matches(volume, plan_limit_bytes=1024 * MIB) is False


def test_selected_volume_snapshot_invalidates_when_policy_turns_required(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    volume = _selected_volume(max_size_bytes=512 * MIB)
    proof = StorageCapabilityService.probe_selected_volume(volume, plan_limit_bytes=1024 * MIB)
    assert proof.required is False
    assert proof.ready is True

    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)

    assert proof.matches(volume, plan_limit_bytes=1024 * MIB) is False


def test_plan_storage_bytes_uses_interactive_launch_semantics(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    plan = SimpleNamespace(disk_limit="1.5g")
    assert StorageCapabilityService.plan_storage_bytes(plan) == int(1.5 * 1024**3)
    volume = _selected_volume(max_size_bytes=512 * MIB)
    proof = StorageCapabilityService.probe_selected_volume(
        volume, plan_limit_bytes=StorageCapabilityService.plan_storage_bytes(plan)
    )
    assert proof.ready is True
    assert proof.plan_limit_bytes == int(1.5 * 1024**3)

    plan = SimpleNamespace(disk_limit="1536m")
    assert StorageCapabilityService.plan_storage_bytes(plan) == 1536 * MIB

    plan = SimpleNamespace(disk_limit="2048")
    assert StorageCapabilityService.plan_storage_bytes(plan) == 2048


@pytest.mark.asyncio
async def test_optional_async_storage_proof_skips_daemon_and_native_work(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", False)
    snapshot = StorageCapabilityService.selected_volume_input(
        _selected_volume(max_size_bytes=512 * MIB)
    )
    driver = AsyncMock()
    proof = await StorageCapabilityService.probe_selected_volume_async(
        snapshot, plan_limit_bytes=1024 * MIB, driver=driver
    )
    assert proof.ready
    driver.get_volume.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_probe_keeps_slot_until_native_work_returns(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_require_storage_enforcement", True)
    monkeypatch.setattr(storage_module, "_probe_slots", threading.BoundedSemaphore(1))
    snapshot = StorageCapabilityService.selected_volume_input(
        _selected_volume(max_size_bytes=512 * MIB)
    )
    driver = AsyncMock()
    started, release = threading.Event(), threading.Event()

    def native(proof, _daemon_volume):
        started.set()
        assert release.wait(timeout=5)
        return proof

    monkeypatch.setattr(StorageCapabilityService, "_probe_selected_native", staticmethod(native))
    args = {"plan_limit_bytes": 1024 * MIB, "driver": driver}
    abandoned = asyncio.create_task(
        StorageCapabilityService.probe_selected_volume_async(snapshot, **args)
    )
    try:
        assert await asyncio.to_thread(started.wait, 5)
        abandoned.cancel()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        refused = await StorageCapabilityService.probe_selected_volume_async(snapshot, **args)
        assert refused.reason_code == "storage_probe_busy"
        driver.get_volume.assert_awaited_once()
    finally:
        release.set()


class TestXfsVolumeQuotaProof:
    """Exact-volume project quota proof without touching a real XFS mount."""

    @staticmethod
    def _daemon(path):
        return {"Name": "volume", "Driver": "local", "Mountpoint": str(path), "Options": None}

    def _probe(self, service, path):
        return service.probe_volume_quota(
            "volume",
            volume_id="volume-id",
            daemon_volume=self._daemon(path),
            expected_limit_bytes=5 * MIB,
        )

    def _service(self, monkeypatch, tmp_path):
        monkeypatch.setattr(settings, "xfs_quota_enabled", True)
        monkeypatch.setattr(settings, "volume_storage_path", str(tmp_path))
        monkeypatch.setattr(settings, "xfs_project_id_start", 10000)
        monkeypatch.setattr(settings, "xfs_projects_file", str(tmp_path / "projects"))
        service = XfsQuotaService()
        volume_path = tmp_path / "volume" / "_data"
        volume_path.mkdir(parents=True)
        monkeypatch.setattr(service, "_is_xfs", lambda _path: True)
        monkeypatch.setattr(xfs_module.shutil, "which", lambda _name: "/usr/bin/tool")
        monkeypatch.setattr(
            xfs_module,
            "_mount_record",
            lambda _path: _MountRecord(str(tmp_path), "/dev/sdb1", "xfs", frozenset({"prjquota"})),
        )
        monkeypatch.setattr(xfs_module, "_has_effective_cap_sys_admin", lambda: True)
        monkeypatch.setattr(service, "_xfs_quota_can_query", lambda _path: True)
        project_id = service._project_id("volume")
        target = service._volume_target("volume", "volume-id", self._daemon(volume_path))
        service._write_owners(
            [
                xfs_module._ProjectOwner(
                    target.filesystem, project_id, "volume-id", target.path, target.inode
                )
            ]
        )
        monkeypatch.setattr(service, "_read_project_identity", lambda _path: (project_id, True))
        monkeypatch.setattr(service, "_read_project_quota", lambda _pid, _mount: (1024, 5 * MIB))
        return service, volume_path, project_id

    def test_successful_exact_volume_proof(self, monkeypatch, tmp_path):
        service, volume_path, project_id = self._service(monkeypatch, tmp_path)

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is True
        assert proof.reason == "enforced"
        assert proof.volume_path == str(volume_path)
        assert proof.project_id == project_id
        assert proof.inherits_project is True
        assert proof.hard_limit_bytes == 5 * MIB
        assert proof.used_bytes == 1024

    @pytest.mark.parametrize(
        "mutate,expected",
        [
            (lambda s, p: setattr(s, "enabled", False), "xfs_quota_disabled"),
            (
                lambda s, p: setattr(s, "_read_project_identity", lambda _p: (1, True)),
                "project_assignment_mismatch",
            ),
            (
                lambda s, p: setattr(s, "_read_project_identity", lambda _p: (p, False)),
                "project_inheritance_missing",
            ),
            (
                lambda s, p: setattr(s, "_read_project_identity", lambda _p: None),
                "project_assignment_unreadable",
            ),
            (
                lambda s, p: setattr(s, "_read_project_quota", lambda _pid, _m: None),
                "quota_report_unavailable",
            ),
            (
                lambda s, p: setattr(s, "_read_project_quota", lambda _pid, _m: (0, 0)),
                "quota_hard_limit_missing",
            ),
            (
                lambda s, p: setattr(s, "_read_project_quota", lambda _pid, _m: (0, 7 * MIB)),
                "quota_limit_mismatch",
            ),
            (
                lambda s, p: setattr(s, "_xfs_quota_can_query", lambda _p: False),
                "xfs_quota_unusable",
            ),
        ],
    )
    def test_proof_reports_conservative_reason(self, monkeypatch, tmp_path, mutate, expected):
        service, _volume_path, project_id = self._service(monkeypatch, tmp_path)
        mutate(service, project_id)

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is False
        assert proof.reason == expected

    def test_proof_rejects_backing_device_mismatch(self, monkeypatch, tmp_path):
        service, _volume_path, _project_id = self._service(monkeypatch, tmp_path)

        def fake_mount(path):
            device = "/dev/other" if str(path).endswith("_data") else "/dev/sdb1"
            return _MountRecord(str(tmp_path), device, "xfs", frozenset({"prjquota"}))

        monkeypatch.setattr(xfs_module, "_mount_record", fake_mount)

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is False
        assert proof.reason == "storage_backing_mismatch"

    def test_proof_rejects_missing_configured_storage_path(self, monkeypatch, tmp_path):
        service, _volume_path, _project_id = self._service(monkeypatch, tmp_path)
        monkeypatch.setattr(settings, "volume_storage_path", str(tmp_path / "missing"))

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is False
        assert proof.reason == "volume_mount_unverified"

    def test_proof_rejects_project_quota_not_enabled(self, monkeypatch, tmp_path):
        service, _volume_path, _project_id = self._service(monkeypatch, tmp_path)
        monkeypatch.setattr(
            xfs_module,
            "_mount_record",
            lambda _path: _MountRecord(str(tmp_path), "/dev/sdb1", "xfs", frozenset({"rw"})),
        )

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is False
        assert proof.reason == "project_quota_not_enabled"

    def test_proof_rejects_missing_cap_sys_admin(self, monkeypatch, tmp_path):
        service, _volume_path, _project_id = self._service(monkeypatch, tmp_path)
        monkeypatch.setattr(xfs_module, "_has_effective_cap_sys_admin", lambda: False)

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is False
        assert proof.reason == "cap_sys_admin_missing"

    def test_proof_rejects_missing_project_file_entry(self, monkeypatch, tmp_path):
        service, _volume_path, _project_id = self._service(monkeypatch, tmp_path)
        service.projects_file = str(tmp_path / "other-projects")

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is False
        assert proof.reason == "project_assignment_mismatch"

    def test_project_identity_parser_reads_inheritance_flag(self, monkeypatch):
        class Result:
            returncode = 0
            stdout = (
                'fd.path = "/volume"\n'
                "fsxattr.xflags = 0x200 [P----------------]\n"
                "fsxattr.projid = 10001\n"
            )

        monkeypatch.setattr(xfs_module.subprocess, "run", lambda *_a, **_k: Result())

        assert XfsQuotaService._read_project_identity("/volume") == (10001, True)

    def test_project_quota_parser_matches_project_id(self, monkeypatch):
        service = XfsQuotaService()
        calls = []

        class Result:
            returncode = 0
            stdout = "#9999    1    0    2    00\n#10001    1    0    5120    00\n"

        def fake_run(*commands, mountpoint):
            calls.append((commands, mountpoint))
            return Result()

        monkeypatch.setattr(service, "_run_xfs_quota", fake_run)

        assert service._read_project_quota(10001, "/data") == (1024, 5242880)
        assert calls == [(("report -p -b -N -L 10001 -U 10001",), "/data")]

    def test_mount_record_reads_real_mount(self, tmp_path):
        record = xfs_module._mount_record(str(tmp_path))
        assert record is not None
        assert record.fs_type
        assert record.device
        assert record.mountpoint

    @pytest.mark.parametrize(
        "tool,expected",
        [("xfs_quota", "xfs_quota_missing"), ("xfs_io", "xfs_io_missing")],
    )
    def test_proof_rejects_missing_tools(self, monkeypatch, tmp_path, tool, expected):
        service, _volume_path, _project_id = self._service(monkeypatch, tmp_path)
        monkeypatch.setattr(
            xfs_module.shutil,
            "which",
            lambda name: None if name == tool else "/usr/bin/tool",
        )

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is False
        assert proof.reason == expected

    def test_proof_rejects_non_xfs_mount_record(self, monkeypatch, tmp_path):
        service, _volume_path, _project_id = self._service(monkeypatch, tmp_path)
        monkeypatch.setattr(
            xfs_module,
            "_mount_record",
            lambda _path: _MountRecord(str(tmp_path), "/dev/sdb1", "ext4", frozenset({"rw"})),
        )

        proof = self._probe(service, tmp_path / "volume" / "_data")

        assert proof.enforced is False
        assert proof.reason == "storage_not_xfs"

    def test_project_identity_parser_rejects_missing_fields(self, monkeypatch):
        class Result:
            returncode = 0
            stdout = 'fd.path = "/volume"\n'

        monkeypatch.setattr(xfs_module.subprocess, "run", lambda *_a, **_k: Result())

        assert XfsQuotaService._read_project_identity("/volume") is None

    def test_project_quota_parser_rejects_unusable_output(self, monkeypatch):
        service = XfsQuotaService()

        class Result:
            returncode = 0
            stdout = "no usable quota rows\n"

        monkeypatch.setattr(service, "_run_xfs_quota", lambda *_a, **_k: Result())

        assert service._read_project_quota(10001, "/data") is None
