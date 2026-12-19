# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Tests for OAuthService."""

import json
import time
from unittest import mock

import jwt
import pytest

from app.services.oauth_service import (
    IdTokenVerificationError,
    IdTokenVerificationUnavailable,
    OAuthService,
)


def _make_async_context_manager(return_value):
    """Helper to create an async context manager mock."""
    ctx = mock.AsyncMock()
    ctx.__aenter__ = mock.AsyncMock(return_value=return_value)
    ctx.__aexit__ = mock.AsyncMock(return_value=False)
    return ctx


class TestOAuthServiceProperties:
    """Tests for basic OAuth service properties."""

    def test_is_configured_false_when_empty(self):
        """OAuth should not be configured when settings are empty."""
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_client_id = None
            mock_settings.oauth_client_secret = None
            mock_settings.oauth_discovery_url = None
            mock_settings.oauth_authorize_url = None
            svc = OAuthService()
            assert svc.is_configured is False

    def test_is_configured_true_with_manual(self):
        """OAuth should be configured with manual URLs."""
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_client_id = "client-id"
            mock_settings.oauth_client_secret = "secret"
            mock_settings.oauth_authorize_url = "http://auth"
            mock_settings.oauth_discovery_url = None
            svc = OAuthService()
            assert svc.is_configured is True

    def test_is_configured_true_with_discovery(self):
        """OAuth should be configured with discovery URL."""
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_client_id = "client-id"
            mock_settings.oauth_client_secret = "secret"
            mock_settings.oauth_authorize_url = None
            mock_settings.oauth_discovery_url = "http://discovery"
            svc = OAuthService()
            assert svc.is_configured is True


class TestOAuthServiceDiscovery:
    """Tests for OIDC discovery."""

    @pytest.mark.asyncio
    async def test_load_discovery_success(self):
        """Discovery document should be fetched and cached."""
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_discovery_url = "http://discovery/.well-known"
            mock_response = mock.AsyncMock()
            mock_response.json = mock.AsyncMock(
                return_value={
                    "authorization_endpoint": "http://auth",
                    "token_endpoint": "http://token",
                }
            )
            mock_response.raise_for_status = mock.Mock()

            get_ctx = _make_async_context_manager(mock_response)
            mock_session = mock.AsyncMock()
            mock_session.get = mock.Mock(return_value=get_ctx)
            session_ctx = _make_async_context_manager(mock_session)

            with mock.patch("aiohttp.ClientSession", return_value=session_ctx):
                data = await svc._load_discovery()

        assert data["authorization_endpoint"] == "http://auth"
        assert svc._discovery_loaded is True

    @pytest.mark.asyncio
    async def test_load_discovery_caches(self):
        """Second call should return cached data."""
        svc = OAuthService()
        svc.discovery_data = {"cached": True}
        svc._discovery_loaded = True
        data = await svc._load_discovery()
        assert data == {"cached": True}

    @pytest.mark.asyncio
    async def test_load_discovery_no_url(self):
        """If no discovery URL, return empty dict."""
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_discovery_url = None
            data = await svc._load_discovery()
        assert data == {}

    @pytest.mark.asyncio
    async def test_load_discovery_failure(self):
        """Failed discovery should return empty dict."""
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_discovery_url = "http://bad"

            get_ctx = _make_async_context_manager(mock.AsyncMock())
            get_ctx.__aenter__ = mock.AsyncMock(side_effect=Exception("network error"))
            mock_session = mock.AsyncMock()
            mock_session.get = mock.Mock(return_value=get_ctx)
            session_ctx = _make_async_context_manager(mock_session)

            with mock.patch("aiohttp.ClientSession", return_value=session_ctx):
                data = await svc._load_discovery()
        assert data == {}


class TestOAuthServiceEndpoints:
    """Tests for endpoint resolution."""

    def test_get_endpoint_from_discovery(self):
        """Should prefer discovery endpoints."""
        svc = OAuthService()
        svc.discovery_data = {"authorization_endpoint": "http://discovered-auth"}
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_authorize_url = "http://manual-auth"
            url = svc._get_endpoint("authorize")
        assert url == "http://discovered-auth"

    def test_get_endpoint_manual_fallback(self):
        """Should fall back to manual config."""
        svc = OAuthService()
        svc.discovery_data = None
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_authorize_url = "http://manual-auth"
            url = svc._get_endpoint("authorize")
        assert url == "http://manual-auth"

    def test_get_endpoint_unknown_type(self):
        """Unknown endpoint type returns None."""
        svc = OAuthService()
        assert svc._get_endpoint("unknown") is None


