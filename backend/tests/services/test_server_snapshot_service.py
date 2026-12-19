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


# -- create gating: storage, plan, actor, mounts ------------------------------


@pytest.mark.asyncio
async def test_create_without_backup_service_is_storage_unavailable(db_session, snapshot_world):
    service = ServerSnapshotService(db_session, backup_service=None)
    with pytest.raises(SnapshotError, match="storage_unavailable") as error:
        await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_create_without_plan_is_not_allowed(db_session, snapshot_world):
    server = await db_session.get(Server, snapshot_world.server_id, populate_existing=True)
    server.plan_id = None
    await db_session.commit()
    service, _ = make_service(db_session, FakeBackupService())
    with pytest.raises(SnapshotError, match="snapshot_not_allowed") as error:
        await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_create_with_inactive_actor_is_permission_revoked(
    db_session, snapshot_world, test_user
):
    test_user.is_active = False
    await db_session.commit()
    service, _ = make_service(db_session, FakeBackupService())
    with pytest.raises(SnapshotError, match="permission_revoked") as error:
        await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_create_refused_while_launch_in_progress(db_session, snapshot_world, monkeypatch):
    async def fake_active(db, server_id):
        return SimpleNamespace(id=uuid4())

    monkeypatch.setattr("app.services.server_snapshot_service.get_active", fake_active)
    service, _ = make_service(db_session, FakeBackupService())
    with pytest.raises(SnapshotError, match="launch_in_progress"):
        await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)


@pytest.mark.asyncio
async def test_create_without_any_volume_is_unavailable(db_session, snapshot_world):
    world = snapshot_world
    mount = await db_session.scalar(
        select(ServerVolume).where(ServerVolume.server_id == world.server_id)
    )
    await db_session.delete(mount)
    server = await db_session.get(Server, world.server_id, populate_existing=True)
    server.volume_id = None
    await db_session.commit()
    service, _ = make_service(db_session, FakeBackupService())
    with pytest.raises(SnapshotError, match="volume_unavailable"):
        await service.create_snapshot(world.owner_id, world.server_id)


@pytest.mark.asyncio
async def test_create_falls_back_to_server_volume_mount(db_session, snapshot_world):
    world = snapshot_world
    mount = await db_session.scalar(
        select(ServerVolume).where(ServerVolume.server_id == world.server_id)
    )
    await db_session.delete(mount)
    await db_session.commit()
    service, _ = make_service(db_session, FakeBackupService())
    created = await service.create_snapshot(world.owner_id, world.server_id)
    assert created.status == "pending"
    assert created.volumes[0].mount_path == "/home/testuser"
    assert created.volumes[0].source_volume_id == world.volume_id


class IneligibleBackupService(FakeBackupService):
    def __init__(self, reason_code):
        super().__init__()
        self.reason_code = reason_code

    async def eligibility(self, owner_id, volume_id):
        return SimpleNamespace(eligible=False, reason_code=self.reason_code)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reason,status_code",
    [("volume_busy", 409), ("storage_unavailable", 503), ("helper_unavailable", 503)],
)
async def test_create_preflight_ineligible_volume_aborts_without_reservations(
    db_session, snapshot_world, reason, status_code
):
    backup = IneligibleBackupService(reason)
    service, _ = make_service(db_session, backup)
    with pytest.raises(SnapshotError, match=reason) as error:
        await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    assert error.value.status_code == status_code
    assert backup.reserved == []
    # Preflight runs before the snapshot row is created.
    assert await db_session.scalar(select(ServerSnapshot)) is None


@pytest.mark.asyncio
async def test_create_backup_dispatch_failure_is_deferred_not_fatal(db_session, snapshot_world):
    def exploding_dispatch(kind, oid):
        raise RuntimeError("broker down")

    service = ServerSnapshotService(
        db_session, backup_service=FakeBackupService(), dispatch=exploding_dispatch
    )
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    assert created.status == "pending"
    assert created.volumes[0].backup_id is not None


class ExplodingReserveService(FakeBackupService):
    async def reserve_backup(self, owner_id, volume_id, request_id=None, description=None):
        raise RuntimeError("helper exploded")


