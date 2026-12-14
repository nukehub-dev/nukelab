# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Onboarding state, starter defaults, and welcome-email wiring tests."""

from datetime import datetime, timedelta
from unittest import mock

import pytest

from app.models.environment_template import EnvironmentTemplate
from app.models.server import Server
from app.models.server_access_token import ServerAccessToken
from app.models.server_plan import ServerPlan
from app.models.user import User


async def _make_plan(db_session, slug, *, starter=False, active=True, roles=("user",)):
    plan = ServerPlan(
        name=slug.title(),
        slug=slug,
        cpu_limit=1.0,
        memory_limit="2g",
        disk_limit="10g",
        is_active=active,
        visible_to_roles=list(roles),
        allow_servers=True,
        is_starter=starter,
    )
    db_session.add(plan)
    await db_session.commit()
    await db_session.refresh(plan)
    return plan


async def _make_env(db_session, slug, *, starter=False, active=True, public=True):
    env = EnvironmentTemplate(
        name=slug.title(),
        slug=slug,
        image="workspace:latest",
        is_active=active,
        is_public=public,
        is_starter=starter,
    )
    db_session.add(env)
    await db_session.commit()
    await db_session.refresh(env)
    return env


@pytest.fixture
async def starter_catalog(db_session):
    plan = await _make_plan(db_session, "smallish", starter=True)
    other_plan = await _make_plan(db_session, "biggy")
    env = await _make_env(db_session, "workspaceish", starter=True)
    other_env = await _make_env(db_session, "otherish")
    return plan, other_plan, env, other_env


class TestStarterDefaults:
    @pytest.mark.asyncio
    async def test_preferences_resolve_starter_ids(self, client, user_token, starter_catalog):
        starter_plan, _, starter_env, _ = starter_catalog
        response = await client.get(
            "/api/preferences/", headers={"Authorization": f"Bearer {user_token}"}
        )
        assert response.status_code == 200
        data = response.json()
        assert data["default_plan"] == str(starter_plan.id)
        assert data["default_environment"] == str(starter_env.id)

    @pytest.mark.asyncio
    async def test_profile_and_me_merge_starter_defaults(self, client, user_token, starter_catalog):
        starter_plan, _, starter_env, _ = starter_catalog
        profile = await client.get(
            "/api/users/me/profile", headers={"Authorization": f"Bearer {user_token}"}
        )
        assert profile.status_code == 200
        assert profile.json()["preferences"]["default_plan"] == str(starter_plan.id)
        assert profile.json()["preferences"]["default_environment"] == str(starter_env.id)

        me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {user_token}"})
        assert me.status_code == 200
        assert me.json()["preferences"]["default_plan"] == str(starter_plan.id)

    @pytest.mark.asyncio
    async def test_stored_slug_normalised_to_id(
        self, client, user_token, test_user, db_session, starter_catalog
    ):
        _, other_plan, _, other_env = starter_catalog
        test_user.preferences = {
            "default_plan": other_plan.slug,
            "default_environment": other_env.slug,
        }
        db_session.add(test_user)
        await db_session.commit()

        response = await client.get(
            "/api/preferences/", headers={"Authorization": f"Bearer {user_token}"}
        )
        assert response.json()["default_plan"] == str(other_plan.id)
        assert response.json()["default_environment"] == str(other_env.id)

    @pytest.mark.asyncio
    async def test_stale_slug_falls_back_to_starter(
        self, client, user_token, test_user, db_session, starter_catalog
    ):
        starter_plan, _, starter_env, _ = starter_catalog
        test_user.preferences = {"default_plan": "retired-plan", "default_environment": "gone"}
        db_session.add(test_user)
        await db_session.commit()

        response = await client.get(
            "/api/preferences/", headers={"Authorization": f"Bearer {user_token}"}
        )
        assert response.json()["default_plan"] == str(starter_plan.id)
        assert response.json()["default_environment"] == str(starter_env.id)

    @pytest.mark.asyncio
    async def test_ambiguous_catalog_without_starter_yields_no_default(
        self, client, user_token, db_session
    ):
        await _make_plan(db_session, "alpha")
        await _make_plan(db_session, "beta")
        await _make_env(db_session, "alpha-env")
        await _make_env(db_session, "beta-env")

        response = await client.get(
            "/api/preferences/", headers={"Authorization": f"Bearer {user_token}"}
        )
        assert response.json()["default_plan"] == ""
        assert response.json()["default_environment"] == ""

    @pytest.mark.asyncio
    async def test_plan_and_environment_dtos_expose_is_starter(
        self, client, user_token, starter_catalog
    ):
        starter_plan, other_plan, starter_env, other_env = starter_catalog
        plans = await client.get("/api/plans/", headers={"Authorization": f"Bearer {user_token}"})
        by_id = {item["id"]: item for item in plans.json()["data"]["items"]}
        assert by_id[str(starter_plan.id)]["is_starter"] is True
        assert by_id[str(other_plan.id)]["is_starter"] is False

        envs = await client.get(
            "/api/environments/", headers={"Authorization": f"Bearer {user_token}"}
        )
        env_by_id = {item["id"]: item for item in envs.json()["data"]["items"]}
        assert env_by_id[str(starter_env.id)]["is_starter"] is True
        assert env_by_id[str(other_env.id)]["is_starter"] is False


