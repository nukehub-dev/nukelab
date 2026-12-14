# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Tests for User Preferences API endpoints."""

import pytest


class TestPreferencesDefaults:
    """Default preferences retrieval tests."""

    @pytest.mark.asyncio
    async def test_get_default_preferences(self, client, test_user, user_token):
        """Fresh user should have sensible default preferences."""
        response = await client.get(
            "/api/preferences/", headers={"Authorization": f"Bearer {user_token}"}
        )

        assert response.status_code == 200
        data = response.json()
        assert data["theme"] == "default"
        assert data["accent_color"] is None
        assert data["oled_mode"] is False
        assert data["sidebar_collapsed"] is False
        assert data["sidebar_pinned"] is True
        # Notification defaults use the events-list shape the service reads,
        # with in-app-only channels and no legacy email/web shape.
        notifications = data["notifications"]
        assert set(notifications) == {"events", "webhook_url"}
        events = {entry["event"]: entry["channels"] for entry in notifications["events"]}
        for key in (
            "batch_job_completed",
            "batch_job_cancelled",
            "volume_recovery_completed",
            "volume_recovery_failed",
            "queue_expired",
            "schedule_run",
        ):
            assert events[key] == {
                "email": False,
                "webhook": False,
                "in_app": True,
                "push": False,
            }
        assert "queue_position" not in events
        assert "server_backup_completed" not in events


class TestPreferencesUpdate:
    """Preferences modification tests."""

    @pytest.mark.asyncio
    async def test_update_theme_and_accent(self, client, user_token):
        """User should be able to change theme and accent color."""
        response = await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={
                "theme": "ocean",
                "accent_color": "oklch(0.6 0.15 233.7)",
                "oled_mode": True,
                "sidebar_collapsed": True,
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["theme"] == "ocean"
        assert data["accent_color"] == "oklch(0.6 0.15 233.7)"
        assert data["oled_mode"] is True
        assert data["sidebar_collapsed"] is True

    @pytest.mark.asyncio
    async def test_all_valid_themes_accepted(self, client, user_token):
        """All 8 curated themes should be valid."""
        valid_themes = [
            "default",
            "graphite",
            "ocean",
            "amber",
            "github",
            "nord",
            "everforest",
            "rosepine",
        ]

        for theme in valid_themes:
            response = await client.put(
                "/api/preferences/",
                headers={"Authorization": f"Bearer {user_token}"},
                json={"theme": theme},
            )
            assert response.status_code == 200, f"Theme '{theme}' should be valid"

    @pytest.mark.asyncio
    async def test_update_idle_shutdown_timeout_clamped(self, client, user_token):
        """idle_shutdown_timeout should be clamped between 5 and 240."""
        response = await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"idle_shutdown_timeout": 1},
        )
        assert response.status_code == 200
        assert response.json()["idle_shutdown_timeout"] == 5

        response = await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"idle_shutdown_timeout": 300},
        )
        assert response.status_code == 200
        assert response.json()["idle_shutdown_timeout"] == 240

    @pytest.mark.asyncio
    async def test_update_max_server_runtime_clamped(self, client, user_token):
        """max_server_runtime should be clamped between 30 and 4320 minutes."""
        response = await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"max_server_runtime": 5},
        )
        assert response.status_code == 200
        assert response.json()["max_server_runtime"] == 30

        response = await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"max_server_runtime": 9999},
        )
        assert response.status_code == 200
        assert response.json()["max_server_runtime"] == 4320

    @pytest.mark.asyncio
    async def test_update_max_server_runtime_enabled(self, client, user_token):
        """max_server_runtime_enabled should toggle the runtime limit."""
        response = await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"max_server_runtime_enabled": False},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["max_server_runtime_enabled"] is False
        assert "max_server_runtime" in data

        response = await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"max_server_runtime_enabled": True},
        )
        assert response.status_code == 200
        assert response.json()["max_server_runtime_enabled"] is True

    @pytest.mark.asyncio
    async def test_partial_update(self, client, user_token):
        """Updating only some fields should preserve others."""
        response = await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"theme": "github"},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["theme"] == "github"
        assert data["language"] == "en"  # default preserved


class TestPreferencesReset:
    """Preferences reset tests."""

    @pytest.mark.asyncio
    async def test_reset_preferences(self, client, user_token):
        """Reset should restore all defaults."""
        await client.put(
            "/api/preferences/",
            headers={"Authorization": f"Bearer {user_token}"},
            json={"theme": "ocean", "sidebar_collapsed": True},
        )

        response = await client.delete(
            "/api/preferences/", headers={"Authorization": f"Bearer {user_token}"}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["theme"] == "default"
        assert data["sidebar_collapsed"] is False


class TestPreferencesDefaultsEndpoint:
    """GET /api/preferences/defaults tests."""

    @pytest.mark.asyncio
    async def test_get_default_prefs(self, client, user_token):
        """Should return default preferences without auth."""
        response = await client.get("/api/preferences/defaults")
        assert response.status_code == 200
        data = response.json()
        assert data["theme"] == "default"
        assert data["idle_shutdown_enabled"] is True
        assert data["max_server_runtime_enabled"] is True
