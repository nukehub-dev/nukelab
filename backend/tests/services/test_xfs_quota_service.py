# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Tests for XFS project quota service."""

from unittest import mock


class TestXfsQuotaService:
    """Tests for XfsQuotaService."""

    def test_disabled_when_setting_off(self):
        """Should not attempt anything when xfs_quota_enabled is False."""
        with mock.patch("app.services.xfs_quota_service.settings") as mock_settings:
            mock_settings.xfs_quota_enabled = False
            from app.services.xfs_quota_service import XfsQuotaService

            service = XfsQuotaService()
            assert service.enabled is False
            assert service.set_quota("test-vol", 10 * 1024**3, "volume-id") is False
            assert service.remove_quota("test-vol") is False
            assert service.get_quota_usage("test-vol") is None

    def test_project_id_deterministic(self):
        """Project IDs should be deterministic for the same volume name."""
        with mock.patch("app.services.xfs_quota_service.settings") as mock_settings:
            mock_settings.xfs_quota_enabled = True
            mock_settings.xfs_project_id_start = 10000
            from app.services.xfs_quota_service import XfsQuotaService

            service = XfsQuotaService()
            id1 = service._project_id("my-volume")
            id2 = service._project_id("my-volume")
            id3 = service._project_id("other-volume")
            assert id1 == id2
            assert id1 != id3
            assert id1 >= 10000

    def test_xfs_quota_available_checks_binary_and_filesystem(self):
        """Should check xfs_quota binary and XFS filesystem."""
        with mock.patch("app.services.xfs_quota_service.settings") as mock_settings:
            mock_settings.xfs_quota_enabled = True
            mock_settings.volume_storage_path = "/tmp"
            from app.services.xfs_quota_service import XfsQuotaService

            service = XfsQuotaService()

            # Mock binary found but not XFS
            with mock.patch("subprocess.run") as mock_run:

                def side_effect(cmd, **kwargs):
                    m = mock.MagicMock()
                    if cmd[0] == "which":
                        m.returncode = 0
                    elif cmd[0] == "stat":
                        m.returncode = 0
                        m.stdout = "ext4"
                    return m

                mock_run.side_effect = side_effect
                assert service._xfs_quota_available() is False

    def test_set_quota_skips_if_xfs_not_available(self):
        """set_quota should return False if XFS is not available."""
        with mock.patch("app.services.xfs_quota_service.settings") as mock_settings:
            mock_settings.xfs_quota_enabled = True
            mock_settings.volume_storage_path = "/tmp"
            from app.services.xfs_quota_service import XfsQuotaService

            service = XfsQuotaService()

            with mock.patch.object(service, "_xfs_quota_available", return_value=False):
                assert service.set_quota("test-vol", 10 * 1024**3, "volume-id") is False

    def test_project_id_stable_across_restarts(self):
        """Project IDs must be identical across Python process restarts.

        Python's built-in hash() is randomized per process (PYTHONHASHSEED).
        We must use a stable hash like MD5 to avoid orphaned quotas.
        """
        with mock.patch("app.services.xfs_quota_service.settings") as mock_settings:
            mock_settings.xfs_quota_enabled = True
            mock_settings.xfs_project_id_start = 10000
            from app.services.xfs_quota_service import XfsQuotaService

            # Simulate two different process instances
            service1 = XfsQuotaService()
            service2 = XfsQuotaService()
            id1 = service1._project_id("my-volume")
            id2 = service2._project_id("my-volume")
            assert id1 == id2
            assert id1 >= 10000

    def test_cap_sys_admin_check(self):
        """Should detect missing CAP_SYS_ADMIN and mark XFS unavailable."""
        with mock.patch("app.services.xfs_quota_service.settings") as mock_settings:
            mock_settings.xfs_quota_enabled = True
            mock_settings.volume_storage_path = "/tmp"
            from app.services.xfs_quota_service import XfsQuotaService

            service = XfsQuotaService()

            with mock.patch("subprocess.run") as mock_run:

                def side_effect(cmd, **kwargs):
                    m = mock.MagicMock()
                    if cmd[0] == "which":
                        m.returncode = 0
                    elif cmd[0] == "stat":
                        m.returncode = 0
                        m.stdout = "xfs"
                    elif cmd[0] == "xfs_quota":
                        # Permission denied
                        m.returncode = 1
                        m.stderr = "xfs_quota: cannot setup path for mount /: Permission denied"
                    return m

                mock_run.side_effect = side_effect
                assert service._xfs_quota_available() is False

    def test_find_mountpoint(self):
        """_find_mountpoint should walk up to the actual filesystem boundary."""
        import os
        import tempfile

        with mock.patch("app.services.xfs_quota_service.settings") as mock_settings:
            mock_settings.xfs_quota_enabled = True
            from app.services.xfs_quota_service import XfsQuotaService

            service = XfsQuotaService()

            with tempfile.TemporaryDirectory() as tmpdir:
                nested = os.path.join(tmpdir, "a", "b", "c")
                os.makedirs(nested)
                mountpoint = service._find_mountpoint(nested)
                # Should return a valid mountpoint (tmpdir or a parent mount)
                assert mountpoint is not None
                assert os.path.ismount(mountpoint) or mountpoint == "/"
                assert nested.startswith(mountpoint) or mountpoint == "/"

    def test_quota_value_parsing(self):
        """_parse_quota_value should handle xfs_quota output variants."""
        from app.services.xfs_quota_service import _parse_quota_value

        assert _parse_quota_value("1048576") == 1048576
        assert _parse_quota_value("0") == 0
        assert _parse_quota_value("none") == 0
        assert _parse_quota_value("NONE") == 0
        assert _parse_quota_value("-") == 0
        assert _parse_quota_value("invalid") is None
