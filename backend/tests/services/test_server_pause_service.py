# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Pause/resume transitions, billing freeze, and retained reservations."""

from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.container.driver import ContainerDriverError
from app.core.time_utils import utc_now
from app.models.gpu_allocation import GpuAllocation
from app.models.health_check import HealthCheck
from app.models.server import Server
from app.models.server_launch_operation import ServerLaunchOperation
from app.models.server_plan import ServerPlan
from app.models.volume import Volume
from app.services.credit_service import CreditService
from app.services.server_launch_service import LaunchError
from app.services.server_pause_service import ServerPauseService
from app.services.server_termination_service import ServerTerminationService


class FakePauseDriver:
    def __init__(self, server_id, owner_id):
        self.server_id = server_id
        self.owner_id = owner_id
        self.paused = False
        self.running = True
        self.deleted = False
        self.pause_calls = 0
        self.unpause_calls = 0

    async def get_container_info(self, container_id):
        if self.deleted:
            raise ContainerDriverError("gone", 404)
        return {
            "Id": container_id,
            "Image": "sha256:" + "a" * 64,
            "Config": {
                "Labels": {
                    "nukelab.server.id": str(self.server_id),
                    "nukelab.user.id": str(self.owner_id),
                }
            },
            "State": {
                "Running": self.running,
                "Paused": self.paused,
                "Status": "paused" if self.paused else ("running" if self.running else "exited"),
            },
        }

    async def pause_container(self, container_id):
        self.pause_calls += 1
        self.paused = True

    async def unpause_container(self, container_id):
        self.unpause_calls += 1
        self.paused = False

    async def stop_container(self, container_id):
        self.running = False
        self.paused = False

    async def delete_container(self, container_id, force=True):
        self.deleted = True


@pytest_asyncio.fixture
async def paused_server_fixture(db_session, test_user):
    volume_id, server_id = uuid4(), uuid4()
    db_session.add(
        Volume(
            id=volume_id,
            name=f"pause-{volume_id}",
            display_name="Data",
            owner_id=test_user.id,
            size_bytes=0,
            max_size_bytes=1024**3,
            status="active",
        )
    )
    await db_session.flush()
    now = utc_now()
    db_session.add(
        Server(
            id=server_id,
            name="pausable",
            user_id=test_user.id,
            status="running",
            container_id="owned-runtime",
            volume_id=volume_id,
            allocated_cpu=2.0,
            allocated_memory="2g",
            allocated_disk="2g",
            allocated_gpu=1,
            started_at=now - timedelta(hours=4),
            last_activity=now - timedelta(minutes=5),
            expires_at=now + timedelta(hours=2),
        )
    )
    db_session.add(GpuAllocation(server_id=server_id, device="nvidia.com/gpu=0"))
    await db_session.commit()
    return {"owner_id": test_user.id, "server_id": server_id, "volume_id": volume_id}


@pytest.mark.asyncio
async def test_pause_retains_quota_pool_and_gpu_reservations(
    db_session, test_user, paused_server_fixture
):
    from app.services.gpu_allocator import GpuAllocatorService
    from app.services.quota_service import QuotaService
    from app.services.resource_pool_service import ResourcePoolService

    fixture = paused_server_fixture
    driver = FakePauseDriver(fixture["server_id"], fixture["owner_id"])
    server = await ServerPauseService(db_session, driver).pause(
        fixture["server_id"], fixture["owner_id"]
    )
    assert server.status == "paused"
    assert server.paused_at is not None
    assert driver.paused is True and driver.pause_calls == 1
    operation = await db_session.scalar(
        select(ServerLaunchOperation).where(
            ServerLaunchOperation.server_id == fixture["server_id"],
            ServerLaunchOperation.action == "pause",
        )
    )
    assert operation.state == "succeeded"

    quota = await QuotaService(db_session).recalculate_usage(str(fixture["owner_id"]))
    assert quota.usage_servers == 1
    assert quota.usage_cpu == 2.0
    assert quota.usage_gpu == 1

    available = await ResourcePoolService(db_session).get_available_resources()
    assert available["cpu"]["allocated"] == 2.0

    # Reconcile must not reap a paused server's (aged) GPU allocation.
    allocation = await db_session.scalar(
        select(GpuAllocation).where(GpuAllocation.server_id == fixture["server_id"])
    )
    allocation.created_at = utc_now() - timedelta(days=1)
    await db_session.commit()
    await GpuAllocatorService(db_session).reconcile()
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(GpuAllocation)
            .where(GpuAllocation.server_id == fixture["server_id"])
        )
        == 1
    )


@pytest.mark.asyncio
async def test_resume_folds_pause_and_shifts_clocks(db_session, paused_server_fixture):
    fixture = paused_server_fixture
    server = await db_session.get(Server, fixture["server_id"])
    paused_at = utc_now() - timedelta(seconds=3600)
    server.status = "paused"
    server.paused_at = paused_at
    server.paused_seconds = 0.0
    server.expires_at = paused_at + timedelta(seconds=7200)
    server.last_activity = paused_at - timedelta(seconds=600)
    await db_session.commit()

    driver = FakePauseDriver(fixture["server_id"], fixture["owner_id"])
    driver.paused = True
    resumed = await ServerPauseService(db_session, driver).resume(
        fixture["server_id"], fixture["owner_id"]
    )
    assert resumed.status == "running"
    assert resumed.paused_at is None
    assert 3550 < resumed.paused_seconds < 3700
    # Idle/max-runtime clocks froze: at pause the server had 2h of life
    # remaining, and resuming after a 1h pause still shows ~2h remaining.
    remaining = (resumed.expires_at - utc_now()).total_seconds()
    assert 7100 < remaining < 7300
    assert resumed.last_activity > paused_at
    assert driver.paused is False and driver.unpause_calls == 1


