# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""OAuth/OIDC authentication service with discovery support."""

import base64
import hashlib
import secrets
from typing import Any
from urllib.parse import urlencode

import aiohttp
import jwt

from app.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)

_ALLOWED_ID_TOKEN_ALGORITHMS = (
    "RS256",
    "RS384",
    "RS512",
    "ES256",
    "ES384",
    "ES512",
    "PS256",
    "PS384",
    "PS512",
    "EdDSA",
)


class IdTokenVerificationError(ValueError):
    """An ID token failed JWKS signature or claims verification."""


class IdTokenVerificationUnavailable(IdTokenVerificationError):
    """ID-token verification cannot run because no JWKS endpoint is known."""


class OAuthService:
    """Handle OAuth 2.0 / OIDC authentication flows."""

    def __init__(self):
        self.discovery_data: dict[str, Any] | None = None
        self._discovery_loaded = False
        self._jwks_cache: dict[str, dict[str, Any]] = {}

    @property
    def is_configured(self) -> bool:
        """Check if OAuth is properly configured."""
        return bool(
            settings.oauth_client_id
            and settings.oauth_client_secret
            and (settings.oauth_discovery_url or settings.oauth_authorize_url)
        )

    async def _load_discovery(self) -> dict[str, Any]:
        """Load OIDC discovery document if URL is configured.

        Only a successful fetch is cached. A failure leaves
        ``_discovery_loaded`` unset so the next call retries instead of
        permanently falling back to manual endpoints for the process life.
        """
        if self._discovery_loaded:
            return self.discovery_data or {}

        if not settings.oauth_discovery_url:
            return {}

        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10.0)) as session:
                async with session.get(settings.oauth_discovery_url) as response:
                    response.raise_for_status()
                    data = await response.json()
        except Exception:
            logger.exception("OAuth discovery failed")
            return {}

        if not isinstance(data, dict):
            logger.warning("OAuth discovery did not return a JSON object")
            return {}

        self.discovery_data = data
        self._discovery_loaded = True
        return self.discovery_data

    def _get_endpoint(self, endpoint_type: str) -> str | None:
        """Get endpoint URL from discovery or manual config."""
        # Try discovery first
        if self.discovery_data:
            discovery_map = {
                "authorize": "authorization_endpoint",
                "token": "token_endpoint",
                "userinfo": "userinfo_endpoint",
                "logout": "end_session_endpoint",
            }
            key = discovery_map.get(endpoint_type)
            if key and key in self.discovery_data:
                return self.discovery_data[key]

        # Fall back to manual config
        manual_map = {
            "authorize": settings.oauth_authorize_url,
            "token": settings.oauth_token_url,
            "userinfo": settings.oauth_userdata_url,
            "logout": settings.oauth_logout_url,
        }
        return manual_map.get(endpoint_type)

    def _setting_str(self, value: Any) -> str:
        return value if isinstance(value, str) else ""

    def get_provider_identifier(self, claims: dict[str, Any] | None = None) -> str:
        """Return the real provider/issuer identifier for ``oauth_provider``.

        Prefers the verified ``iss`` claim, then the discovered issuer, then
        the configured provider hostname. Falls back to the configured
        provider name (or ``"oauth"``) only when nothing else is known.
        """
        issuer = self._setting_str((claims or {}).get("iss"))
        if issuer:
            return issuer[:255]
        discovered = self._setting_str((self.discovery_data or {}).get("issuer"))
        if discovered:
            return discovered[:255]
        from urllib.parse import urlparse

        for candidate in (
            settings.oauth_discovery_url,
            settings.oauth_authorize_url,
            settings.oauth_token_url,
            settings.oauth_userdata_url,
            settings.oauth_logout_url,
        ):
            url = self._setting_str(candidate)
            if url:
                host = urlparse(url).hostname
                if host:
                    return host[:255]
        provider_name = self._setting_str(settings.oauth_provider_name)
        return provider_name[:255] if provider_name else "oauth"

    async def _fetch_jwks(self, jwks_uri: str, force: bool = False) -> dict[str, Any]:
        """Fetch (and cache) a JWKS document; only successes are cached."""
        if not force and jwks_uri in self._jwks_cache:
            return self._jwks_cache[jwks_uri]
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10.0)) as session:
                async with session.get(jwks_uri) as response:
                    response.raise_for_status()
                    data = await response.json()
        except Exception as exc:
            raise IdTokenVerificationError("Failed to fetch provider JWKS") from exc
        if not isinstance(data, dict) or not isinstance(data.get("keys"), list):
            raise IdTokenVerificationError("Provider JWKS is malformed")
        self._jwks_cache[jwks_uri] = data
        return data

    @staticmethod
    def _select_jwk(jwks: dict[str, Any], kid: str | None) -> dict[str, Any] | None:
        keys = jwks.get("keys") or []
        if kid:
            for key in keys:
                if isinstance(key, dict) and key.get("kid") == kid:
                    return key
            return None
        if len(keys) == 1 and isinstance(keys[0], dict):
            return keys[0]
        return None

    async def verify_id_token(
        self, id_token: str, expected_nonce: str | None = None
    ) -> dict[str, Any]:
        """Verify an ID token against the provider JWKS.

        Checks signature, issuer (when known), audience (the configured
        client ID), expiry/required claims, and the nonce when one was sent
        with the authorization request. Raises
        ``IdTokenVerificationUnavailable`` when no JWKS endpoint is known
        (no discovery document and no manual ``oauth_jwks_url``), and
        ``IdTokenVerificationError`` for every signature/claims failure.
        Symmetric (``HS*``) and ``none`` algorithms are never accepted.
        """
        await self._load_discovery()

        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.InvalidTokenError as exc:
            raise IdTokenVerificationError("Malformed ID token") from exc

        jwks_uri = self._setting_str((self.discovery_data or {}).get("jwks_uri")) or (
            self._setting_str(settings.oauth_jwks_url) or None
        )
        if not jwks_uri:
            raise IdTokenVerificationUnavailable("No JWKS endpoint configured")

        algorithm = header.get("alg")
        if algorithm not in _ALLOWED_ID_TOKEN_ALGORITHMS:
            raise IdTokenVerificationError(f"Unsupported ID token algorithm: {algorithm!r}")

        kid = header.get("kid") if isinstance(header.get("kid"), str) else None
        jwk = self._select_jwk(await self._fetch_jwks(jwks_uri), kid)
        if jwk is None:
            # Possible key rotation: refresh once before failing closed.
            jwk = self._select_jwk(await self._fetch_jwks(jwks_uri, force=True), kid)
        if jwk is None:
            raise IdTokenVerificationError("Unknown ID token signing key")

        try:
            signing_key = jwt.PyJWK(jwk, algorithm=algorithm).key
        except Exception as exc:
            raise IdTokenVerificationError("Invalid provider signing key") from exc

        expected_issuer = (
            self._setting_str((self.discovery_data or {}).get("issuer"))
            or self._setting_str(settings.oauth_issuer)
            or None
        )
        audience = self._setting_str(settings.oauth_client_id) or None
        try:
            claims = jwt.decode(
                id_token,
                signing_key,
                algorithms=[algorithm],
                audience=audience,
                issuer=expected_issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.InvalidTokenError as exc:
            raise IdTokenVerificationError("ID token verification failed") from exc

        if expected_nonce is not None and claims.get("nonce") != expected_nonce:
            raise IdTokenVerificationError("ID token nonce mismatch")
        return claims

    async def get_authorize_url(
        self, state: str, code_challenge: str | None = None, nonce: str | None = None
    ) -> str:
        """Build OAuth authorization URL."""
        await self._load_discovery()

        authorize_url = self._get_endpoint("authorize")
        if not authorize_url:
            raise ValueError("OAuth authorize URL not configured")

        params = {
            "client_id": settings.oauth_client_id,
            "response_type": "code",
            "redirect_uri": settings.oauth_callback_url,
            "scope": settings.oauth_scope,
            "state": state,
        }

        if nonce:
            params["nonce"] = nonce

        # Add PKCE if enabled
        if settings.oauth_pkce_enabled and code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"

        query = urlencode(params)
        return f"{authorize_url}?{query}"

    async def exchange_code(self, code: str, code_verifier: str | None = None) -> dict[str, Any]:
        """Exchange authorization code for tokens."""
        await self._load_discovery()

        token_url = self._get_endpoint("token")
        if not token_url:
            raise ValueError("OAuth token URL not configured")

        data = {
            "grant_type": "authorization_code",
            "client_id": settings.oauth_client_id,
            "client_secret": settings.oauth_client_secret,
            "code": code,
            "redirect_uri": settings.oauth_callback_url,
        }

        if settings.oauth_pkce_enabled and code_verifier:
            data["code_verifier"] = code_verifier

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10.0)) as session:
            async with session.post(token_url, data=data) as response:
                response.raise_for_status()
                return await response.json()

    async def get_user_info(self, access_token: str) -> dict[str, Any]:
        """Fetch user info from OAuth provider."""
        await self._load_discovery()

        userinfo_url = self._get_endpoint("userinfo")
        if not userinfo_url:
            # If no userinfo endpoint, decode ID token
            return {}

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10.0)) as session:
            async with session.get(
                userinfo_url, headers={"Authorization": f"Bearer {access_token}"}
            ) as response:
                response.raise_for_status()
                return await response.json()

    async def get_logout_url(self, post_logout_redirect_uri: str) -> str | None:
        """Build the OIDC RP-initiated logout URL.

        Returns None when the provider exposes no end-session endpoint and no
        manual logout URL is configured — callers then do a local-only logout.
        """
        await self._load_discovery()

        end_session_url = self._get_endpoint("logout")
        if not end_session_url:
            return None

        params = {
            "client_id": settings.oauth_client_id,
            "post_logout_redirect_uri": post_logout_redirect_uri,
        }
        return f"{end_session_url}?{urlencode(params)}"

    def generate_state(self) -> str:
        """Generate a random state parameter."""
        return secrets.token_urlsafe(32)

    def generate_nonce(self) -> str:
        """Generate a random OIDC nonce bound to the authorization request."""
        return secrets.token_urlsafe(32)

    def generate_pkce(self) -> tuple[str, str]:
        """Generate PKCE code verifier and challenge."""
        verifier = secrets.token_urlsafe(64)
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
            .decode()
            .rstrip("=")
        )
        return verifier, challenge

    def extract_user_data(self, userinfo: dict[str, Any]) -> dict[str, Any]:
        """Extract normalized user data from OAuth provider response."""
        username_claim = settings.oauth_username_claim
        email_claim = settings.oauth_email_claim
        name_claim = settings.oauth_name_claim

        username = (
            userinfo.get(username_claim)
            or userinfo.get("sub")
            or userinfo.get("email", "").split("@")[0]
        )
        email = userinfo.get(email_claim) or userinfo.get("email", "")

        # Parse name
        full_name = userinfo.get(name_claim, "")
        first_name = userinfo.get("given_name", "")
        last_name = userinfo.get("family_name", "")
        if full_name and not (first_name or last_name):
            parts = full_name.split(" ", 1)
            first_name = parts[0]
            last_name = parts[1] if len(parts) > 1 else ""

        # Extract extra profile fields if provider sends them
        extra_profile = {}
        for key in ["organization", "department", "about", "occupation"]:
            if key in userinfo:
                extra_profile[key] = userinfo[key]

        raw_verified = userinfo.get("email_verified")
        email_verified = raw_verified is True or (
            isinstance(raw_verified, str) and raw_verified.lower() == "true"
        )

        return {
            "username": username,
            "email": email,
            "first_name": first_name,
            "last_name": last_name,
            "oauth_id": userinfo.get("sub"),
            "extra_profile": extra_profile,
            "email_verified": email_verified,
            "issuer": userinfo.get("iss"),
            "provider": self.get_provider_identifier(userinfo),
        }


# Singleton instance
oauth_service = OAuthService()
