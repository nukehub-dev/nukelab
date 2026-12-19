# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""HTTP contracts for pause/resume and bounded log downloads."""

from unittest import mock
from uuid import uuid4

import pytest

from app.api.servers import spawner
from app.container.driver import ContainerDriverError
from app.models.server import Server


class FakeDriver:
    def __init__(self, server_id, owner_id):
        self.server_id = server_id
        self.owner_id = owner_id
        self.paused = False

    async def get_container_info(self, container_id):
        return {
            "Id": container_id,
            "Config": {
                "Labels": {
                    "nukelab.server.id": str(self.server_id),
                    "nukelab.user.id": str(self.owner_id),
                }
            },
            "State": {"Running": True, "Paused": self.paused},
        }

    async def pause_container(self, container_id):
        self.paused = True

    async def unpause_container(self, container_id):
        self.paused = False


@pytest.mark.asyncio
async def test_pause_and_resume_routes(client, user_token, test_user, db_session):
    server = Server(
        name="pause-api",
        user_id=test_user.id,
        status="running",
        container_id="cid-pause",
    )
    db_session.add(server)
    await db_session.commit()
    driver = FakeDriver(server.id, test_user.id)
    with mock.patch("app.api.servers.get_driver", mock.AsyncMock(return_value=driver)):
        paused = await client.post(
            f"/api/servers/{server.id}/pause",
            headers={"Authorization": f"Bearer {user_token}"},
            json={},
        )
        assert paused.status_code == 200
        assert paused.json()["status"] == "paused"
        assert driver.paused is True

        resumed = await client.post(
            f"/api/servers/{server.id}/resume",
            headers={"Authorization": f"Bearer {user_token}"},
            json={},
        )
        assert resumed.status_code == 200
        assert resumed.json()["status"] == "running"
        assert driver.paused is False


@pytest.mark.asyncio
async def test_pause_rejects_stopped_server(client, user_token, test_user, db_session):
    server = Server(name="pause-stopped", user_id=test_user.id, status="stopped")
    db_session.add(server)
    await db_session.commit()
    driver = FakeDriver(server.id, test_user.id)
    with mock.patch("app.api.servers.get_driver", mock.AsyncMock(return_value=driver)):
        response = await client.post(
            f"/api/servers/{server.id}/pause",
            headers={"Authorization": f"Bearer {user_token}"},
            json={},
        )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "server_not_running"


