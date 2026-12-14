# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Volume upload and folder download: guards, caps, traversal and round-trips."""

import hashlib
import io
import tarfile
import uuid as uuid_mod
from unittest import mock

import pytest
import pytest_asyncio

from app.config import settings
from app.models.volume import Volume
from app.services.volume_operation_service import acquire_volume_operations


@pytest_asyncio.fixture
async def transfer_volume(db_session, test_user):
    vol = Volume(
        name=f"transfer-vol-{uuid_mod.uuid4().hex[:8]}",
        display_name="Transfer Volume",
        owner_id=test_user.id,
        size_bytes=0,
        max_size_bytes=10 * 1024 * 1024,
        status="active",
    )
    db_session.add(vol)
    await db_session.commit()
    await db_session.refresh(vol)
    return vol


def _headers(token):
    return {"Authorization": f"Bearer {token}"}


async def _hold_job_writer(db_session, volume_id, owner_id):
    if db_session.in_transaction():
        await db_session.commit()
    async with db_session.begin():
        await acquire_volume_operations(
            db_session,
            volume_ids=[volume_id],
            owner_id=owner_id,
            operation_id=uuid_mod.uuid4(),
            kind="job_writer",
        )


@pytest.mark.asyncio
async def test_upload_happy_path_creates_folders_and_updates_known_size(
    client, user_token, transfer_volume, db_session, tmp_path
):
    base = tmp_path / transfer_volume.name / "_data"
    base.mkdir(parents=True)

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.post(
            f"/api/volumes/{transfer_volume.id}/files",
            headers=_headers(user_token),
            params={"path": "inputs/nested"},
            files={"file": ("data.txt", b"hello upload", "text/plain")},
        )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["name"] == "data.txt"
    assert payload["path"] == "inputs/nested/data.txt"
    assert payload["size_bytes"] == len(b"hello upload")
    target = base / "inputs" / "nested" / "data.txt"
    assert target.read_bytes() == b"hello upload"
    assert not list((base / "inputs" / "nested").glob(".nukelab-upload-*"))

    stored = await db_session.get(Volume, transfer_volume.id, populate_existing=True)
    assert stored.size_bytes == len(b"hello upload")


@pytest.mark.asyncio
async def test_upload_overwrite_replaces_atomically(client, user_token, transfer_volume, tmp_path):
    base = tmp_path / transfer_volume.name / "_data"
    base.mkdir(parents=True)
    (base / "data.txt").write_bytes(b"old")

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.post(
            f"/api/volumes/{transfer_volume.id}/files",
            headers=_headers(user_token),
            files={"file": ("data.txt", b"new content", "text/plain")},
        )

    assert response.status_code == 200
    assert (base / "data.txt").read_bytes() == b"new content"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename",
    ["../evil.txt", "a/b.txt", "a\\b.txt", ".."],
)
async def test_upload_rejects_traversal_filenames(
    client, user_token, transfer_volume, tmp_path, filename
):
    base = tmp_path / transfer_volume.name / "_data"
    base.mkdir(parents=True)

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.post(
            f"/api/volumes/{transfer_volume.id}/files",
            headers=_headers(user_token),
            files={"file": (filename, b"data", "text/plain")},
        )

    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "invalid_filename"
    assert not (tmp_path / "evil.txt").exists()
    assert list(base.iterdir()) == []


@pytest.mark.asyncio
async def test_upload_rejects_traversal_destination_folder(
    client, user_token, transfer_volume, tmp_path
):
    base = tmp_path / transfer_volume.name / "_data"
    base.mkdir(parents=True)

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.post(
            f"/api/volumes/{transfer_volume.id}/files",
            headers=_headers(user_token),
            params={"path": "../outside"},
            files={"file": ("data.txt", b"data", "text/plain")},
        )

    assert response.status_code == 403
    assert not (tmp_path / transfer_volume.name / "outside").exists()


@pytest.mark.asyncio
async def test_upload_over_configured_cap_leaves_no_partial_file(
    client, user_token, transfer_volume, tmp_path, monkeypatch
):
    base = tmp_path / transfer_volume.name / "_data"
    base.mkdir(parents=True)
    monkeypatch.setattr(settings, "volume_file_upload_max_bytes", 5)

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.post(
            f"/api/volumes/{transfer_volume.id}/files",
            headers=_headers(user_token),
            files={"file": ("big.bin", b"0123456789", "application/octet-stream")},
        )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "upload_too_large"
    assert not (base / "big.bin").exists()
    assert list(base.iterdir()) == []


@pytest.mark.asyncio
async def test_upload_over_volume_quota_leaves_no_partial_file(
    client, user_token, db_session, test_user, tmp_path
):
    volume = Volume(
        name=f"quota-vol-{uuid_mod.uuid4().hex[:8]}",
        display_name="Quota Volume",
        owner_id=test_user.id,
        size_bytes=0,
        max_size_bytes=8,
        status="active",
    )
    db_session.add(volume)
    await db_session.commit()
    await db_session.refresh(volume)
    base = tmp_path / volume.name / "_data"
    base.mkdir(parents=True)

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.post(
            f"/api/volumes/{volume.id}/files",
            headers=_headers(user_token),
            files={"file": ("big.bin", b"0123456789", "application/octet-stream")},
        )

    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "volume_quota_exceeded"
    assert not (base / "big.bin").exists()
    assert list(base.iterdir()) == []


