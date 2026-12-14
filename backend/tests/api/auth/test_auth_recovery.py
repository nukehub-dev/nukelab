# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Password-reset and email-verification recovery flow tests."""

from datetime import UTC, datetime, timedelta
from unittest import mock
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import select

from app.api.auth import create_refresh_token_for_user
from app.models.account_token import (
    PURPOSE_EMAIL_VERIFICATION,
    PURPOSE_PASSWORD_RESET,
    AccountToken,
)
from app.models.refresh_token import RefreshToken


def _token_from_link(link: str) -> str:
    return parse_qs(urlparse(link).query)["token"][0]


def _capture_enqueue():
    """Patch the account-email enqueue seam and capture (to, kind, link)."""
    sent = []

    def capture(to_email, kind, link):
        sent.append((to_email, kind, link))
        return True

    return sent, capture


class TestPasswordResetRequest:
    """Enumeration-safe reset requests."""

    @pytest.mark.asyncio
    async def test_unknown_email_same_response_and_no_token(self, client, db_session, test_user):
        sent, capture = _capture_enqueue()
        with mock.patch("app.services.account_token_service.enqueue_account_email", capture):
            known = await client.post(
                "/api/auth/password-reset/request", json={"email": test_user.email}
            )
            unknown = await client.post(
                "/api/auth/password-reset/request", json={"email": "nobody@example.com"}
            )

        assert known.status_code == 200
        assert unknown.status_code == 200
        assert known.json() == unknown.json()

        rows = (await db_session.execute(select(AccountToken))).scalars().all()
        assert [r.purpose for r in rows] == [PURPOSE_PASSWORD_RESET]
        assert [s[1] for s in sent] == [PURPOSE_PASSWORD_RESET]

    @pytest.mark.asyncio
    async def test_email_lookup_is_case_insensitive(self, client, db_session, test_user):
        sent, capture = _capture_enqueue()
        with mock.patch("app.services.account_token_service.enqueue_account_email", capture):
            response = await client.post(
                "/api/auth/password-reset/request",
                json={"email": test_user.email.upper()},
            )
        assert response.status_code == 200
        assert len(sent) == 1

    @pytest.mark.asyncio
    async def test_enqueue_failure_does_not_break_response(self, client, test_user):
        with mock.patch("app.tasks.send_account_email") as task:
            task.delay.side_effect = RuntimeError("broker down")
            response = await client.post(
                "/api/auth/password-reset/request", json={"email": test_user.email}
            )
        assert response.status_code == 200


class TestPasswordResetConfirm:
    """Reset confirmation: single-use, expiry, tamper resistance, sessions."""

    async def _issue_token(self, client, email):
        sent, capture = _capture_enqueue()
        with mock.patch("app.services.account_token_service.enqueue_account_email", capture):
            response = await client.post("/api/auth/password-reset/request", json={"email": email})
        assert response.status_code == 200
        assert len(sent) == 1
        return _token_from_link(sent[0][2])

    @pytest.mark.asyncio
    async def test_confirm_resets_password_and_kills_sessions(self, client, db_session, test_user):
        token = await self._issue_token(client, test_user.email)
        plaintext_refresh = await create_refresh_token_for_user(str(test_user.id), db_session)

        from app.services.token_revocation_service import token_revocation_service

        with mock.patch.object(
            token_revocation_service, "revoke_user_tokens", new=mock.AsyncMock()
        ) as revoke:
            response = await client.post(
                "/api/auth/password-reset/confirm",
                json={"token": token, "new_password": "brand-new-pass-1"},
            )
        assert response.status_code == 200
        revoke.assert_awaited_once_with(sub=test_user.username)

        # Refresh tokens are revoked in the database.
        result = await db_session.execute(
            select(RefreshToken).where(RefreshToken.user_id == test_user.id)
        )
        rt = result.scalar_one()
        assert rt.revoked_at is not None

        # Single-use: replaying the consumed token fails.
        replay = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": token, "new_password": "another-pass-2"},
        )
        assert replay.status_code == 400

        # New password logs in; the old one does not; the refresh token is dead.
        login = await client.post(
            "/api/auth/login",
            data={"username": test_user.username, "password": "brand-new-pass-1"},
        )
        assert login.status_code == 200
        old_login = await client.post(
            "/api/auth/login",
            data={"username": test_user.username, "password": "testpass123"},
        )
        assert old_login.status_code == 401
        refresh = await client.post("/api/auth/refresh", json={"refresh_token": plaintext_refresh})
        assert refresh.status_code == 401

    @pytest.mark.asyncio
    async def test_tampered_token_rejected(self, client, test_user):
        token = await self._issue_token(client, test_user.email)
        response = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": token + "tampered", "new_password": "brand-new-pass-1"},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_expired_token_rejected(self, client, db_session, test_user):
        token = await self._issue_token(client, test_user.email)
        row = (await db_session.execute(select(AccountToken))).scalar_one()
        row.expires_at = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
        await db_session.commit()

        response = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": token, "new_password": "brand-new-pass-1"},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_wrong_purpose_token_rejected(self, client, db_session, test_user, user_token):
        sent, capture = _capture_enqueue()
        with mock.patch("app.services.account_token_service.enqueue_account_email", capture):
            issued = await client.post(
                "/api/auth/email-verification/request",
                headers={"Authorization": f"Bearer {user_token}"},
            )
        assert issued.status_code == 200
        assert sent[0][1] == PURPOSE_EMAIL_VERIFICATION

        response = await client.post(
            "/api/auth/password-reset/confirm",
            json={"token": _token_from_link(sent[0][2]), "new_password": "brand-new-pass-1"},
        )
        assert response.status_code == 400


