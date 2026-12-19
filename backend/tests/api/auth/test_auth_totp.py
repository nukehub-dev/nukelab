# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""TOTP two-factor authentication: enrollment, login challenge, policy."""

import time
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.config import settings
from app.core import token_signing
from app.core.token_encryption import decrypt_token
from app.core.totp import totp_code
from app.models.activity_log import ActivityLog
from app.models.user import User
from app.models.user_recovery_code import UserRecoveryCode


def _code(secret: str, offset_steps: int = 0) -> str:
    return totp_code(secret, timestamp=time.time() + offset_steps * 30)


def _wrong_code(secret: str) -> str:
    valid = {_code(secret, offset) for offset in (-2, -1, 0, 1, 2)}
    for candidate in ("000000", "111111", "123456", "654321", "999999"):
        if candidate not in valid:
            return candidate
    raise AssertionError("no wrong-code candidate")  # pragma: no cover


async def _enroll(client, token):
    response = await client.post(
        "/api/auth/2fa/enroll",
        json={},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert len(data["secret"]) == 32
    assert data["secret"] in data["otpauth_uri"]
    assert len(data["recovery_codes"]) == 8
    return data


async def _enable(client, token) -> dict:
    enrolled = await _enroll(client, token)
    confirm = await client.post(
        "/api/auth/2fa/confirm",
        json={"code": _code(enrolled["secret"])},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["enabled"] is True
    return enrolled


async def _login_pending(client, username, password):
    response = await client.post(
        "/api/auth/login", data={"username": username, "password": password}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["requires_2fa"] is True
    assert "access_token" not in data
    return data


@pytest.fixture(autouse=True)
def _restore_admin_policy():
    original = settings.auth_require_2fa_for_admins
    yield
    settings.auth_require_2fa_for_admins = original


class TestEnrollment:
    @pytest.mark.asyncio
    async def test_status_starts_disabled(self, client, user_token):
        response = await client.get(
            "/api/auth/2fa/status", headers={"Authorization": f"Bearer {user_token}"}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["enabled"] is False
        assert body["pending_enrollment"] is False
        assert body["recovery_codes_remaining"] == 0
        assert body["has_password"] is True

    @pytest.mark.asyncio
    async def test_enroll_requires_auth_and_stores_only_ciphertext(
        self, client, db_session, test_user, user_token
    ):
        unauthenticated = await client.post("/api/auth/2fa/enroll", json={})
        assert unauthenticated.status_code == 401

        enrolled = await _enroll(client, user_token)
        await db_session.refresh(test_user)
        assert test_user.totp_secret_encrypted != enrolled["secret"]
        assert decrypt_token(test_user.totp_secret_encrypted) == enrolled["secret"]
        assert test_user.totp_enabled is False
        assert test_user.totp_enabled_at is None

        rows = (await db_session.execute(select(UserRecoveryCode))).scalars().all()
        assert len(rows) == 8
        assert all(len(row.code_hash) == 64 for row in rows)
        assert all(row.used_at is None for row in rows)
        plaintext = {r.replace("-", "").upper() for r in enrolled["recovery_codes"]}
        assert {row.code_hash for row in rows}.isdisjoint(plaintext)

    @pytest.mark.asyncio
    async def test_confirm_wrong_then_correct_code(self, client, db_session, test_user, user_token):
        enrolled = await _enroll(client, user_token)
        wrong = await client.post(
            "/api/auth/2fa/confirm",
            json={"code": _wrong_code(enrolled["secret"])},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert wrong.status_code == 400
        await db_session.refresh(test_user)
        assert test_user.totp_enabled is False

        confirm = await client.post(
            "/api/auth/2fa/confirm",
            json={"code": _code(enrolled["secret"])},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert confirm.status_code == 200
        assert confirm.json()["enabled"] is True
        await db_session.refresh(test_user)
        assert test_user.totp_enabled is True
        assert test_user.totp_enabled_at is not None
        assert test_user.totp_last_step is not None

        replay = await client.post(
            "/api/auth/2fa/confirm",
            json={"code": _code(enrolled["secret"])},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert replay.status_code == 400

    @pytest.mark.asyncio
    async def test_audit_rows_for_enroll_and_confirm(
        self, client, db_session, test_user, user_token
    ):
        await _enable(client, user_token)
        rows = (
            (
                await db_session.execute(
                    select(ActivityLog).where(
                        ActivityLog.action.in_(["totp.enroll", "totp.confirm"])
                    )
                )
            )
            .scalars()
            .all()
        )
        assert {row.action for row in rows} == {"totp.enroll", "totp.confirm"}
        assert all(str(row.actor_id) == str(test_user.id) for row in rows)


class TestLoginChallenge:
    @pytest.mark.asyncio
    async def test_happy_path_issues_full_session(self, client, test_user, user_token):
        enrolled = await _enable(client, user_token)
        pending = await _login_pending(client, test_user.username, "testpass123")
        assert pending["mode"] == "challenge"
        assert pending["setup_required"] is False

        verify = await client.post(
            "/api/auth/2fa/verify",
            json={
                "pending_token": pending["pending_token"],
                "code": _code(enrolled["secret"], 1),
            },
        )
        assert verify.status_code == 200, verify.text
        access_token = verify.json()["access_token"]
        me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})
        assert me.status_code == 200
        assert me.json()["totp_enabled"] is True

    @pytest.mark.asyncio
    async def test_wrong_code_and_replay_rejected(self, client, db_session, test_user, user_token):
        enrolled = await _enable(client, user_token)
        pending = await _login_pending(client, test_user.username, "testpass123")

        wrong = await client.post(
            "/api/auth/2fa/verify",
            json={
                "pending_token": pending["pending_token"],
                "code": _wrong_code(enrolled["secret"]),
            },
        )
        assert wrong.status_code == 401
        assert "access_token" not in wrong.json()

        code = _code(enrolled["secret"], 1)
        ok = await client.post(
            "/api/auth/2fa/verify",
            json={"pending_token": pending["pending_token"], "code": code},
        )
        assert ok.status_code == 200

        pending2 = await _login_pending(client, test_user.username, "testpass123")
        replay = await client.post(
            "/api/auth/2fa/verify",
            json={"pending_token": pending2["pending_token"], "code": code},
        )
        assert replay.status_code == 401

        failures = (
            (
                await db_session.execute(
                    select(ActivityLog).where(ActivityLog.action == "totp.verify_failed")
                )
            )
            .scalars()
            .all()
        )
        assert len(failures) >= 2

    @pytest.mark.asyncio
    async def test_recovery_code_single_use(self, client, test_user, user_token):
        enrolled = await _enable(client, user_token)
        recovery = enrolled["recovery_codes"][0]

        pending = await _login_pending(client, test_user.username, "testpass123")
        verify = await client.post(
            "/api/auth/2fa/verify",
            json={
                "pending_token": pending["pending_token"],
                "code": recovery.lower().replace("-", ""),
            },
        )
        assert verify.status_code == 200, verify.text
        access_token = verify.json()["access_token"]

        status = await client.get(
            "/api/auth/2fa/status", headers={"Authorization": f"Bearer {access_token}"}
        )
        assert status.json()["recovery_codes_remaining"] == 7

        pending2 = await _login_pending(client, test_user.username, "testpass123")
        reuse = await client.post(
            "/api/auth/2fa/verify",
            json={"pending_token": pending2["pending_token"], "code": recovery},
        )
        assert reuse.status_code == 401

    @pytest.mark.asyncio
    async def test_pending_token_tamper_expiry_and_misuse(self, client, test_user, user_token):
        await _enable(client, user_token)
        pending = await _login_pending(client, test_user.username, "testpass123")
        token = pending["pending_token"]

        me = await client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
        assert me.status_code == 401
        status = await client.get(
            "/api/auth/2fa/status", headers={"Authorization": f"Bearer {token}"}
        )
        assert status.status_code == 401

        tampered = await client.post(
            "/api/auth/2fa/verify", json={"pending_token": token + "x", "code": "123456"}
        )
        assert tampered.status_code == 401

        as_pending = await client.post(
            "/api/auth/2fa/verify", json={"pending_token": user_token, "code": "123456"}
        )
        assert as_pending.status_code == 401

        expired = token_signing.create_access_token(
            {
                "sub": test_user.username,
                "role": test_user.role,
                "purpose": "totp_pending",
                "totp_mode": "challenge",
            },
            expires_delta=timedelta(minutes=-1),
        )
        expired_resp = await client.post(
            "/api/auth/2fa/verify", json={"pending_token": expired, "code": "123456"}
        )
        assert expired_resp.status_code == 401


class TestDisable:
    @pytest.mark.asyncio
    async def test_disable_requires_correct_password(
        self, client, db_session, test_user, user_token
    ):
        await _enable(client, user_token)

        no_password = await client.request(
            "DELETE",
            "/api/auth/2fa",
            json={},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert no_password.status_code == 400

        wrong = await client.request(
            "DELETE",
            "/api/auth/2fa",
            json={"password": "not-the-password"},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert wrong.status_code == 400
        await db_session.refresh(test_user)
        assert test_user.totp_enabled is True

        disabled = await client.request(
            "DELETE",
            "/api/auth/2fa",
            json={"password": "testpass123"},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert disabled.status_code == 200, disabled.text
        await db_session.refresh(test_user)
        assert test_user.totp_enabled is False
        assert test_user.totp_secret_encrypted is None
        rows = (await db_session.execute(select(UserRecoveryCode))).scalars().all()
        assert rows == []

        login = await client.post(
            "/api/auth/login",
            data={"username": test_user.username, "password": "testpass123"},
        )
        assert login.status_code == 200
        assert "access_token" in login.json()
        assert "requires_2fa" not in login.json()

    @pytest.mark.asyncio
    async def test_disable_when_not_set_up(self, client, user_token):
        response = await client.request(
            "DELETE",
            "/api/auth/2fa",
            json={"password": "testpass123"},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code == 400


class TestAdminPolicy:
    @pytest.mark.asyncio
    async def test_setup_required_flow_never_locks_out_admin(self, client, db_session, admin_user):
        settings.auth_require_2fa_for_admins = True

        pending = await _login_pending(client, admin_user.username, "adminpass123")
        assert pending["setup_required"] is True
        assert pending["mode"] == "setup_required"
        pending_token = pending["pending_token"]

        verify = await client.post(
            "/api/auth/2fa/verify", json={"pending_token": pending_token, "code": "123456"}
        )
        assert verify.status_code == 401

        enroll = await client.post("/api/auth/2fa/enroll", json={"pending_token": pending_token})
        assert enroll.status_code == 200, enroll.text
        enrolled = enroll.json()

        bad_confirm = await client.post(
            "/api/auth/2fa/confirm",
            json={"pending_token": pending_token, "code": _wrong_code(enrolled["secret"])},
        )
        assert bad_confirm.status_code == 400

        confirm = await client.post(
            "/api/auth/2fa/confirm",
            json={"pending_token": pending_token, "code": _code(enrolled["secret"])},
        )
        assert confirm.status_code == 200, confirm.text
        access_token = confirm.json()["access_token"]

        blocked = await client.request(
            "DELETE",
            "/api/auth/2fa",
            json={"password": "adminpass123"},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert blocked.status_code == 403

        pending2 = await _login_pending(client, admin_user.username, "adminpass123")
        assert pending2["mode"] == "challenge"
        verify2 = await client.post(
            "/api/auth/2fa/verify",
            json={
                "pending_token": pending2["pending_token"],
                "code": _code(enrolled["secret"], 1),
            },
        )
        assert verify2.status_code == 200

    @pytest.mark.asyncio
    async def test_policy_does_not_gate_non_admin_login(self, client, test_user):
        settings.auth_require_2fa_for_admins = True
        login = await client.post(
            "/api/auth/login",
            data={"username": test_user.username, "password": "testpass123"},
        )
        assert login.status_code == 200
        assert "access_token" in login.json()


class TestOAuthOnlyUser:
    async def _oauth_user(self, db_session):
        from app.api.auth import create_access_token

        user = User(
            username="oauthonly",
            email="oauth-only@example.com",
            password_hash=None,
            oauth_provider="https://idp.example.com",
            oauth_id="oauth-sub-1",
            role="user",
            is_active=True,
            is_verified=True,
            nuke_balance=100,
        )
        db_session.add(user)
        await db_session.commit()
        await db_session.refresh(user)
        token = create_access_token(data={"sub": user.username, "role": user.role})
        return user, token

    @pytest.mark.asyncio
    async def test_oauth_only_enrolls_and_disables_with_code(self, client, db_session):
        user, token = await self._oauth_user(db_session)

        status = await client.get(
            "/api/auth/2fa/status", headers={"Authorization": f"Bearer {token}"}
        )
        assert status.json()["has_password"] is False

        login = await client.post(
            "/api/auth/login", data={"username": user.username, "password": "whatever123"}
        )
        assert login.status_code == 401

        enrolled = await _enable(client, token)
        await db_session.refresh(user)
        assert user.totp_enabled is True

        password_attempt = await client.request(
            "DELETE",
            "/api/auth/2fa",
            json={"password": "whatever123"},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert password_attempt.status_code == 400

        disabled = await client.request(
            "DELETE",
            "/api/auth/2fa",
            json={"code": _code(enrolled["secret"], 1)},
            headers={"Authorization": f"Bearer {token}"},
        )
        assert disabled.status_code == 200, disabled.text
        await db_session.refresh(user)
        assert user.totp_enabled is False


class TestVerifyRateLimiterPattern:
    """The 5/minute slowapi pattern behind /2fa/verify.

    The test container runs with RATE_LIMIT_ENABLED=false (the conditional
    wrapper then no-ops every decorator, as for the other auth endpoints),
    and slowapi enforces through its middleware, so assert the limit
    registration produced by the same wrapper + limit string the endpoint
    uses rather than hammering HTTP calls.
    """

    def test_five_per_minute_limit_registers(self, monkeypatch):
        from app.api.auth import _ConditionalLimiter
        from app.config import settings as app_settings

        monkeypatch.setattr(app_settings, "rate_limit_enabled", True)
        wrapper = _ConditionalLimiter(key_func=lambda request: "test-client")

        @wrapper.limit("5/minute")
        async def dummy(request):  # pragma: no cover - registration only
            return "ok"

        registered = [
            limit for limits in wrapper._limiter._route_limits.values() for limit in limits
        ]
        assert registered
        assert any(str(limit.limit) == "5 per 1 minute" for limit in registered)


class TestTwoFactorServiceEdges:
    """Service-level failure branches the HTTP flows do not reach."""

    @pytest.mark.asyncio
    async def test_decode_pending_token_rejects_unknown_mode_and_missing_subject(self):
        import jwt as pyjwt

        from app.services.two_factor_service import (
            MODE_CHALLENGE,
            PENDING_PURPOSE,
            TwoFactorService,
        )

        bogus_mode = token_signing.create_access_token(
            {"sub": "someone", "purpose": PENDING_PURPOSE, "totp_mode": "bogus"},
            expires_delta=timedelta(minutes=5),
        )
        with pytest.raises(pyjwt.InvalidTokenError, match="Unknown two-factor pending mode"):
            TwoFactorService.decode_pending_token(bogus_mode)

        no_subject = token_signing.create_access_token(
            {"sub": "", "purpose": PENDING_PURPOSE, "totp_mode": MODE_CHALLENGE},
            expires_delta=timedelta(minutes=5),
        )
        with pytest.raises(pyjwt.InvalidTokenError, match="missing subject"):
            TwoFactorService.decode_pending_token(no_subject)

    @pytest.mark.asyncio
    async def test_resolve_pending_user_rejects_inactive_and_unknown(self, db_session, test_user):
        from fastapi import HTTPException

        from app.services.two_factor_service import TwoFactorService

        service = TwoFactorService(db_session)
        token = service.create_pending_token(test_user, "challenge")
        test_user.is_active = False
        await db_session.commit()
        with pytest.raises(HTTPException) as raised:
            await service.resolve_pending_user(token)
        assert raised.value.status_code == 401

        ghost = token_signing.create_access_token(
            {"sub": "no-such-user", "purpose": "totp_pending", "totp_mode": "challenge"},
            expires_delta=timedelta(minutes=5),
        )
        with pytest.raises(HTTPException) as raised:
            await service.resolve_pending_user(ghost)
        assert raised.value.status_code == 401

    @pytest.mark.asyncio
    async def test_stage_audit_failure_is_fail_closed(self, db_session, test_user, monkeypatch):
        from fastapi import HTTPException

        from app.services import two_factor_service as tfa_module
        from app.services.two_factor_service import TwoFactorService

        def exploding_record(self, **kwargs):
            raise RuntimeError("audit store down")

        monkeypatch.setattr(tfa_module.ActivityService, "record", exploding_record)
        with pytest.raises(HTTPException) as raised:
            await TwoFactorService(db_session)._stage_audit("totp.enroll", test_user, {})
        assert raised.value.status_code == 500
        assert raised.value.detail == {"code": "audit_unavailable"}

    @pytest.mark.asyncio
    async def test_record_failure_swallows_audit_errors(self, db_session, test_user, monkeypatch):
        from app.services import two_factor_service as tfa_module
        from app.services.two_factor_service import TwoFactorService

        def exploding_record(self, **kwargs):
            raise RuntimeError("audit store down")

        monkeypatch.setattr(tfa_module.ActivityService, "record", exploding_record)
        # Best-effort: resolves without raising even though recording failed.
        await TwoFactorService(db_session).record_failure(str(test_user.id))

    @pytest.mark.asyncio
    async def test_confirm_without_pending_secret_is_false(self, db_session, test_user):
        from app.services.two_factor_service import TwoFactorService

        assert test_user.totp_secret_encrypted is None
        assert await TwoFactorService(db_session).confirm(test_user, "123456") is False

    @pytest.mark.asyncio
    async def test_confirm_with_undecryptable_secret_is_false(self, db_session, test_user):
        from app.services.two_factor_service import TwoFactorService

        test_user.totp_secret_encrypted = "not-fernet-ciphertext"
        await db_session.commit()
        assert await TwoFactorService(db_session).confirm(test_user, "123456") is False
        assert not test_user.totp_enabled

    @pytest.mark.asyncio
    async def test_verify_code_not_enabled_and_undecryptable(self, db_session, test_user):
        from app.services.two_factor_service import TwoFactorService

        service = TwoFactorService(db_session)
        assert await service.verify_code(test_user, "123456") is None
        from datetime import UTC, datetime

        test_user.totp_enabled_at = datetime.now(UTC).replace(tzinfo=None)
        test_user.totp_secret_encrypted = "not-fernet-ciphertext"
        await db_session.commit()
        assert await service.verify_code(test_user, "123456") is None

    @pytest.mark.asyncio
    async def test_disable_oauth_only_user_wrong_code_refused(self, db_session, test_user):
        from app.services.two_factor_service import TwoFactorService

        service = TwoFactorService(db_session)
        enrolled = await service.enroll(test_user)
        assert await service.confirm(test_user, _code(enrolled["secret"])) is True
        test_user.password_hash = None
        await db_session.commit()
        assert await service.disable(test_user, code=_wrong_code(enrolled["secret"])) is False
        refreshed = await db_session.get(User, test_user.id, populate_existing=True)
        assert refreshed.totp_enabled is True