@pytest.mark.asyncio
async def test_create_unexpected_reserve_error_marks_snapshot_failed(db_session, snapshot_world):
    service, _ = make_service(db_session, ExplodingReserveService())
    with pytest.raises(RuntimeError, match="helper exploded"):
        await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    row = await db_session.scalar(select(ServerSnapshot))
    assert row is not None and row.status == "failed"
    assert row.reason_code == "backup_failed"


class SecondReserveFailsService(FakeBackupService):
    """First reserve succeeds (deletable), second raises BackupError."""

    async def reserve_backup(self, owner_id, volume_id, request_id=None, description=None):
        if self.reserved:
            raise BackupError("quota_exceeded", 409)
        return await super().reserve_backup(owner_id, volume_id, request_id, description)

    async def request_delete(self, owner_id, backup_id):
        row = self.backups[backup_id]
        row.status = "deleting"
        return row


@pytest.mark.asyncio
async def test_create_second_volume_failure_cleans_up_first_backup(db_session, snapshot_world):
    world = snapshot_world
    second = Volume(
        id=uuid4(),
        name=f"snap-vol2-{uuid4().hex[:8]}",
        display_name="Second Data",
        owner_id=world.owner_id,
        size_bytes=10,
        max_size_bytes=1024**3,
        status="active",
        visibility="private",
    )
    db_session.add(second)
    await db_session.flush()
    db_session.add(
        ServerVolume(
            server_id=world.server_id,
            volume_id=second.id,
            mount_path="/mnt/second",
            mode="read_only",
            is_primary=False,
        )
    )
    await db_session.commit()

    backup = SecondReserveFailsService()
    service, dispatched = make_service(db_session, backup)
    with pytest.raises(SnapshotError, match="quota_exceeded"):
        await service.create_snapshot(world.owner_id, world.server_id)
    row = await db_session.scalar(select(ServerSnapshot))
    assert row.status == "failed" and row.reason_code == "quota_exceeded"
    # The already-reserved first backup was cleanup-deleted and dispatched.
    assert len(backup.reserved) == 1
    first_backup_id = next(iter(backup.backups))
    assert backup.backups[first_backup_id].status == "deleting"
    assert ("delete", first_backup_id) in dispatched


@pytest.mark.asyncio
async def test_missing_snapshot_is_not_found(db_session, snapshot_world):
    service, _ = make_service(db_session, FakeBackupService())
    with pytest.raises(SnapshotError, match="snapshot_not_found") as error:
        await service.get_snapshot(snapshot_world.owner_id, snapshot_world.server_id, uuid4())
    assert error.value.status_code == 404


# -- describe / refresh / finalize --------------------------------------------


@pytest.mark.asyncio
async def test_describe_tolerates_malformed_bindings(db_session, snapshot_world):
    service, _ = make_service(db_session, FakeBackupService())
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    row = await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    row.status = "ready"
    row.volume_backups = {
        "/broken": "not-a-dict",
        "/home/testuser": {
            "backup_id": "not-a-uuid",
            "source_volume_id": 12345,
            "mode": "read_only",
        },
    }
    await db_session.commit()
    fetched = await service.get_snapshot(
        snapshot_world.owner_id, snapshot_world.server_id, created.id
    )
    assert len(fetched.volumes) == 1
    binding = fetched.volumes[0]
    assert binding.mount_path == "/home/testuser"
    assert binding.backup_id is None
    assert binding.source_volume_id is None
    assert binding.mode == "read_only"


@pytest.mark.asyncio
async def test_refresh_marks_failed_when_backup_failed(db_session, snapshot_world):
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    fake_row = backup.backups[created.volumes[0].backup_id]
    fake_row.status = "failed"
    fake_row.reason_code = "backup_corrupt"
    fetched = await service.get_snapshot(
        snapshot_world.owner_id, snapshot_world.server_id, created.id
    )
    assert fetched.status == "failed"
    assert fetched.reason_code == "backup_corrupt"
    assert fetched.completed_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bindings",
    [
        {"/home/testuser": {}},
        {"/home/testuser": {"backup_id": "not-a-uuid"}},
    ],
)
async def test_refresh_marks_failed_on_unusable_binding(db_session, snapshot_world, bindings):
    service, _ = make_service(db_session, FakeBackupService())
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    row = await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    row.volume_backups = bindings
    await db_session.commit()
    fetched = await service.get_snapshot(
        snapshot_world.owner_id, snapshot_world.server_id, created.id
    )
    assert fetched.status == "failed"
    assert fetched.reason_code == "backup_failed"


