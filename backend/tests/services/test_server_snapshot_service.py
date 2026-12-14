# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Composed snapshot creation gating, finalization, and restore bindings."""

from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select

from app.models.server import Server
from app.models.server_plan import ServerPlan
from app.models.server_snapshot import ServerSnapshot
from app.models.server_volume import ServerVolume
from app.models.volume import Volume
from app.services.server_snapshot_service import ServerSnapshotService, SnapshotError
from app.services.volume_backup_service import BackupError


class FakeBackupService:
    """In-memory backup boundary: reserve/restore records plus async states."""

    def __init__(self, *, fail_volume_ids=()):
        self.fail_volume_ids = set(fail_volume_ids)
        self.backups = {}
        self.restores = {}
        self.reserved = []
        self.eligibility_calls = []

    async def eligibility(self, owner_id, volume_id):
        self.eligibility_calls.append(volume_id)
        return SimpleNamespace(eligible=True, reason_code=None)

    async def reserve_backup(self, owner_id, volume_id, request_id=None, description=None):
        if volume_id in self.fail_volume_ids:
            raise BackupError("volume_busy", 409)
        backup_id = uuid4()
        self.backups[backup_id] = SimpleNamespace(id=backup_id, status="pending", reason_code=None)
        self.reserved.append(volume_id)
        return self.backups[backup_id]

    async def get_backup(self, owner_id, backup_id):
        row = self.backups.get(backup_id)
        if row is None:
            raise BackupError("backup_not_found", 404)
        return row

    async def reserve_restore(
        self, owner_id, backup_id, display_name, max_size_bytes, request_id=None
    ):
        restore_id = uuid4()
        destination = uuid4()
        row = SimpleNamespace(
            id=restore_id,
            status="pending",
            destination_volume_id=destination,
            backup_id=backup_id,
            display_name=display_name,
            max_size_bytes=max_size_bytes,
        )
        self.restores[restore_id] = row
        return row

    async def execute_restore(self, restore_id):
        row = self.restores[restore_id]
        row.status = "completed"
        return row

    async def request_delete(self, owner_id, backup_id):
        row = self.backups[backup_id]
        row.status = "deleted"
        return row


@pytest_asyncio.fixture
async def snapshot_world(db_session, test_user):
    plan = ServerPlan(
        id=uuid4(),
        name="Snap Plan",
        slug=f"snap-plan-{uuid4().hex[:8]}",
        cpu_limit=1.0,
        memory_limit="1g",
        disk_limit="1g",
        gpu_limit=0,
        allow_snapshots=True,
    )
    db_session.add(plan)
    await db_session.flush()
    volume = Volume(
        id=uuid4(),
        name=f"snap-vol-{uuid4().hex[:8]}",
        display_name="Snapshot Data",
        owner_id=test_user.id,
        size_bytes=10,
        max_size_bytes=1024**3,
        status="active",
        visibility="private",
    )
    db_session.add(volume)
    await db_session.flush()
    server = Server(
        id=uuid4(),
        name="snap-srv",
        user_id=test_user.id,
        plan_id=plan.id,
        status="stopped",
        container_id=None,
        volume_id=volume.id,
        allocated_cpu=1.0,
        allocated_memory="1g",
        allocated_disk="1g",
        allocated_gpu=0,
    )
    db_session.add(server)
    await db_session.flush()
    db_session.add(
        ServerVolume(
            server_id=server.id,
            volume_id=volume.id,
            mount_path=f"/home/{test_user.username}",
            mode="read_write",
            is_primary=True,
        )
    )
    await db_session.commit()
    return SimpleNamespace(
        plan=plan,
        volume=volume,
        server=server,
        owner_id=test_user.id,
        server_id=server.id,
        volume_id=volume.id,
        plan_id=plan.id,
    )


def make_service(db_session, backup_service):
    dispatched = []
    service = ServerSnapshotService(
        db_session,
        backup_service=backup_service,
        dispatch=lambda kind, oid: dispatched.append((kind, oid)),
    )
    return service, dispatched


@pytest.mark.asyncio
async def test_create_refused_when_plan_disallows_snapshots(db_session, snapshot_world):
    world = snapshot_world
    plan = await db_session.get(ServerPlan, world.plan_id, populate_existing=True)
    plan.allow_snapshots = False
    await db_session.commit()
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    with pytest.raises(SnapshotError, match="snapshot_not_allowed") as error:
        await service.create_snapshot(world.owner_id, world.server_id)
    assert error.value.status_code == 403
    assert backup.reserved == []