class TestOAuthServiceAuthorizeUrl:
    """Tests for authorization URL building."""

    @pytest.mark.asyncio
    async def test_get_authorize_url_basic(self):
        """Should build authorize URL with required params."""
        svc = OAuthService()
        svc.discovery_data = {"authorization_endpoint": "http://auth"}
        svc._discovery_loaded = True

        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_client_id = "client-id"
            mock_settings.oauth_callback_url = "http://callback"
            mock_settings.oauth_scope = "openid profile"
            mock_settings.oauth_pkce_enabled = False

            url = await svc.get_authorize_url("state123")

        assert url.startswith("http://auth?")
        assert "client_id=client-id" in url
        assert "state=state123" in url
        assert "response_type=code" in url

    @pytest.mark.asyncio
    async def test_get_authorize_url_with_pkce(self):
        """Should include PKCE params when enabled."""
        svc = OAuthService()
        svc.discovery_data = {"authorization_endpoint": "http://auth"}
        svc._discovery_loaded = True

        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_client_id = "client-id"
            mock_settings.oauth_callback_url = "http://callback"
            mock_settings.oauth_scope = "openid"
            mock_settings.oauth_pkce_enabled = True

            url = await svc.get_authorize_url("state", code_challenge="challenge123")

        assert "code_challenge=challenge123" in url
        assert "code_challenge_method=S256" in url

    @pytest.mark.asyncio
    async def test_get_authorize_url_not_configured(self):
        """Should raise ValueError when authorize URL missing."""
        svc = OAuthService()
        svc.discovery_data = {}
        svc._discovery_loaded = True

        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_authorize_url = None
            with pytest.raises(ValueError, match="authorize URL not configured"):
                await svc.get_authorize_url("state")


class TestOAuthServiceTokenExchange:
    """Tests for token exchange."""

    @pytest.mark.asyncio
    async def test_exchange_code_success(self):
        """Should exchange code for tokens."""
        svc = OAuthService()
        svc.discovery_data = {"token_endpoint": "http://token"}
        svc._discovery_loaded = True

        mock_response = mock.AsyncMock()
        mock_response.json = mock.AsyncMock(return_value={"access_token": "tok", "id_token": "id"})
        mock_response.raise_for_status = mock.Mock()

        post_ctx = _make_async_context_manager(mock_response)
        mock_session = mock.AsyncMock()
        mock_session.post = mock.Mock(return_value=post_ctx)
        session_ctx = _make_async_context_manager(mock_session)

        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_client_id = "client"
            mock_settings.oauth_client_secret = "secret"
            mock_settings.oauth_callback_url = "http://cb"
            mock_settings.oauth_pkce_enabled = False
            with mock.patch("aiohttp.ClientSession", return_value=session_ctx):
                result = await svc.exchange_code("code123")

        assert result["access_token"] == "tok"

    @pytest.mark.asyncio
    async def test_exchange_code_with_pkce(self):
        """Should include code_verifier with PKCE."""
        svc = OAuthService()
        svc.discovery_data = {"token_endpoint": "http://token"}
        svc._discovery_loaded = True

        mock_response = mock.AsyncMock()
        mock_response.json = mock.AsyncMock(return_value={"access_token": "tok"})
        mock_response.raise_for_status = mock.Mock()

        post_ctx = _make_async_context_manager(mock_response)
        mock_session = mock.AsyncMock()
        mock_session.post = mock.Mock(return_value=post_ctx)
        session_ctx = _make_async_context_manager(mock_session)

        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_client_id = "client"
            mock_settings.oauth_client_secret = "secret"
            mock_settings.oauth_callback_url = "http://cb"
            mock_settings.oauth_pkce_enabled = True
            with mock.patch("aiohttp.ClientSession", return_value=session_ctx):
                await svc.exchange_code("code123", code_verifier="verifier")

        call_args = mock_session.post.call_args
        passed_data = call_args[1]["data"]
        assert passed_data.get("code_verifier") == "verifier"


