# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""OIDC callback hardening: verified ID tokens and verified-email linking."""

from unittest import mock
from urllib.parse import unquote

import pytest
from sqlalchemy import select

from app.models.user import User
from app.services.oauth_service import (
    IdTokenVerificationError,
    IdTokenVerificationUnavailable,
)

ISSUER = "https://auth.example.com"


def _make_oauth_mock(**overrides):
    m = mock.MagicMock()
    m.is_configured = True
    m.generate_state = mock.Mock(return_value="state123")
    m.generate_nonce = mock.Mock(return_value="nonce123")
    m.generate_pkce = mock.Mock(return_value=("verifier", "challenge"))
    m.get_authorize_url = mock.AsyncMock(return_value="http://oauth/authorize")
    m.exchange_code = mock.AsyncMock(
        return_value={"access_token": "at", "id_token": "signed-id-token"}
    )
    m.get_user_info = mock.AsyncMock(
        return_value={"sub": "oauth-link-1", "email": "linkme@example.com"}
    )
    m.verify_id_token = mock.AsyncMock(
        return_value={
            "sub": "oauth-link-1",
            "email": "linkme@example.com",
            "email_verified": True,
            "iss": ISSUER,
            "aud": "nukelab",
            "exp": 9999999999,
        }
    )
    m.get_provider_identifier = mock.Mock(return_value=ISSUER)
    m.extract_user_data = mock.Mock(
        return_value={
            "oauth_id": "oauth-link-1",
            "username": "linkme",
            "email": "linkme@example.com",
            "first_name": "Link",
            "last_name": "Me",
            "extra_profile": {},
            "email_verified": True,
            "provider": ISSUER,
        }
    )
    for key, value in overrides.items():
        setattr(m, key, value)
    return m


def _ignore_login_events(session):
    original_add = session.add

    def safe_add(instance):
        from app.models.login_event import LoginEvent

        if isinstance(instance, LoginEvent):
            return
        return original_add(instance)

    return safe_add


class TestEmailLinkingGate:
    """Linking by email requires a verified email claim."""

    @pytest.mark.asyncio
    async def test_verified_email_links_existing_account(self, client, db_session, test_user):
        test_user.oauth_id = None
        test_user.oauth_provider = None
        await db_session.commit()

        m = _make_oauth_mock(
            get_user_info=mock.AsyncMock(
                return_value={
                    "sub": "oauth-link-1",
                    "email": test_user.email,
                    "email_verified": True,
                }
            ),
            verify_id_token=mock.AsyncMock(
                return_value={
                    "sub": "oauth-link-1",
                    "email": test_user.email,
                    "email_verified": True,
                    "iss": ISSUER,
                    "aud": "nukelab",
                    "exp": 9999999999,
                }
            ),
            extract_user_data=mock.Mock(
                return_value={
                    "oauth_id": "oauth-link-1",
                    "username": test_user.username,
                    "email": test_user.email,
                    "first_name": "Linked",
                    "last_name": "User",
                    "extra_profile": {},
                    "email_verified": True,
                    "provider": ISSUER,
                }
            ),
        )
        with mock.patch("app.services.oauth_service.oauth_service", m):
            client.cookies.set("oauth_state", "test_state")
            response = await client.get(
                "/api/auth/oauth/callback?code=abc&state=test_state",
                follow_redirects=False,
            )

        assert response.status_code == 307
        assert "token=" in response.headers["location"]
        await db_session.refresh(test_user)
        assert test_user.oauth_id == "oauth-link-1"
        assert test_user.oauth_provider == ISSUER

    @pytest.mark.asyncio
    async def test_unverified_email_linking_rejected(self, client, db_session, test_user):
        test_user.oauth_id = None
        test_user.oauth_provider = None
        await db_session.commit()

        m = _make_oauth_mock(
            get_user_info=mock.AsyncMock(
                return_value={
                    "sub": "oauth-link-2",
                    "email": test_user.email,
                    "email_verified": False,
                }
            ),
            verify_id_token=mock.AsyncMock(
                return_value={
                    "sub": "oauth-link-2",
                    "email": test_user.email,
                    "email_verified": False,
                    "iss": ISSUER,
                    "aud": "nukelab",
                    "exp": 9999999999,
                }
            ),
            extract_user_data=mock.Mock(
                return_value={
                    "oauth_id": "oauth-link-2",
                    "username": test_user.username,
                    "email": test_user.email,
                    "first_name": "Attacker",
                    "last_name": "Controlled",
                    "extra_profile": {},
                    "email_verified": False,
                    "provider": ISSUER,
                }
            ),
        )
        with mock.patch("app.services.oauth_service.oauth_service", m):
            client.cookies.set("oauth_state", "test_state")
            response = await client.get(
                "/api/auth/oauth/callback?code=abc&state=test_state",
                follow_redirects=False,
            )

        assert response.status_code == 307
        assert "token=" not in response.headers["location"]
        assert "did not verify" in unquote(response.headers["location"])
        await db_session.refresh(test_user)
        assert test_user.oauth_id is None
        assert test_user.oauth_provider is None

    @pytest.mark.asyncio
    async def test_unverified_email_provisions_new_identity_without_collision(
        self, client, db_session
    ):
        m = _make_oauth_mock(
            get_user_info=mock.AsyncMock(
                return_value={
                    "sub": "oauth-new-9",
                    "email": "brandnew@example.com",
                    "email_verified": False,
                }
            ),
            verify_id_token=mock.AsyncMock(
                return_value={
                    "sub": "oauth-new-9",
                    "email": "brandnew@example.com",
                    "email_verified": False,
                    "iss": ISSUER,
                    "aud": "nukelab",
                    "exp": 9999999999,
                }
            ),
            extract_user_data=mock.Mock(
                return_value={
                    "oauth_id": "oauth-new-9",
                    "username": "brandnew",
                    "email": "brandnew@example.com",
                    "first_name": "Brand",
                    "last_name": "New",
                    "extra_profile": {},
                    "email_verified": False,
                    "provider": ISSUER,
                }
            ),
        )
        with (
            mock.patch("app.services.oauth_service.oauth_service", m),
            mock.patch.object(db_session, "add", _ignore_login_events(db_session)),
        ):
            client.cookies.set("oauth_state", "test_state")
            response = await client.get(
                "/api/auth/oauth/callback?code=abc&state=test_state",
                follow_redirects=False,
            )

        assert response.status_code == 307
        assert "token=" in response.headers["location"]
        result = await db_session.execute(select(User).where(User.email == "brandnew@example.com"))
        user = result.scalar_one()
        assert user.oauth_provider == ISSUER
        assert user.is_verified is False