@pytest.mark.asyncio
async def test_upload_to_file_destination_conflicts(client, user_token, transfer_volume, tmp_path):
    base = tmp_path / transfer_volume.name / "_data"
    base.mkdir(parents=True)
    (base / "not-a-folder").write_text("x")

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.post(
            f"/api/volumes/{transfer_volume.id}/files",
            headers=_headers(user_token),
            params={"path": "not-a-folder"},
            files={"file": ("data.txt", b"data", "text/plain")},
        )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "destination_not_directory"


@pytest.mark.asyncio
async def test_upload_and_folder_download_blocked_while_job_writer_held(
    client, user_token, transfer_volume, db_session, tmp_path
):
    base = tmp_path / transfer_volume.name / "_data"
    (base / "results").mkdir(parents=True)
    (base / "results" / "out.txt").write_text("done")
    volume_id = transfer_volume.id
    owner_id = transfer_volume.owner_id
    await _hold_job_writer(db_session, volume_id, owner_id)

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        upload = await client.post(
            f"/api/volumes/{volume_id}/files",
            headers=_headers(user_token),
            files={"file": ("new.txt", b"data", "text/plain")},
        )
        download = await client.get(
            f"/api/volumes/{volume_id}/files/download",
            headers=_headers(user_token),
            params={"path": "results"},
        )

    for response in (upload, download):
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == {"code": "volume_busy"}
    assert not (base / "new.txt").exists()


@pytest.mark.asyncio
async def test_folder_download_round_trip_preserves_contents(
    client, user_token, transfer_volume, tmp_path
):
    base = tmp_path / transfer_volume.name / "_data"
    folder = base / "results" / "deep"
    folder.mkdir(parents=True)
    expected = {}
    for relative, content in [
        ("results/top.txt", b"top level"),
        ("results/deep/blob.bin", bytes(range(256))),
    ]:
        path = base / relative
        path.write_bytes(content)
        expected[f"results/{relative.split('/', 1)[1]}"] = hashlib.sha256(content).hexdigest()

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.get(
            f"/api/volumes/{transfer_volume.id}/files/download",
            headers=_headers(user_token),
            params={"path": "results"},
        )

    assert response.status_code == 200, response.text
    disposition = response.headers.get("content-disposition", "")
    assert disposition.startswith("attachment")
    assert "results.tar.gz" in disposition

    with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
        names = {member.name.rstrip("/") for member in archive.getmembers()}
        assert "results" in names
        for arcname, digest in expected.items():
            extracted = archive.extractfile(arcname)
            assert extracted is not None
            assert hashlib.sha256(extracted.read()).hexdigest() == digest


@pytest.mark.asyncio
async def test_folder_download_rejects_files_and_missing_paths(
    client, user_token, transfer_volume, tmp_path
):
    base = tmp_path / transfer_volume.name / "_data"
    base.mkdir(parents=True)
    (base / "file.txt").write_text("x")

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        file_response = await client.get(
            f"/api/volumes/{transfer_volume.id}/files/download",
            headers=_headers(user_token),
            params={"path": "file.txt"},
        )
        missing_response = await client.get(
            f"/api/volumes/{transfer_volume.id}/files/download",
            headers=_headers(user_token),
            params={"path": "missing"},
        )

    assert file_response.status_code == 400
    assert file_response.json()["detail"]["code"] == "not_a_directory"
    assert missing_response.status_code == 404


@pytest.mark.asyncio
async def test_folder_download_caps_entries_and_bytes(
    client, user_token, transfer_volume, tmp_path, monkeypatch
):
    base = tmp_path / transfer_volume.name / "_data"
    folder = base / "results"
    folder.mkdir(parents=True)
    (folder / "out.txt").write_bytes(b"0123456789")

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        monkeypatch.setattr(settings, "volume_folder_download_max_bytes", 5)
        too_big = await client.get(
            f"/api/volumes/{transfer_volume.id}/files/download",
            headers=_headers(user_token),
            params={"path": "results"},
        )
        monkeypatch.setattr(settings, "volume_folder_download_max_bytes", 1024)
        monkeypatch.setattr(settings, "volume_folder_download_max_entries", 1)
        too_many = await client.get(
            f"/api/volumes/{transfer_volume.id}/files/download",
            headers=_headers(user_token),
            params={"path": "results"},
        )

    for response in (too_big, too_many):
        assert response.status_code == 413, response.text
        assert response.json()["detail"]["code"] == "folder_download_too_large"


@pytest.mark.asyncio
async def test_folder_download_rejects_symlink_escaping_volume(
    client, user_token, transfer_volume, tmp_path
):
    base = tmp_path / transfer_volume.name / "_data"
    folder = base / "results"
    folder.mkdir(parents=True)
    outside = tmp_path / "outside-secret.txt"
    outside.write_text("secret")
    try:
        (folder / "link.txt").symlink_to(outside)
    except OSError:
        pytest.skip("symlinks unavailable")

    with mock.patch("app.api.volumes.VOLUME_STORAGE_PATH", str(tmp_path)):
        response = await client.get(
            f"/api/volumes/{transfer_volume.id}/files/download",
            headers=_headers(user_token),
            params={"path": "results"},
        )

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "unsafe_archive_path"
    assert b"secret" not in response.content