class TestOAuthServiceUserInfo:
    """Tests for user info fetching."""

    @pytest.mark.asyncio
    async def test_get_user_info_success(self):
        """Should fetch user info."""
        svc = OAuthService()
        svc.discovery_data = {"userinfo_endpoint": "http://userinfo"}
        svc._discovery_loaded = True

        mock_response = mock.AsyncMock()
        mock_response.json = mock.AsyncMock(return_value={"sub": "123", "email": "a@b.com"})
        mock_response.raise_for_status = mock.Mock()

        get_ctx = _make_async_context_manager(mock_response)
        mock_session = mock.AsyncMock()
        mock_session.get = mock.Mock(return_value=get_ctx)
        session_ctx = _make_async_context_manager(mock_session)

        with mock.patch("aiohttp.ClientSession", return_value=session_ctx):
            result = await svc.get_user_info("token123")

        assert result["email"] == "a@b.com"

    @pytest.mark.asyncio
    async def test_get_user_info_no_endpoint(self):
        """Should return empty dict if no userinfo endpoint."""
        svc = OAuthService()
        svc.discovery_data = {}
        svc._discovery_loaded = True
        result = await svc.get_user_info("token")
        assert result == {}


class TestOAuthServiceHelpers:
    """Tests for helper methods."""

    def test_generate_state(self):
        """State should be a non-empty string."""
        svc = OAuthService()
        state = svc.generate_state()
        assert isinstance(state, str)
        assert len(state) > 0

    def test_generate_pkce(self):
        """PKCE should return verifier and challenge."""
        svc = OAuthService()
        verifier, challenge = svc.generate_pkce()
        assert isinstance(verifier, str)
        assert isinstance(challenge, str)
        assert len(verifier) > 0
        assert len(challenge) > 0

    def test_extract_user_data_basic(self):
        """Should extract normalized user data."""
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_username_claim = "preferred_username"
            mock_settings.oauth_email_claim = "email"
            mock_settings.oauth_name_claim = "name"

            result = svc.extract_user_data(
                {
                    "sub": "oauth-123",
                    "preferred_username": "john",
                    "email": "john@example.com",
                    "name": "John Doe",
                }
            )

        assert result["username"] == "john"
        assert result["email"] == "john@example.com"
        assert result["first_name"] == "John"
        assert result["last_name"] == "Doe"
        assert result["oauth_id"] == "oauth-123"

    def test_extract_user_data_fallbacks(self):
        """Should use fallback claims when primary missing."""
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_username_claim = "preferred_username"
            mock_settings.oauth_email_claim = "email"
            mock_settings.oauth_name_claim = "name"

            result = svc.extract_user_data(
                {
                    "email": "jane@example.com",
                }
            )

        assert result["username"] == "jane"
        assert result["email"] == "jane@example.com"

    def test_extract_user_data_extra_profile(self):
        """Should extract extra profile fields."""
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_username_claim = "preferred_username"
            mock_settings.oauth_email_claim = "email"
            mock_settings.oauth_name_claim = "name"

            result = svc.extract_user_data(
                {
                    "sub": "1",
                    "preferred_username": "user",
                    "email": "u@e.com",
                    "organization": "Org",
                    "department": "Eng",
                }
            )

        assert result["extra_profile"]["organization"] == "Org"
        assert result["extra_profile"]["department"] == "Eng"


class TestOAuthServiceLogoutUrl:
    """Tests for get_logout_url (RP-initiated logout)."""

    @pytest.mark.asyncio
    async def test_logout_url_from_manual_config(self):
        """Manual oauth_logout_url is used with client_id and redirect params."""
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_discovery_url = None
            mock_settings.oauth_logout_url = "https://auth.example.com/logout"
            mock_settings.oauth_client_id = "client-id"

            result = await svc.get_logout_url("https://app.example.com/login")

        assert result == (
            "https://auth.example.com/logout"
            "?client_id=client-id&post_logout_redirect_uri=https%3A%2F%2Fapp.example.com%2Flogin"
        )

    @pytest.mark.asyncio
    async def test_logout_url_from_discovery(self):
        """Discovered end_session_endpoint takes precedence over manual config."""
        svc = OAuthService()
        svc._discovery_loaded = True
        svc.discovery_data = {"end_session_endpoint": "https://auth.example.com/oidc/logout"}
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_logout_url = "https://auth.example.com/manual"
            mock_settings.oauth_client_id = "client-id"

            result = await svc.get_logout_url("https://app.example.com/login")

        assert result is not None
        assert result.startswith("https://auth.example.com/oidc/logout?")

    @pytest.mark.asyncio
    async def test_logout_url_none_when_not_configured(self):
        """No end-session endpoint anywhere means local-only logout."""
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_discovery_url = None
            mock_settings.oauth_logout_url = None

            result = await svc.get_logout_url("https://app.example.com/login")

        assert result is None


