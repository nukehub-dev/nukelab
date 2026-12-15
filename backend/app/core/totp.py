# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Manual RFC 4226/6238 TOTP implementation (SHA-1, 30s step, 6 digits).

Deliberately dependency-free (stdlib ``hmac``/``hashlib`` only) so the
authenticator surface does not depend on an additional package being
fetchable at image-build time. See the RFC test vectors in
``backend/tests/core/test_totp.py``.
"""

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote

TOTP_PERIOD_SECONDS = 30
TOTP_DIGITS = 6
TOTP_WINDOW = 1  # accept the previous/next step as well (clock drift)
_SECRET_BYTES = 20

_RECOVERY_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no ambiguous 0/O/1/I
RECOVERY_CODE_COUNT = 8


def generate_secret() -> str:
    """Return a fresh base32-encoded TOTP secret (20 random bytes)."""
    return base64.b32encode(secrets.token_bytes(_SECRET_BYTES)).decode("ascii")


def decode_secret(secret: str) -> bytes:
    """Decode a base32 secret, tolerating grouping spaces and missing padding."""
    cleaned = "".join(secret.split()).upper()
    padding = "=" * (-len(cleaned) % 8)
    return base64.b32decode(cleaned + padding)


def hotp(secret_bytes: bytes, counter: int, digits: int = TOTP_DIGITS) -> str:
    """RFC 4226 HOTP for one counter value."""
    digest = hmac.new(secret_bytes, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(binary % (10**digits)).zfill(digits)


def totp_code(secret: str, timestamp: float | None = None, digits: int = TOTP_DIGITS) -> str:
    """RFC 6238 TOTP code for ``timestamp`` (defaults to now)."""
    moment = time.time() if timestamp is None else timestamp
    counter = int(moment) // TOTP_PERIOD_SECONDS
    return hotp(decode_secret(secret), counter, digits)


def current_step(timestamp: float | None = None) -> int:
    moment = time.time() if timestamp is None else timestamp
    return int(moment) // TOTP_PERIOD_SECONDS


def verify_totp(
    secret: str,
    code: str,
    *,
    last_step: int | None = None,
    timestamp: float | None = None,
    window: int = TOTP_WINDOW,
) -> int | None:
    """Return the matched time step, or ``None`` when the code is not valid.

    Steps at or before ``last_step`` are rejected, making an accepted code
    single-use even inside its validity window (replay prevention).
    """
    normalized = "".join(code.split())
    if len(normalized) != TOTP_DIGITS or not normalized.isdigit():
        return None
    try:
        secret_bytes = decode_secret(secret)
    except Exception:  # noqa: BLE001 - a corrupt stored secret must fail closed
        return None
    step = current_step(timestamp)
    for candidate in range(step - window, step + window + 1):
        if candidate < 0 or (last_step is not None and candidate <= last_step):
            continue
        if hmac.compare_digest(hotp(secret_bytes, candidate), normalized):
            return candidate
    return None


def otpauth_uri(secret: str, account: str, issuer: str = "NukeLab") -> str:
    """Build the ``otpauth://`` provisioning URI for manual entry."""
    label = quote(f"{issuer}:{account}", safe=":")
    query = (
        f"secret={quote(secret, safe='')}"
        f"&issuer={quote(issuer, safe='')}"
        "&algorithm=SHA1"
        f"&digits={TOTP_DIGITS}"
        f"&period={TOTP_PERIOD_SECONDS}"
    )
    return f"otpauth://totp/{label}?{query}"


def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """Generate single-use recovery codes rendered as ``XXXX-XXXX``."""
    codes = []
    for _ in range(count):
        raw = "".join(secrets.choice(_RECOVERY_ALPHABET) for _ in range(8))
        codes.append(f"{raw[:4]}-{raw[4:]}")
    return codes


def normalize_recovery_code(code: str) -> str:
    return "".join(code.split()).replace("-", "").upper()


def hash_recovery_code(code: str) -> str:
    """SHA-256 of the normalized recovery code (the stored form)."""
    return hashlib.sha256(normalize_recovery_code(code).encode()).hexdigest()