@pytest.mark.asyncio
async def test_refresh_marks_failed_when_backup_artifact_missing(db_session, snapshot_world):
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    del backup.backups[created.volumes[0].backup_id]
    fetched = await service.get_snapshot(
        snapshot_world.owner_id, snapshot_world.server_id, created.id
    )
    assert fetched.status == "failed"
    assert fetched.reason_code == "artifact_missing"


class GenericErrorBackupService(FakeBackupService):
    async def get_backup(self, owner_id, backup_id):
        raise RuntimeError("store unreachable")


@pytest.mark.asyncio
async def test_backup_status_falls_through_to_missing_row_on_generic_error(
    db_session, snapshot_world
):
    service, _ = make_service(db_session, FakeBackupService())
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    falling = ServerSnapshotService(db_session, backup_service=GenericErrorBackupService())
    fetched = await falling.get_snapshot(
        snapshot_world.owner_id, snapshot_world.server_id, created.id
    )
    assert fetched.status == "failed"
    assert fetched.reason_code == "artifact_missing"


@pytest.mark.asyncio
async def test_backup_status_reads_direct_row_without_get_backup(db_session, snapshot_world):
    from app.models.volume_backup import VolumeBackup

    service, _ = make_service(db_session, FakeBackupService())
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    backup_id = created.volumes[0].backup_id
    db_session.add(
        VolumeBackup(
            id=backup_id,
            volume_name="snap-direct",
            user_id=snapshot_world.owner_id,
            status="completed",
            reason_code=None,
        )
    )
    await db_session.commit()
    # A backup service without get_backup falls back to the direct row read.
    direct = ServerSnapshotService(db_session, backup_service=object())
    fetched = await direct.get_snapshot(
        snapshot_world.owner_id, snapshot_world.server_id, created.id
    )
    assert fetched.status == "ready"


@pytest.mark.asyncio
async def test_finalize_for_backup_hook_transitions_only_waiting_snapshots(
    db_session, snapshot_world
):
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    backup_id = created.volumes[0].backup_id

    assert await service.finalize_for_backup(uuid4()) == 0
    backup.backups[backup_id].status = "completed"
    assert await service.finalize_for_backup(backup_id) == 1
    row = await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    assert row.status == "ready"


@pytest.mark.asyncio
async def test_module_finalize_hook(db_session, snapshot_world):
    from app.services.server_snapshot_service import finalize_snapshots_for_backup

    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    backup_id = created.volumes[0].backup_id
    backup.backups[backup_id].status = "completed"
    assert await finalize_snapshots_for_backup(db_session, backup_id, backup) == 1


@pytest.mark.asyncio
async def test_refresh_of_missing_snapshot_returns_stale_row(db_session, snapshot_world):
    service, _ = make_service(db_session, FakeBackupService())
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    await db_session.delete(
        await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    )
    await db_session.commit()
    # A stale in-memory row whose DB record is gone: refresh() re-reads by id,
    # finds nothing, and hands the stale row back unchanged.
    stale = SimpleNamespace(id=created.id, status="pending")
    result = await service.refresh(stale)
    assert result.status == "pending"


@pytest.mark.asyncio
async def test_list_snapshots_paginates_and_refreshes(db_session, snapshot_world):
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    first = await service.create_snapshot(
        snapshot_world.owner_id, snapshot_world.server_id, "first"
    )
    first_backup_id = first.volumes[0].backup_id
    await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id, "second")
    backup.backups[first_backup_id].status = "completed"

    page1 = await service.list_snapshots(
        snapshot_world.owner_id, snapshot_world.server_id, page=1, page_size=1
    )
    assert page1.total == 2
    assert page1.page == 1 and page1.page_size == 1
    assert len(page1.items) == 1

    page2 = await service.list_snapshots(
        snapshot_world.owner_id, snapshot_world.server_id, page=2, page_size=1
    )
    statuses = {
        page1.items[0].name: page1.items[0].status,
        page2.items[0].name: page2.items[0].status,
    }
    assert statuses == {"first": "ready", "second": "pending"}


