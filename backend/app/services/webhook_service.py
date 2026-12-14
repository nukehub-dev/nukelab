# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Webhook notification service with HMAC signing and retries.

System (admin-configured) endpoints add a URL policy on top of dispatch:
http/https only, no embedded credentials, and the host must not resolve to a
cloud-metadata or link-local address. RFC1918/private and loopback hosts are
deliberately allowed: these endpoints are configured by platform admins
(typically for internal chatops receivers), so the policy denies the
metadata/link-local ranges that must never be reachable rather than all
non-public space. DNS is checked separately from the HTTP connection (the
same accepted limitation as ``registry_client``); delivery re-validates so a
rebound name is re-checked at send time.
"""

import asyncio
import hashlib
import hmac
import ipaddress
import json
import socket
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

import aiohttp

_MAX_URL_LENGTH = 2048
_CONNECT_TIMEOUT_SECONDS = 3.0

# Cloud metadata endpoints that must never be a webhook target, mirroring
# the registry client's blocked set (plus the whole link-local range below).
_BLOCKED_ADDRESSES = frozenset(
    {
        ipaddress.ip_address("100.100.100.200"),
        ipaddress.ip_address("168.63.129.16"),
        ipaddress.ip_address("169.254.169.254"),
        ipaddress.ip_address("169.254.170.2"),
        ipaddress.ip_address("fd00:ec2::254"),
    }
)

Resolver = Callable[
    [str, int | None], Awaitable[list[ipaddress.IPv4Address | ipaddress.IPv6Address]]
]


class WebhookUrlError(ValueError):
    """Bounded webhook URL rejection; ``code`` is safe to surface to admins."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _is_blocked_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        return _is_blocked_address(address.ipv4_mapped)
    if address in _BLOCKED_ADDRESSES:
        return True
    # link-local covers 169.254.0.0/16 and fe80::/10 (metadata on some clouds).
    return bool(address.is_link_local or address.is_unspecified or address.is_multicast)


async def _resolve_addresses(
    host: str, port: int | None
) -> list[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=_CONNECT_TIMEOUT_SECONDS,
        )
    except (OSError, TimeoutError):
        raise WebhookUrlError("webhook_url_unresolvable") from None
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        raw = str(info[4][0]).split("%", 1)[0]
        try:
            addresses.append(ipaddress.ip_address(raw))
        except ValueError:
            continue
    return addresses


async def validate_webhook_url(
    url: str,
    *,
    resolver: Resolver | None = None,
) -> str:
    """Validate a webhook target URL against the system-webhook policy.

    Returns the stripped URL. Raises :class:`WebhookUrlError` with a bounded
    code (``webhook_url_invalid``, ``webhook_url_ssrf_blocked`` or
    ``webhook_url_unresolvable``). ``resolver`` is a test seam returning the
    addresses a host resolves to; the default uses ``getaddrinfo``.
    """
    if not isinstance(url, str) or not url or len(url) > _MAX_URL_LENGTH:
        raise WebhookUrlError("webhook_url_invalid")
    cleaned = url.strip()
    if cleaned != url or any(ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise WebhookUrlError("webhook_url_invalid")
    try:
        parts = urlsplit(cleaned)
        _ = parts.port  # raises ValueError for a malformed port
    except ValueError:
        raise WebhookUrlError("webhook_url_invalid") from None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise WebhookUrlError("webhook_url_invalid")
    if parts.username is not None or parts.password is not None:
        raise WebhookUrlError("webhook_url_invalid")

    host = parts.hostname.lower()
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked_address(literal):
            raise WebhookUrlError("webhook_url_ssrf_blocked")
        return cleaned

    resolve = resolver or _resolve_addresses
    addresses = await resolve(host, parts.port)
    if not addresses:
        raise WebhookUrlError("webhook_url_unresolvable")
    if any(_is_blocked_address(address) for address in addresses):
        raise WebhookUrlError("webhook_url_ssrf_blocked")
    return cleaned


class WebhookService:
    """Webhook dispatch service with HMAC-SHA256 signing and retries"""

    def __init__(self, secret: str | None = None):
        self.secret = secret or "nukelab-webhook-secret"

    def _sign_payload(self, payload: dict[str, Any], secret: str | None = None) -> str:
        """Generate HMAC-SHA256 signature for payload"""
        payload_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        signature = hmac.new(
            (secret or self.secret).encode(), payload_json.encode(), hashlib.sha256
        ).hexdigest()
        return signature

    async def dispatch(
        self,
        url: str,
        event: str,
        payload: dict[str, Any],
        max_retries: int = 3,
        *,
        secret: str | None = None,
        allow_redirects: bool = True,
    ) -> dict[str, Any]:
        """Dispatch webhook with retries.

        ``secret`` overrides the service secret for this delivery (system
        endpoints sign with their own per-endpoint secret).
        ``allow_redirects=False`` (system delivery) keeps a receiver from
        bouncing the POST to an unvalidated internal/metadata target.
        """

        webhook_payload = {
            "event": event,
            "timestamp": datetime.now(UTC).replace(tzinfo=None).isoformat(),
            "payload": payload,
        }

        signature = self._sign_payload(webhook_payload, secret=secret)

        headers = {
            "Content-Type": "application/json",
            "X-Nukelab-Signature": f"sha256={signature}",
            "X-Nukelab-Event": event,
        }

        last_error = None

        for attempt in range(max_retries):
            try:
                timeout = aiohttp.ClientTimeout(total=30)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.post(
                        url, json=webhook_payload, headers=headers, allow_redirects=allow_redirects
                    ) as response:
                        if response.status < 400:
                            return {
                                "success": True,
                                "status_code": response.status,
                                "attempt": attempt + 1,
                            }
                        else:
                            last_error = f"HTTP {response.status}"
            except Exception as e:
                last_error = str(e)

            if attempt < max_retries - 1:
                wait_time = 2**attempt  # Exponential backoff: 1, 2, 4 seconds
                await asyncio.sleep(wait_time)

        return {
            "success": False,
            "error": last_error,
            "attempts": max_retries,
        }

    async def dispatch_to_user(
        self, user_id: str, event: str, payload: dict[str, Any], db=None
    ) -> dict[str, Any]:
        """Dispatch webhook to user's configured webhook URL"""
        if not db:
            return {"success": False, "error": "No database session"}

        from sqlalchemy import select

        from app.models.user import User

        result = await db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()

        if not user or not user.preferences:
            return {"success": False, "error": "User not found or no preferences"}

        webhook_url = user.preferences.get("webhook_url")
        if not webhook_url:
            return {"success": False, "error": "No webhook URL configured"}

        return await self.dispatch(webhook_url, event, payload)