class TestOnboardingState:
    @pytest.mark.asyncio
    async def test_fresh_user_defaults_to_unseen(self, client, user_token):
        response = await client.get(
            "/api/preferences/", headers={"Authorization": f"Bearer {user_token}"}
        )
        onboarding = response.json()["onboarding"]
        assert onboarding["seen_at"] is None
        assert onboarding["dismissed_at"] is None
        assert onboarding["checklist"] == {
            "plan": False,
            "environment": False,
            "volume": False,
            "launch": False,
            "open": False,
        }
        assert onboarding["quick_start_accepted"] is False

    @pytest.mark.asyncio
    async def test_onboarding_round_trip_and_merge(self, client, user_token):
        headers = {"Authorization": f"Bearer {user_token}"}
        seen = "2026-01-01T00:00:00"
        first = await client.put(
            "/api/preferences/",
            headers=headers,
            json={"onboarding": {"seen_at": seen, "checklist": {"plan": True}}},
        )
        assert first.status_code == 200
        data = first.json()["onboarding"]
        assert data["seen_at"] == seen
        assert data["checklist"]["plan"] is True
        assert data["checklist"]["launch"] is False

        second = await client.put(
            "/api/preferences/",
            headers=headers,
            json={
                "onboarding": {
                    "checklist": {"launch": True},
                    "dismissed_at": "2026-01-02T00:00:00",
                    "quick_start_accepted": True,
                }
            },
        )
        data = second.json()["onboarding"]
        assert data["checklist"]["plan"] is True
        assert data["checklist"]["launch"] is True
        assert data["seen_at"] == seen
        assert data["dismissed_at"] == "2026-01-02T00:00:00"
        assert data["quick_start_accepted"] is True

        # Reopening clears dismissed_at explicitly while preserving the rest.
        third = await client.put(
            "/api/preferences/",
            headers=headers,
            json={"onboarding": {"dismissed_at": None}},
        )
        data = third.json()["onboarding"]
        assert data["dismissed_at"] is None
        assert data["checklist"]["launch"] is True

        fetched = await client.get("/api/preferences/", headers=headers)
        assert fetched.json()["onboarding"]["checklist"]["plan"] is True

    @pytest.mark.asyncio
    async def test_reset_clears_onboarding_but_keeps_starter_defaults(
        self, client, user_token, starter_catalog
    ):
        starter_plan, _, starter_env, _ = starter_catalog
        headers = {"Authorization": f"Bearer {user_token}"}
        await client.put(
            "/api/preferences/",
            headers=headers,
            json={"onboarding": {"seen_at": "2026-01-01T00:00:00", "checklist": {"open": True}}},
        )
        response = await client.delete("/api/preferences/", headers=headers)
        assert response.status_code == 200
        data = response.json()
        assert data["onboarding"]["seen_at"] is None
        assert data["onboarding"]["checklist"]["open"] is False
        assert data["default_plan"] == str(starter_plan.id)
        assert data["default_environment"] == str(starter_env.id)