# -- restore error paths --------------------------------------------------------


async def _ready_snapshot(db_session, snapshot_world, backup):
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    backup.backups[created.volumes[0].backup_id].status = "completed"
    ready = await service.get_snapshot(
        snapshot_world.owner_id, snapshot_world.server_id, created.id
    )
    assert ready.status == "ready"
    row = await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    row.provenance = {"source_launch_id": str(uuid4())}
    await db_session.commit()
    return service, created


@pytest.mark.asyncio
async def test_restore_without_backup_service_is_storage_unavailable(db_session, snapshot_world):
    service = ServerSnapshotService(db_session, backup_service=None)
    with pytest.raises(SnapshotError, match="storage_unavailable") as error:
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            uuid4(),
            name="x",
            plan_id=snapshot_world.plan_id,
        )
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_restore_pending_snapshot_is_not_ready(db_session, snapshot_world):
    backup = FakeBackupService()
    service, _ = make_service(db_session, backup)
    created = await service.create_snapshot(snapshot_world.owner_id, snapshot_world.server_id)
    with pytest.raises(SnapshotError, match="snapshot_not_ready"):
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )


@pytest.mark.asyncio
async def test_restore_ready_snapshot_without_bindings_is_incomplete(db_session, snapshot_world):
    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)
    row = await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    row.volume_backups = {}
    await db_session.commit()
    # refresh() on a ready row is a no-op, so restore reaches the bindings check.
    with pytest.raises(SnapshotError, match="snapshot_incomplete"):
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )


@pytest.mark.asyncio
async def test_restore_without_provenance_is_unavailable(db_session, snapshot_world):
    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)
    row = await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    row.provenance = {}
    await db_session.commit()
    with pytest.raises(SnapshotError, match="provenance_unavailable"):
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )


@pytest.mark.asyncio
async def test_restore_preview_error_maps_to_snapshot_error(
    db_session, snapshot_world, monkeypatch
):
    from app.services import server_recreation_service as recreation_module
    from app.services.server_recreation_service import ProvenanceError

    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)

    async def failing_preview(self, source):
        raise ProvenanceError("revision_unavailable", 410)

    monkeypatch.setattr(recreation_module.ServerRecreationService, "preview", failing_preview)
    with pytest.raises(SnapshotError, match="revision_unavailable") as error:
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )
    assert error.value.status_code == 410


@pytest.mark.asyncio
async def test_restore_preview_mount_mismatch_is_incomplete(
    db_session, snapshot_world, monkeypatch
):
    from app.services import server_recreation_service as recreation_module

    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)

    async def mismatched_preview(self, source):
        return SimpleNamespace(
            volume_requirements=[SimpleNamespace(mount_path="/different", mode="read_write")]
        )

    monkeypatch.setattr(recreation_module.ServerRecreationService, "preview", mismatched_preview)
    with pytest.raises(SnapshotError, match="snapshot_incomplete"):
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )


def _patch_preview(monkeypatch, mount_path="/home/testuser"):
    from app.services import server_recreation_service as recreation_module

    async def fake_preview(self, source):
        return SimpleNamespace(
            volume_requirements=[SimpleNamespace(mount_path=mount_path, mode="read_write")]
        )

    monkeypatch.setattr(recreation_module.ServerRecreationService, "preview", fake_preview)


@pytest.mark.asyncio
async def test_restore_binding_without_capacity_is_incomplete(
    db_session, snapshot_world, monkeypatch
):
    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)
    row = await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    binding = row.volume_backups["/home/testuser"]
    binding["max_size_bytes"] = None
    row.volume_backups = {"/home/testuser": binding}
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(row, "volume_backups")
    await db_session.commit()
    check = await db_session.get(ServerSnapshot, created.id, populate_existing=True)
    assert check.volume_backups["/home/testuser"]["max_size_bytes"] is None
    _patch_preview(monkeypatch)
    with pytest.raises(SnapshotError, match="snapshot_incomplete"):
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )


class FailingRestoreService(FakeBackupService):
    async def reserve_restore(
        self, owner_id, backup_id, display_name, max_size_bytes, request_id=None
    ):
        raise BackupError("backup_not_found", 404)