class TestDiscoveryRetry:
    """A failed discovery fetch must not be cached for the process lifetime."""

    @pytest.mark.asyncio
    async def test_failure_then_success_on_retry(self):
        svc = OAuthService()

        def failing_session(*args, **kwargs):
            get_ctx = _make_async_context_manager(mock.AsyncMock())
            get_ctx.__aenter__ = mock.AsyncMock(side_effect=Exception("network error"))
            mock_session = mock.AsyncMock()
            mock_session.get = mock.Mock(return_value=get_ctx)
            return _make_async_context_manager(mock_session)

        def working_session(*args, **kwargs):
            mock_response = mock.AsyncMock()
            mock_response.json = mock.AsyncMock(return_value={"issuer": "https://auth.example.com"})
            mock_response.raise_for_status = mock.Mock()
            mock_session = mock.AsyncMock()
            mock_session.get = mock.Mock(return_value=_make_async_context_manager(mock_response))
            return _make_async_context_manager(mock_session)

        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_discovery_url = "http://discovery/.well-known"
            with mock.patch("aiohttp.ClientSession", side_effect=failing_session):
                first = await svc._load_discovery()
            assert first == {}
            assert svc._discovery_loaded is False

            with mock.patch("aiohttp.ClientSession", side_effect=working_session):
                second = await svc._load_discovery()
            assert second["issuer"] == "https://auth.example.com"
            assert svc._discovery_loaded is True


def _rsa_keypair():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    jwk.update({"kid": "test-kid", "alg": "RS256", "use": "sig"})
    return pem, jwk