@pytest.mark.asyncio
async def test_pause_resume_state_guards(db_session, paused_server_fixture):
    fixture = paused_server_fixture
    driver = FakePauseDriver(fixture["server_id"], fixture["owner_id"])
    with pytest.raises(LaunchError, match="server_not_paused"):
        await ServerPauseService(db_session, driver).resume(
            fixture["server_id"], fixture["owner_id"]
        )
    server = await db_session.get(Server, fixture["server_id"])
    server.status = "stopped"
    server.container_id = None
    await db_session.commit()
    with pytest.raises(LaunchError, match="server_not_running"):
        await ServerPauseService(db_session, driver).pause(
            fixture["server_id"], fixture["owner_id"]
        )


@pytest.mark.asyncio
async def test_stop_from_paused_releases_gpu_and_folds_pause(db_session, paused_server_fixture):
    fixture = paused_server_fixture
    server = await db_session.get(Server, fixture["server_id"])
    server.status = "paused"
    server.paused_at = utc_now() - timedelta(seconds=1800)
    await db_session.commit()

    driver = FakePauseDriver(fixture["server_id"], fixture["owner_id"])
    driver.paused = True
    stopped = await ServerTerminationService(db_session, driver).stop(
        fixture["server_id"], fixture["owner_id"]
    )
    assert stopped.status == "stopped"
    assert stopped.container_id is None
    assert stopped.paused_at is None
    assert stopped.paused_seconds >= 1790
    assert driver.deleted is True
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(GpuAllocation)
            .where(GpuAllocation.server_id == fixture["server_id"])
        )
        == 0
    )


@pytest.mark.asyncio
async def test_billing_reconciliation_excludes_paused_time(db_session, test_user):
    test_user.nuke_balance = 1000
    plan = ServerPlan(id=uuid4(), name="Pause Plan", slug="pause-plan", cost_per_hour=10)
    db_session.add(plan)
    await db_session.flush()
    now = utc_now()
    server = Server(
        id=uuid4(),
        name="billed-paused",
        user_id=test_user.id,
        plan_id=plan.id,
        status="stopped",
        started_at=now - timedelta(hours=3),
        stopped_at=now,
        paused_seconds=3600.0,
        total_cost=0,
    )
    db_session.add(server)
    await db_session.commit()
    # 3h wall clock - 1h paused = 2h billed at 10 NUKE/h.
    charged = await CreditService(db_session).reconcile_server_billing(server, plan)
    assert charged == 20
    assert server.total_cost == 20


@pytest.mark.asyncio
async def test_lifecycle_start_on_paused_resumes_in_place(db_session, paused_server_fixture):
    from app.services.server_lifecycle_service import ServerLifecycleService

    fixture = paused_server_fixture
    server = await db_session.get(Server, fixture["server_id"])
    server.status = "paused"
    server.paused_at = utc_now() - timedelta(seconds=600)
    await db_session.commit()

    driver = FakePauseDriver(fixture["server_id"], fixture["owner_id"])
    driver.paused = True
    result = await ServerLifecycleService(db_session, driver).start(
        fixture["server_id"], owner_id=fixture["owner_id"]
    )
    assert result.status == "running"
    assert driver.unpause_calls == 1
    assert result.paused_seconds >= 590


@pytest.mark.asyncio
async def test_health_check_skips_externally_paused_runtime(db_session, test_user, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.health_check_service import HealthCheckService

    server_id = uuid4()
    db_session.add(
        Server(
            id=server_id,
            name="health-paused",
            user_id=test_user.id,
            status="running",
            container_id="runtime-x",
        )
    )
    await db_session.commit()

    async def info(container_id):
        return {"State": {"Running": True, "Paused": True, "Status": "paused", "Health": {}}}

    driver = SimpleNamespace(get_container_info=AsyncMock(side_effect=info), close=AsyncMock())
    monkeypatch.setattr(
        "app.services.health_check_service.get_fresh_driver",
        AsyncMock(return_value=driver),
    )
    await HealthCheckService(db_session).check_all_containers()
    assert (
        await db_session.scalar(
            select(func.count()).select_from(HealthCheck).where(HealthCheck.server_id == server_id)
        )
        == 0
    )
    stored = await db_session.get(Server, server_id, populate_existing=True)
    assert stored.health_status == "unknown"


@pytest.mark.asyncio
async def test_paused_server_not_health_checked(db_session, test_user):
    from app.services.health_check_service import HealthCheckService

    server_id = uuid4()
    db_session.add(
        Server(
            id=server_id,
            name="db-paused",
            user_id=test_user.id,
            status="paused",
            container_id="runtime-y",
        )
    )
    await db_session.commit()
    await HealthCheckService(db_session).check_all_containers()
    assert (
        await db_session.scalar(
            select(func.count()).select_from(HealthCheck).where(HealthCheck.server_id == server_id)
        )
        == 0
    )