@pytest.mark.asyncio
async def test_create_refused_for_running_server(db_session, snapshot_world):
    world = snapshot_world
    server = await db_session.get(Server, world.server_id, populate_existing=True)
    server.status = "running"
    await db_session.commit()
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    with pytest.raises(SnapshotError, match="server_not_offline"):
        await service.create_snapshot(world.owner_id, world.server_id)
    assert backup.reserved == []


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["stopped", "paused"])
async def test_create_pending_then_ready_on_backup_completion(db_session, snapshot_world, status):
    world = snapshot_world
    server = await db_session.get(Server, world.server_id, populate_existing=True)
    server.status = status
    await db_session.commit()
    backup = FakeBackupService()
    service, dispatched = make_service(db_session, backup)

    created = await service.create_snapshot(world.owner_id, world.server_id, "before-upgrade")
    assert created.status == "pending"
    assert created.name == "before-upgrade"
    assert len(created.volumes) == 1
    assert created.volumes[0].mount_path == "/home/testuser"
    assert created.volumes[0].backup_id is not None
    assert dispatched == [("backup", created.volumes[0].backup_id)]

    # Still pending while the backup runs; ready once it completes.
    fetched = await service.get_snapshot(world.owner_id, world.server_id, created.id)
    assert fetched.status == "pending"
    backup.backups[created.volumes[0].backup_id].status = "completed"
    fetched = await service.get_snapshot(world.owner_id, world.server_id, created.id)
    assert fetched.status == "ready"
    assert fetched.completed_at is not None


@pytest.mark.asyncio
async def test_create_failure_marks_snapshot_failed(db_session, snapshot_world):
    world = snapshot_world
    backup = FakeBackupService(fail_volume_ids={world.volume_id})
    service, _ = make_service(db_session, backup)
    with pytest.raises(SnapshotError, match="volume_busy"):
        await service.create_snapshot(world.owner_id, world.server_id)
    row = await db_session.scalar(select(ServerSnapshot))
    assert row is not None and row.status == "failed"
    assert row.reason_code == "volume_busy"


@pytest.mark.asyncio
async def test_restore_uses_restored_bindings_and_pinned_launch(
    db_session, snapshot_world, monkeypatch
):
    world = snapshot_world
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(world.owner_id, world.server_id)
    backup.backups[created.volumes[0].backup_id].status = "completed"
    ready = await service.get_snapshot(world.owner_id, world.server_id, created.id)
    assert ready.status == "ready"

    # Stamp a provenance source the recreation preview can resolve (the fake
    # preview below stands in for the approved-revision check).
    row = await db_session.get(ServerSnapshot, created.id)
    row.provenance = {"source_launch_id": str(uuid4())}
    await db_session.commit()

    mount_path = ready.volumes[0].mount_path
    calls = {}

    async def fake_preview(self, source):
        calls["preview_source"] = source
        return SimpleNamespace(
            volume_requirements=[SimpleNamespace(mount_path=mount_path, mode="read_write")]
        )

    async def fake_prepare(self, request):
        calls["prepare_request"] = request
        normalized = SimpleNamespace(
            volume_mounts=request.volume_mounts, name=request.name, plan_id=request.plan_id
        )
        return normalized, uuid4()

    async def fake_submit_pinned(self, owner_id, normalized, revision_id):
        calls["submit"] = (owner_id, normalized, revision_id)
        return SimpleNamespace(id=uuid4(), status="running", name=normalized.name)

    from app.services import server_launch_service as launch_module
    from app.services import server_recreation_service as recreation_module

    monkeypatch.setattr(recreation_module.ServerRecreationService, "preview", fake_preview)
    monkeypatch.setattr(recreation_module.ServerRecreationService, "prepare", fake_prepare)
    monkeypatch.setattr(launch_module.ServerLaunchService, "submit_pinned", fake_submit_pinned)
    service.driver = object()

    outcome = await service.restore_snapshot(
        world.owner_id,
        world.server_id,
        created.id,
        name="restored-srv",
        plan_id=world.plan_id,
    )
    assert outcome.status == "running"
    assert outcome.name == "restored-srv"

    # One restore was reserved from the captured backup with the source
    # volume's capacity/display name, driven to completion, and its
    # destination bound at the captured mount path/mode for the launch.
    assert len(backup.restores) == 1
    restore = next(iter(backup.restores.values()))
    assert restore.backup_id == created.volumes[0].backup_id
    assert restore.status == "completed"
    request = calls["prepare_request"]
    assert request.name == "restored-srv"
    assert request.plan_id == world.plan_id
    assert len(request.volume_mounts) == 1
    binding = request.volume_mounts[0]
    assert str(binding.volume_id) == str(restore.destination_volume_id)
    assert binding.mount_path == mount_path
    assert binding.mode == "read_write"
    submitted_owner, submitted_request, _ = calls["submit"]
    assert submitted_owner == world.owner_id
    assert submitted_request.volume_mounts == request.volume_mounts


@pytest.mark.asyncio
async def test_delete_removes_only_snapshot_row(db_session, snapshot_world):
    world = snapshot_world
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(world.owner_id, world.server_id)
    backup_id = created.volumes[0].backup_id
    await service.delete_snapshot(world.owner_id, world.server_id, created.id)
    assert await db_session.get(ServerSnapshot, created.id) is None
    # The backup itself follows normal retention, untouched by the delete.
    assert backup.backups[backup_id].status == "pending"


@pytest.mark.asyncio
async def test_foreign_snapshot_is_not_found(db_session, snapshot_world):
    world = snapshot_world
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(world.owner_id, world.server_id)
    with pytest.raises(SnapshotError, match="server_not_found"):
        await service.get_snapshot(uuid4(), world.server_id, created.id)