@pytest.mark.asyncio
async def test_snapshot_create_refuses_running_server(client, user_token, test_user, db_session):
    from app.models.server_plan import ServerPlan

    plan = ServerPlan(
        id=uuid4(),
        name="Snap HTTP Plan",
        slug=f"snap-http-{uuid4().hex[:8]}",
        cpu_limit=1.0,
        memory_limit="1g",
        disk_limit="1g",
        gpu_limit=0,
        allow_snapshots=True,
    )
    server = Server(
        name="snap-http",
        user_id=test_user.id,
        plan_id=plan.id,
        status="running",
        container_id="cid-snap",
    )
    db_session.add_all([plan, server])
    await db_session.commit()
    response = await client.post(
        f"/api/servers/{server.id}/snapshots",
        headers={"Authorization": f"Bearer {user_token}"},
        json={},
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "server_not_offline"


@pytest.mark.asyncio
async def test_server_log_download_attachment(client, user_token, test_user, db_session):
    server = Server(name="dl-srv", user_id=test_user.id, status="running", container_id="cid-dl")
    db_session.add(server)
    await db_session.commit()
    mock_client = mock.AsyncMock()
    mock_client.get_container_logs = mock.AsyncMock(return_value="line one\nline two")
    original = spawner.container_client
    spawner.container_client = mock_client
    try:
        response = await client.get(
            f"/api/servers/{server.id}/logs/download?tail=5",
            headers={"Authorization": f"Bearer {user_token}"},
        )
    finally:
        spawner.container_client = original
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert response.headers["content-disposition"] == (
        f'attachment; filename="server-{server.id}-logs.txt"'
    )
    assert response.text == "line one\nline two"
    kwargs = mock_client.get_container_logs.await_args.kwargs
    assert kwargs["tail"] == 5


@pytest.mark.asyncio
async def test_server_log_download_bounds(client, user_token, test_user, db_session):
    server = Server(name="dl-bounds", user_id=test_user.id, status="running", container_id="cid-b")
    db_session.add(server)
    await db_session.commit()
    for tail in ("0", "100001"):
        response = await client.get(
            f"/api/servers/{server.id}/logs/download?tail={tail}",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code == 422


@pytest.mark.asyncio
async def test_server_log_download_404_on_missing_container(
    client, user_token, test_user, db_session
):
    server = Server(name="dl-404", user_id=test_user.id, status="running", container_id="cid-gone")
    db_session.add(server)
    await db_session.commit()
    mock_client = mock.AsyncMock()
    mock_client.get_container_logs = mock.AsyncMock(side_effect=ContainerDriverError("gone", 404))
    original = spawner.container_client
    spawner.container_client = mock_client
    try:
        response = await client.get(
            f"/api/servers/{server.id}/logs/download",
            headers={"Authorization": f"Bearer {user_token}"},
        )
    finally:
        spawner.container_client = original
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_job_log_download(client, user_token, test_user, db_session):
    from app.models.batch_job import BatchJob, BatchJobLog
    from app.models.environment_revision import EnvironmentRevision
    from app.models.environment_template import EnvironmentTemplate
    from app.models.server_plan import ServerPlan
    from app.models.volume import Volume

    template = EnvironmentTemplate(
        name=f"Dl env {uuid4().hex[:8]}",
        slug=f"dl-env-{uuid4().hex[:8]}",
        image="registry.example.test/dl:1",
        is_public=True,
        is_active=True,
    )
    db_session.add(template)
    await db_session.flush()
    revision = EnvironmentRevision(
        template_id=template.id,
        fingerprint=uuid4().hex * 2,
        template_fingerprint=uuid4().hex * 2,
        portable_fingerprint=None,
        configuration={"image": template.image},
        runtime_identity={
            "requested_reference": template.image,
            "local_id": "sha256:" + "a" * 64,
            "repository_digests": [],
            "os": "linux",
            "architecture": "amd64",
            "registry_verified": False,
        },
        revoked=False,
    )
    plan = ServerPlan(
        id=uuid4(),
        name=f"Dl plan {uuid4().hex[:8]}",
        slug=f"dl-plan-{uuid4().hex[:8]}",
        cpu_limit=1.0,
        memory_limit="1g",
        disk_limit="1g",
        gpu_limit=0,
        cost_per_hour=0,
        allow_batch_jobs=True,
        is_active=True,
        is_public=True,
        visible_to_roles=["user"],
    )
    volume = Volume(
        id=uuid4(),
        name=f"jobdl-{uuid4().hex[:8]}",
        display_name="Job Data",
        owner_id=test_user.id,
        size_bytes=1,
        max_size_bytes=1024**3,
        status="active",
        visibility="private",
    )
    db_session.add_all([revision, plan, volume])
    await db_session.flush()
    job = BatchJob(
        id=uuid4(),
        user_id=test_user.id,
        name="dl-job",
        idempotency_key_hash=uuid4().hex * 2,
        request_fingerprint=uuid4().hex * 2,
        revision_id=revision.id,
        plan_id=plan.id,
        volume_id=volume.id,
        argv=["echo", "hi"],
        max_runtime_seconds=600,
        state="succeeded",
        revision_snapshot={},
        plan_snapshot={},
        volume_snapshot={},
        fencing_token=uuid4(),
    )
    db_session.add(job)
    await db_session.flush()
    db_session.add(
        BatchJobLog(job_id=job.id, text="alpha\nbeta\ngamma", size_bytes=16, truncated=False)
    )
    await db_session.commit()

    response = await client.get(
        f"/api/jobs/{job.id}/logs/download",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert response.status_code == 200
    assert response.headers["content-disposition"] == (
        f'attachment; filename="job-{job.id}-logs.txt"'
    )
    assert response.text == "alpha\nbeta\ngamma"

    tailed = await client.get(
        f"/api/jobs/{job.id}/logs/download?tail=2",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert tailed.status_code == 200
    assert tailed.text == "beta\ngamma"

    out_of_bounds = await client.get(
        f"/api/jobs/{job.id}/logs/download?tail=0",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert out_of_bounds.status_code == 422

    foreign = await client.get(
        f"/api/jobs/{uuid4()}/logs/download",
        headers={"Authorization": f"Bearer {user_token}"},
    )
    assert foreign.status_code == 404