class TestVerifyIdToken:
    """JWKS verification matrix for ID tokens."""

    ISSUER = "https://auth.example.com"
    JWKS_URI = "https://auth.example.com/jwks"

    def _service_with_jwks(self, jwks_doc):
        svc = OAuthService()
        svc.discovery_data = {"issuer": self.ISSUER, "jwks_uri": self.JWKS_URI}
        svc._discovery_loaded = True

        mock_response = mock.AsyncMock()
        mock_response.json = mock.AsyncMock(return_value=jwks_doc)
        mock_response.raise_for_status = mock.Mock()
        mock_session = mock.AsyncMock()
        mock_session.get = mock.Mock(return_value=_make_async_context_manager(mock_response))
        return svc, _make_async_context_manager(mock_session)

    def _claims(self, **overrides):
        claims = {
            "sub": "user-1",
            "iss": self.ISSUER,
            "aud": "nukelab-client",
            "exp": int(time.time()) + 3600,
            "email": "user@example.com",
            "email_verified": True,
        }
        claims.update(overrides)
        return claims

    def _settings(self, mock_settings):
        mock_settings.oauth_client_id = "nukelab-client"
        mock_settings.oauth_jwks_url = ""
        mock_settings.oauth_issuer = ""
        mock_settings.oauth_discovery_url = "http://discovery/.well-known"

    @pytest.mark.asyncio
    async def test_valid_signature_accepted_with_nonce(self):
        pem, jwk = _rsa_keypair()
        token = jwt.encode(
            self._claims(nonce="nonce-1"),
            pem,
            algorithm="RS256",
            headers={"kid": "test-kid"},
        )
        svc, session_ctx = self._service_with_jwks({"keys": [jwk]})
        with (
            mock.patch("app.services.oauth_service.settings") as mock_settings,
            mock.patch("aiohttp.ClientSession", return_value=session_ctx),
        ):
            self._settings(mock_settings)
            claims = await svc.verify_id_token(token, expected_nonce="nonce-1")
        assert claims["sub"] == "user-1"
        assert claims["iss"] == self.ISSUER

    @pytest.mark.asyncio
    async def test_bad_signature_rejected(self):
        _pem, jwk = _rsa_keypair()
        other_pem, _other_jwk = _rsa_keypair()
        token = jwt.encode(
            self._claims(), other_pem, algorithm="RS256", headers={"kid": "test-kid"}
        )
        svc, session_ctx = self._service_with_jwks({"keys": [jwk]})
        with (
            mock.patch("app.services.oauth_service.settings") as mock_settings,
            mock.patch("aiohttp.ClientSession", return_value=session_ctx),
        ):
            self._settings(mock_settings)
            with pytest.raises(IdTokenVerificationError):
                await svc.verify_id_token(token)

    @pytest.mark.asyncio
    async def test_wrong_audience_rejected(self):
        pem, jwk = _rsa_keypair()
        token = jwt.encode(
            self._claims(aud="someone-else"),
            pem,
            algorithm="RS256",
            headers={"kid": "test-kid"},
        )
        svc, session_ctx = self._service_with_jwks({"keys": [jwk]})
        with (
            mock.patch("app.services.oauth_service.settings") as mock_settings,
            mock.patch("aiohttp.ClientSession", return_value=session_ctx),
        ):
            self._settings(mock_settings)
            with pytest.raises(IdTokenVerificationError):
                await svc.verify_id_token(token)

    @pytest.mark.asyncio
    async def test_wrong_issuer_rejected(self):
        pem, jwk = _rsa_keypair()
        token = jwt.encode(
            self._claims(iss="https://evil.example.com"),
            pem,
            algorithm="RS256",
            headers={"kid": "test-kid"},
        )
        svc, session_ctx = self._service_with_jwks({"keys": [jwk]})
        with (
            mock.patch("app.services.oauth_service.settings") as mock_settings,
            mock.patch("aiohttp.ClientSession", return_value=session_ctx),
        ):
            self._settings(mock_settings)
            with pytest.raises(IdTokenVerificationError):
                await svc.verify_id_token(token)

    @pytest.mark.asyncio
    async def test_expired_token_rejected(self):
        pem, jwk = _rsa_keypair()
        token = jwt.encode(
            self._claims(exp=int(time.time()) - 3600),
            pem,
            algorithm="RS256",
            headers={"kid": "test-kid"},
        )
        svc, session_ctx = self._service_with_jwks({"keys": [jwk]})
        with (
            mock.patch("app.services.oauth_service.settings") as mock_settings,
            mock.patch("aiohttp.ClientSession", return_value=session_ctx),
        ):
            self._settings(mock_settings)
            with pytest.raises(IdTokenVerificationError):
                await svc.verify_id_token(token)

    @pytest.mark.asyncio
    async def test_nonce_mismatch_rejected(self):
        pem, jwk = _rsa_keypair()
        token = jwt.encode(
            self._claims(nonce="token-nonce"),
            pem,
            algorithm="RS256",
            headers={"kid": "test-kid"},
        )
        svc, session_ctx = self._service_with_jwks({"keys": [jwk]})
        with (
            mock.patch("app.services.oauth_service.settings") as mock_settings,
            mock.patch("aiohttp.ClientSession", return_value=session_ctx),
        ):
            self._settings(mock_settings)
            with pytest.raises(IdTokenVerificationError):
                await svc.verify_id_token(token, expected_nonce="expected-nonce")

    @pytest.mark.asyncio
    async def test_symmetric_algorithm_rejected(self):
        _pem, jwk = _rsa_keypair()
        token = jwt.encode(
            self._claims(), "shared-secret", algorithm="HS256", headers={"kid": "test-kid"}
        )
        svc, session_ctx = self._service_with_jwks({"keys": [jwk]})
        with (
            mock.patch("app.services.oauth_service.settings") as mock_settings,
            mock.patch("aiohttp.ClientSession", return_value=session_ctx),
        ):
            self._settings(mock_settings)
            with pytest.raises(IdTokenVerificationError):
                await svc.verify_id_token(token)

    @pytest.mark.asyncio
    async def test_unavailable_without_jwks_endpoint(self):
        svc = OAuthService()
        token = jwt.encode(self._claims(), "secret", algorithm="HS256")
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_client_id = "nukelab-client"
            mock_settings.oauth_jwks_url = ""
            mock_settings.oauth_issuer = ""
            mock_settings.oauth_discovery_url = None
            with pytest.raises(IdTokenVerificationUnavailable):
                await svc.verify_id_token(token)