class TestIdTokenVerificationGate:
    """ID-token verification failures fail closed in the callback."""

    @pytest.mark.asyncio
    async def test_bad_signature_rejected_even_with_userinfo(self, client, db_session):
        m = _make_oauth_mock(
            verify_id_token=mock.AsyncMock(side_effect=IdTokenVerificationError("bad signature"))
        )
        with (
            mock.patch("app.services.oauth_service.oauth_service", m),
            mock.patch.object(db_session, "add", _ignore_login_events(db_session)),
        ):
            client.cookies.set("oauth_state", "test_state")
            response = await client.get(
                "/api/auth/oauth/callback?code=abc&state=test_state",
                follow_redirects=False,
            )

        assert response.status_code == 307
        assert "token=" not in response.headers["location"]
        result = await db_session.execute(select(User).where(User.email == "linkme@example.com"))
        assert result.scalar_one_or_none() is None

    @pytest.mark.asyncio
    async def test_no_userinfo_and_unverifiable_id_token_fails_closed(self, client, db_session):
        m = _make_oauth_mock(
            get_user_info=mock.AsyncMock(return_value=None),
            verify_id_token=mock.AsyncMock(side_effect=IdTokenVerificationUnavailable("no jwks")),
        )
        with mock.patch("app.services.oauth_service.oauth_service", m):
            client.cookies.set("oauth_state", "test_state")
            response = await client.get(
                "/api/auth/oauth/callback?code=abc&state=test_state",
                follow_redirects=False,
            )

        assert response.status_code == 307
        assert "token=" not in response.headers["location"]

    @pytest.mark.asyncio
    async def test_verified_id_token_used_when_userinfo_missing(self, client, db_session):
        m = _make_oauth_mock(
            get_user_info=mock.AsyncMock(return_value=None),
        )
        with (
            mock.patch("app.services.oauth_service.oauth_service", m),
            mock.patch.object(db_session, "add", _ignore_login_events(db_session)),
        ):
            client.cookies.set("oauth_state", "test_state")
            response = await client.get(
                "/api/auth/oauth/callback?code=abc&state=test_state",
                follow_redirects=False,
            )

        assert response.status_code == 307
        assert "token=" in response.headers["location"]