@pytest.mark.asyncio
async def test_restore_reserve_error_maps_to_snapshot_error(
    db_session, snapshot_world, monkeypatch
):
    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)
    service.backup_service = FailingRestoreService()
    _patch_preview(monkeypatch)
    with pytest.raises(SnapshotError, match="backup_not_found") as error:
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )
    assert error.value.status_code == 404


class StuckRestoreService(FakeBackupService):
    async def execute_restore(self, restore_id):
        row = self.restores[restore_id]
        row.status = "in_progress"
        return row


@pytest.mark.asyncio
async def test_restore_incomplete_when_restore_does_not_complete(
    db_session, snapshot_world, monkeypatch
):
    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)
    service.backup_service = StuckRestoreService()
    _patch_preview(monkeypatch)
    with pytest.raises(SnapshotError, match="snapshot_restore_incomplete"):
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )


@pytest.mark.asyncio
async def test_restore_prepare_error_maps_to_snapshot_error(
    db_session, snapshot_world, monkeypatch
):
    from app.services import server_recreation_service as recreation_module
    from app.services.server_recreation_service import ProvenanceError

    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)

    async def failing_prepare(self, request):
        raise ProvenanceError("plan_unavailable", 409)

    _patch_preview(monkeypatch)
    monkeypatch.setattr(recreation_module.ServerRecreationService, "prepare", failing_prepare)
    with pytest.raises(SnapshotError, match="plan_unavailable"):
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )


@pytest.mark.asyncio
async def test_restore_without_driver_is_runtime_unavailable(
    db_session, snapshot_world, monkeypatch
):
    from app.services import server_recreation_service as recreation_module

    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)

    async def fake_prepare(self, request):
        return SimpleNamespace(volume_mounts=request.volume_mounts), uuid4()

    _patch_preview(monkeypatch)
    monkeypatch.setattr(recreation_module.ServerRecreationService, "prepare", fake_prepare)
    service.driver = None
    with pytest.raises(SnapshotError, match="runtime_unavailable") as error:
        await service.restore_snapshot(
            snapshot_world.owner_id,
            snapshot_world.server_id,
            created.id,
            name="x",
            plan_id=snapshot_world.plan_id,
        )
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_restore_dispatch_failure_still_completes(db_session, snapshot_world, monkeypatch):
    from app.services import server_launch_service as launch_module
    from app.services import server_recreation_service as recreation_module

    backup = FakeBackupService()
    service, created = await _ready_snapshot(db_session, snapshot_world, backup)

    def flaky_dispatch(kind, oid):
        if kind == "restore":
            raise RuntimeError("broker down")

    service._dispatch = flaky_dispatch

    async def fake_prepare(self, request):
        return SimpleNamespace(volume_mounts=request.volume_mounts), uuid4()

    async def fake_submit(owner_id, normalized, revision_id):
        return SimpleNamespace(id=uuid4(), status="running")

    _patch_preview(monkeypatch)
    monkeypatch.setattr(recreation_module.ServerRecreationService, "prepare", fake_prepare)
    monkeypatch.setattr(
        launch_module.ServerLaunchService,
        "submit_pinned",
        lambda self, o, n, r: fake_submit(o, n, r),
    )
    service.driver = object()
    outcome = await service.restore_snapshot(
        snapshot_world.owner_id,
        snapshot_world.server_id,
        created.id,
        name="x",
        plan_id=snapshot_world.plan_id,
    )
    assert outcome.status == "running"


@pytest.mark.asyncio
async def test_default_dispatch_swallows_broker_errors(monkeypatch):
    from app.services.server_snapshot_service import _default_dispatch

    def exploding_enqueue(kind, operation_id):
        raise RuntimeError("broker down")

    monkeypatch.setattr("app.tasks.enqueue_volume_recovery", exploding_enqueue)
    _default_dispatch("backup", uuid4())  # must not raise


@pytest.mark.asyncio
async def test_default_dispatch_enqueues(monkeypatch):
    from app.services.server_snapshot_service import _default_dispatch

    calls = []
    monkeypatch.setattr("app.tasks.enqueue_volume_recovery", lambda k, o: calls.append((k, o)))
    oid = uuid4()
    _default_dispatch("restore", oid)
    assert calls == [("restore", str(oid))]