class TestExtractUserDataVerification:
    """email_verified normalization and provider identification."""

    def test_email_verified_true_bool_and_string(self):
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_username_claim = "preferred_username"
            mock_settings.oauth_email_claim = "email"
            mock_settings.oauth_name_claim = "name"
            mock_settings.oauth_discovery_url = ""
            mock_settings.oauth_authorize_url = ""
            mock_settings.oauth_token_url = ""
            mock_settings.oauth_userdata_url = ""
            mock_settings.oauth_logout_url = ""
            mock_settings.oauth_provider_name = "Example IdP"

            assert (
                svc.extract_user_data({"sub": "1", "email_verified": True})["email_verified"]
                is True
            )
            assert (
                svc.extract_user_data({"sub": "1", "email_verified": "true"})["email_verified"]
                is True
            )
            assert (
                svc.extract_user_data({"sub": "1", "email_verified": False})["email_verified"]
                is False
            )
            assert svc.extract_user_data({"sub": "1"})["email_verified"] is False

    def test_provider_prefers_issuer_claim(self):
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            mock_settings.oauth_username_claim = "preferred_username"
            mock_settings.oauth_email_claim = "email"
            mock_settings.oauth_name_claim = "name"
            mock_settings.oauth_discovery_url = "https://discovery.example.com/.well-known"
            mock_settings.oauth_authorize_url = ""
            mock_settings.oauth_token_url = ""
            mock_settings.oauth_userdata_url = ""
            mock_settings.oauth_logout_url = ""
            mock_settings.oauth_provider_name = "Example IdP"

            result = svc.extract_user_data(
                {"sub": "1", "iss": "https://issuer.example.com/realms/x"}
            )
            assert result["provider"] == "https://issuer.example.com/realms/x"
            assert result["issuer"] == "https://issuer.example.com/realms/x"
            fallback = svc.extract_user_data({"sub": "1"})
            assert fallback["provider"] == "discovery.example.com"