class TestWelcomeEmailWiring:
    @pytest.mark.asyncio
    async def test_admin_created_user_enqueues_welcome(self, client, admin_token):
        with mock.patch("app.api.users.enqueue_welcome_email") as enqueue:
            response = await client.post(
                "/api/users/",
                headers={"Authorization": f"Bearer {admin_token}"},
                json={
                    "username": "welcomeduser",
                    "email": "welcomed@example.com",
                    "password": "testpass123",
                },
            )
        assert response.status_code == 201
        enqueue.assert_called_once()
        args, kwargs = enqueue.call_args
        assert args[0] == "welcomed@example.com"
        assert args[1] == "welcomeduser"
        assert args[2] == response.json()["nuke_balance"]

    @pytest.mark.asyncio
    async def test_oauth_autoprovision_enqueues_welcome(self, client, db_session):
        oauth_mock = mock.Mock()
        oauth_mock.exchange_code = mock.AsyncMock(
            return_value={"access_token": "at", "refresh_token": "rt"}
        )
        oauth_mock.get_user_info = mock.AsyncMock(
            return_value={
                "sub": "oauthwelcome1",
                "email": "oauth_welcome@example.com",
                "preferred_username": "oauthwelcome",
            }
        )
        oauth_mock.extract_user_data = mock.Mock(
            return_value={
                "oauth_id": "oauthwelcome1",
                "username": "oauthwelcome",
                "email": "oauth_welcome@example.com",
                "first_name": "OAuth",
                "last_name": "Welcome",
                "extra_profile": {},
                "email_verified": True,
                "provider": "test-provider",
            }
        )
        oauth_mock.get_provider_identifier = mock.Mock(return_value="test-provider")

        real_session = db_session
        orig_add = real_session.add

        def safe_add(instance):
            from app.models.login_event import LoginEvent

            if isinstance(instance, LoginEvent):
                return
            return orig_add(instance)

        with (
            mock.patch("app.services.oauth_service.oauth_service", oauth_mock),
            mock.patch.object(real_session, "add", safe_add),
            mock.patch("app.services.email_service.enqueue_welcome_email") as enqueue,
        ):
            client.cookies.set("oauth_state", "test_state")
            response = await client.get(
                "/api/auth/oauth/callback?code=abc&state=test_state", follow_redirects=False
            )

        assert response.status_code == 307
        enqueue.assert_called_once()
        args, _kwargs = enqueue.call_args
        assert args[0] == "oauth_welcome@example.com"
        assert args[1] == "oauthwelcome"


class TestActivationReport:
    @pytest.mark.asyncio
    async def test_activation_math_and_cohorts(self, client, admin_token, db_session):
        base = datetime(2026, 1, 5, 12, 0, 0)

        async def make_user(username, email, created_at):
            user = User(
                username=username,
                email=email,
                password_hash="x",
                role="user",
                is_active=True,
                is_verified=True,
                created_at=created_at,
            )
            db_session.add(user)
            await db_session.commit()
            await db_session.refresh(user)
            return user

        async def make_server(user, name, started_at):
            server = Server(
                name=name,
                user_id=user.id,
                status="running",
                started_at=started_at,
                created_at=started_at,
            )
            db_session.add(server)
            await db_session.commit()
            await db_session.refresh(server)
            return server

        user1 = await make_user("actone", "act1@example.com", base)
        user2 = await make_user("acttwo", "act2@example.com", base)
        await make_user("actthree", "act3@example.com", base)

        server1 = await make_server(user1, "act-server-1", base + timedelta(hours=2))
        await make_server(user2, "act-server-2", base + timedelta(hours=4))

        db_session.add(
            ServerAccessToken(
                server_id=server1.id,
                user_id=user1.id,
                jti="act-token-1",
                key_id="test",
                expires_at=base + timedelta(hours=3),
            )
        )
        await db_session.commit()

        response = await client.get(
            "/api/admin/analytics/activation",
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 200
        data = response.json()

        # admin_user (fixture, no server) + 3 created users.
        assert data["total_users"] == 4
        assert data["users_with_first_server_started"] == 2
        assert data["percent_with_first_server_started"] == 50.0
        assert data["users_who_opened_a_server"] == 1
        assert data["percent_who_opened_a_server"] == 25.0
        assert data["median_time_to_first_server_seconds"] == pytest.approx(10800.0)
        assert "started_at" in data["definitions"]["started"]

        january = [c for c in data["cohorts"] if c["cohort_month"] == "2026-01"]
        assert len(january) == 1
        cohort = january[0]
        assert cohort["registered_users"] == 3
        assert cohort["started_users"] == 2
        assert cohort["opened_users"] == 1
        assert cohort["started_percent"] == 66.7
        assert cohort["median_time_to_first_server_seconds"] == pytest.approx(10800.0)

    @pytest.mark.asyncio
    async def test_activation_requires_admin(self, client, user_token):
        response = await client.get(
            "/api/admin/analytics/activation",
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code == 403
