# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Request body size limit middleware.

Prevents abuse from oversized request bodies (e.g., multi-gigabyte JSON payloads).
Checks Content-Length header when available; for chunked transfer encoding,
counts bytes as they stream through and aborts if the limit is exceeded.

Returns 413 Payload Too Large if the limit is exceeded.
"""

import re

from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.logging import get_logger

# The volume file upload route streams multipart bodies larger than the
# generic JSON request cap; it gets its own configured cap (which also bounds
# the actual file bytes in the handler). All other routes keep ``max_size``.
_VOLUME_UPLOAD_PATH_RE = re.compile(r"^/api/volumes/[^/]+/files$")

logger = get_logger(__name__)


class RequestBodyTooLarge(Exception):
    """Raised when an incoming request body exceeds the configured maximum size."""

    def __init__(self, max_size: int, bytes_received: int):
        self.max_size = max_size
        self.bytes_received = bytes_received
        super().__init__(
            f"Request body too large: {bytes_received} bytes exceeds maximum {max_size} bytes"
        )


class RequestSizeLimitMiddleware:
    """ASGI middleware that enforces a maximum request body size."""

    def __init__(
        self,
        app: ASGIApp,
        max_size: int = 10 * 1024 * 1024,  # 10 MB default
        *,
        upload_max_size: int | None = None,
    ):
        self.app = app
        self.max_size = max_size
        self.upload_max_size = upload_max_size

    def _effective_limit(self, scope: Scope) -> int:
        if (
            self.upload_max_size is not None
            and scope.get("method") == "POST"
            and _VOLUME_UPLOAD_PATH_RE.match(scope.get("path", ""))
        ):
            # Multipart framing adds a small overhead over the file bytes.
            return max(self.max_size, self.upload_max_size + 1024 * 1024)
        return self.max_size

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        limit = self._effective_limit(scope)
        content_length = self._get_content_length(scope)

        # Fast path: Content-Length header tells us the size upfront
        if content_length is not None and content_length > limit:
            await self._reject(send, content_length, limit)
            return

        # Slow path: no Content-Length (chunked) — wrap receive to count bytes
        if content_length is None:
            receive = self._wrap_receive(receive, limit)

        await self.app(scope, receive, send)

    def _get_content_length(self, scope: Scope) -> int | None:
        for name, value in scope.get("headers", []):
            if name.lower() == b"content-length":
                try:
                    return int(value.decode("ascii"))
                except (ValueError, UnicodeDecodeError):
                    return None
        return None

    def _wrap_receive(self, receive: Receive, limit: int | None = None) -> Receive:
        """Wrap the receive channel to count bytes and abort if limit exceeded."""
        bytes_received = 0
        limit = self.max_size if limit is None else limit

        async def wrapped_receive():
            nonlocal bytes_received
            message = await receive()
            if message.get("type") == "http.request":
                body = message.get("body", b"")
                bytes_received += len(body)
                if bytes_received > limit:
                    logger.warning(
                        "request_body_limit_exceeded",
                        extra={
                            "max_size": limit,
                            "bytes_received": bytes_received,
                        },
                    )
                    raise RequestBodyTooLarge(limit, bytes_received)
            return message

        return wrapped_receive

    async def _reject(self, send: Send, content_length: int, limit: int | None = None) -> None:
        import json

        effective = self.max_size if limit is None else limit
        body = json.dumps(
            {
                "detail": f"Request body too large. Maximum allowed is {effective} bytes.",
                "max_size": effective,
            }
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": 413,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})