class TestOAuthServiceEdges:
    """Discovery/JWKS malformations, endpoint fallbacks, and PKCE."""

    def _mock_settings(self, mock_settings, **overrides):
        defaults = {
            "oauth_client_id": "nukelab-client",
            "oauth_client_secret": "secret",
            "oauth_discovery_url": "",
            "oauth_authorize_url": "",
            "oauth_token_url": "",
            "oauth_userdata_url": "",
            "oauth_logout_url": "",
            "oauth_jwks_url": "",
            "oauth_issuer": "",
            "oauth_callback_url": "http://localhost/callback",
            "oauth_scope": "openid",
            "oauth_pkce_enabled": False,
            "oauth_provider_name": "",
        }
        defaults.update(overrides)
        for key, value in defaults.items():
            setattr(mock_settings, key, value)
        return mock_settings

    @pytest.mark.asyncio
    async def test_discovery_non_object_document_is_ignored(self):
        svc = OAuthService()
        mock_response = mock.AsyncMock()
        mock_response.json = mock.AsyncMock(return_value=["not", "an", "object"])
        mock_response.raise_for_status = mock.Mock()
        mock_session = mock.AsyncMock()
        mock_session.get = mock.Mock(return_value=_make_async_context_manager(mock_response))
        with (
            mock.patch("app.services.oauth_service.settings") as mock_settings,
            mock.patch(
                "aiohttp.ClientSession", return_value=_make_async_context_manager(mock_session)
            ),
        ):
            self._mock_settings(
                mock_settings, oauth_discovery_url="https://idp.example.com/.well-known"
            )
            assert await svc._load_discovery() == {}
        assert svc._discovery_loaded is False

    def test_provider_identifier_hostname_fallback(self):
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            self._mock_settings(
                mock_settings, oauth_discovery_url="https://idp.example.com/.well-known"
            )
            assert svc.get_provider_identifier({}) == "idp.example.com"
            assert svc.get_provider_identifier(None) == "idp.example.com"

    def test_select_jwk_branches(self):
        select_jwk = OAuthService._select_jwk
        keys = [{"kid": "a", "kty": "RSA"}, {"kid": "b", "kty": "RSA"}]
        assert select_jwk({"keys": keys}, "b") == keys[1]
        assert select_jwk({"keys": keys}, "missing") is None
        assert select_jwk({"keys": keys[:1]}, None) == keys[0]
        assert select_jwk({"keys": keys}, None) is None
        assert select_jwk({"keys": ["junk", keys[0]]}, None) is None
        assert select_jwk({}, "a") is None

    @pytest.mark.asyncio
    async def test_fetch_jwks_malformed_document_rejected(self):
        svc = OAuthService()
        for document in ({"nope": True}, ["not-a-dict"], {"keys": "not-a-list"}):
            mock_response = mock.AsyncMock()
            mock_response.json = mock.AsyncMock(return_value=document)
            mock_response.raise_for_status = mock.Mock()
            mock_session = mock.AsyncMock()
            mock_session.get = mock.Mock(return_value=_make_async_context_manager(mock_response))
            with mock.patch(
                "aiohttp.ClientSession", return_value=_make_async_context_manager(mock_session)
            ):
                with pytest.raises(IdTokenVerificationError, match="malformed"):
                    await svc._fetch_jwks("https://idp.example.com/jwks", force=True)

    def _verify_svc(self, mock_settings, jwks_doc):
        svc = OAuthService()
        svc.discovery_data = {
            "issuer": "https://auth.example.com",
            "jwks_uri": "https://auth.example.com/jwks",
        }
        svc._discovery_loaded = True
        self._mock_settings(
            mock_settings,
            oauth_client_id="nukelab-client",
            oauth_discovery_url="http://discovery/.well-known",
        )
        mock_response = mock.AsyncMock()
        mock_response.json = mock.AsyncMock(return_value=jwks_doc)
        mock_response.raise_for_status = mock.Mock()
        mock_session = mock.AsyncMock()
        mock_session.get = mock.Mock(return_value=_make_async_context_manager(mock_response))
        return svc, _make_async_context_manager(mock_session)

    def _claims(self, **overrides):
        claims = {
            "sub": "user-1",
            "iss": "https://auth.example.com",
            "aud": "nukelab-client",
            "exp": int(time.time()) + 3600,
        }
        claims.update(overrides)
        return claims

    @pytest.mark.asyncio
    async def test_verify_unknown_kid_rejected_after_refresh(self):
        pem, jwk = _rsa_keypair()
        token = jwt.encode(
            self._claims(), pem, algorithm="RS256", headers={"kid": "rotated-out-kid"}
        )
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            svc, session_ctx = self._verify_svc(mock_settings, {"keys": [jwk]})
            with mock.patch("aiohttp.ClientSession", return_value=session_ctx):
                with pytest.raises(IdTokenVerificationError, match="Unknown ID token signing key"):
                    await svc.verify_id_token(token)

    @pytest.mark.asyncio
    async def test_verify_invalid_signing_key_rejected(self):
        pem, _jwk = _rsa_keypair()
        token = jwt.encode(self._claims(), pem, algorithm="RS256", headers={"kid": "test-kid"})
        broken_jwk = {"kid": "test-kid", "kty": "oct", "k": "not-valid-key-material!!!"}
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            svc, session_ctx = self._verify_svc(mock_settings, {"keys": [broken_jwk]})
            with mock.patch("aiohttp.ClientSession", return_value=session_ctx):
                with pytest.raises(IdTokenVerificationError):
                    await svc.verify_id_token(token)

    @pytest.mark.asyncio
    async def test_verify_issuer_falls_back_to_settings(self):
        pem, jwk = _rsa_keypair()
        token = jwt.encode(self._claims(), pem, algorithm="RS256", headers={"kid": "test-kid"})
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            svc, session_ctx = self._verify_svc(mock_settings, {"keys": [jwk]})
            # Discovery knows the JWKS URI but not the issuer; settings supply it.
            svc.discovery_data = {"jwks_uri": "https://auth.example.com/jwks"}
            mock_settings.oauth_issuer = "https://auth.example.com"
            with mock.patch("aiohttp.ClientSession", return_value=session_ctx):
                claims = await svc.verify_id_token(token)
            assert claims["iss"] == "https://auth.example.com"

    @pytest.mark.asyncio
    async def test_exchange_code_without_token_url_raises(self):
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            self._mock_settings(mock_settings)
            with pytest.raises(ValueError, match="token URL not configured"):
                await svc.exchange_code("the-code")

    @pytest.mark.asyncio
    async def test_userinfo_without_endpoint_returns_empty(self):
        svc = OAuthService()
        with mock.patch("app.services.oauth_service.settings") as mock_settings:
            self._mock_settings(mock_settings)
            assert await svc.get_user_info("access-token") == {}

    def test_generate_pkce_pair_verifies(self):
        import base64 as _b64
        import hashlib as _hashlib

        svc = OAuthService()
        verifier, challenge = svc.generate_pkce()
        expected = (
            _b64.urlsafe_b64encode(_hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        )
        assert challenge == expected
        assert len(verifier) >= 64
        assert svc.generate_state() != svc.generate_state()
        assert svc.generate_nonce() != svc.generate_nonce()