class TestAdminPasswordReset:
    """Admin-issued reset requires JWT, admin permissions, and a reason."""

    @pytest.mark.asyncio
    async def test_admin_issues_reset_email(self, client, db_session, test_user, admin_token):
        sent, capture = _capture_enqueue()
        with mock.patch("app.services.account_token_service.enqueue_account_email", capture):
            response = await client.post(
                f"/api/users/{test_user.id}/password-reset",
                json={"reason": "user locked out of account"},
                headers={"Authorization": f"Bearer {admin_token}"},
            )
        assert response.status_code == 200
        assert len(sent) == 1
        assert sent[0][0] == test_user.email
        rows = (await db_session.execute(select(AccountToken))).scalars().all()
        assert [r.purpose for r in rows] == [PURPOSE_PASSWORD_RESET]

    @pytest.mark.asyncio
    async def test_non_admin_rejected(self, client, test_user, user_token):
        response = await client.post(
            f"/api/users/{test_user.id}/password-reset",
            json={"reason": "user locked out of account"},
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    async def test_reason_required(self, client, test_user, admin_token):
        response = await client.post(
            f"/api/users/{test_user.id}/password-reset",
            json={"reason": "short"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 422

    @pytest.mark.asyncio
    async def test_unknown_user_not_found(self, client, admin_token):
        import uuid

        response = await client.post(
            f"/api/users/{uuid.uuid4()}/password-reset",
            json={"reason": "user locked out of account"},
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        assert response.status_code == 404


class TestEmailVerification:
    """Verification issuance, confirmation, and the email-change hook."""

    @pytest.mark.asyncio
    async def test_verify_flow_marks_verified_single_use(
        self, client, db_session, test_user, user_token
    ):
        test_user.is_verified = False
        await db_session.commit()

        sent, capture = _capture_enqueue()
        with mock.patch("app.services.account_token_service.enqueue_account_email", capture):
            issued = await client.post(
                "/api/auth/email-verification/request",
                headers={"Authorization": f"Bearer {user_token}"},
            )
        assert issued.status_code == 200
        token = _token_from_link(sent[0][2])

        response = await client.post("/api/auth/verify-email", json={"token": token})
        assert response.status_code == 200
        await db_session.refresh(test_user)
        assert test_user.is_verified is True
        assert test_user.email_verified_at is not None

        replay = await client.post("/api/auth/verify-email", json={"token": token})
        assert replay.status_code == 400

    @pytest.mark.asyncio
    async def test_token_for_old_email_does_not_verify_new_email(
        self, client, db_session, test_user, user_token
    ):
        sent, capture = _capture_enqueue()
        with mock.patch("app.services.account_token_service.enqueue_account_email", capture):
            await client.post(
                "/api/auth/email-verification/request",
                headers={"Authorization": f"Bearer {user_token}"},
            )
        token = _token_from_link(sent[0][2])

        test_user.email = "moved@example.com"
        await db_session.commit()

        response = await client.post("/api/auth/verify-email", json={"token": token})
        assert response.status_code == 400

    @pytest.mark.asyncio
    async def test_email_change_unverifies_and_issues_token(
        self, client, db_session, test_user, user_token
    ):
        sent, capture = _capture_enqueue()
        with mock.patch("app.services.account_token_service.enqueue_account_email", capture):
            response = await client.put(
                "/api/users/me/profile",
                json={"email": "new-address@example.com"},
                headers={"Authorization": f"Bearer {user_token}"},
            )
        assert response.status_code == 200
        assert response.json()["email"] == "new-address@example.com"

        await db_session.refresh(test_user)
        assert test_user.is_verified is False
        assert test_user.email_verified_at is None
        assert len(sent) == 1
        assert sent[0][0] == "new-address@example.com"
        assert sent[0][1] == PURPOSE_EMAIL_VERIFICATION

    @pytest.mark.asyncio
    async def test_unverified_user_can_still_log_in(self, client, db_session, test_user):
        test_user.is_verified = False
        await db_session.commit()
        response = await client.post(
            "/api/auth/login",
            data={"username": test_user.username, "password": "testpass123"},
        )
        assert response.status_code == 200
