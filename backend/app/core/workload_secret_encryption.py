# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""AES-256-GCM encryption for scoped workload secrets.

Keys come only from ``WORKLOAD_SECRET_ENCRYPTION_KEYS`` (comma-separated
``key_id:base64-32-byte-key`` pairs; the first pair is the current encryption
key and the rest form the decrypt keyring). They are never derived from the
JWT secret or any other platform secret. Settings are imported lazily so the
config validator can reuse :func:`parse_keyring` without a circular import.
"""

import base64
import binascii
import os
import re
import uuid
from dataclasses import dataclass

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_KEY_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}\Z")
_NONCE_BYTES = 12
_KEY_BYTES = 32
MAX_SECRET_VALUE_BYTES = 8192


class SecretUnavailableError(Exception):
    """No usable workload-secret key is configured."""


class SecretDecryptError(Exception):
    """Ciphertext did not authenticate for the bound owner/secret/version."""


@dataclass(frozen=True, slots=True)
class WorkloadKeyring:
    """Parsed encryption keys: ``current`` encrypts, ``keys`` decrypts."""

    current_key_id: str
    keys: dict[str, bytes]


def parse_keyring(value: str) -> WorkloadKeyring:
    """Parse the ``key_id:base64`` setting; empty means unconfigured.

    Raises ``ValueError`` for malformed entries, duplicate key ids, or keys
    that are not 32 bytes after base64 decoding.
    """
    if value is None:
        raise ValueError("workload secret keys are required")
    text = value.strip()
    if not text:
        raise ValueError("workload secret keys are not configured")
    keys: dict[str, bytes] = {}
    order: list[str] = []
    for entry in text.split(","):
        entry = entry.strip()
        if not entry:
            raise ValueError("empty workload secret key entry")
        key_id, separator, encoded = entry.partition(":")
        if not separator or not _KEY_ID_RE.fullmatch(key_id):
            raise ValueError("malformed workload secret key id")
        if key_id in keys:
            raise ValueError("duplicate workload secret key id")
        try:
            # Accept standard and URL-safe base64 alphabets.
            padded = encoded.strip() + "=" * (-len(encoded.strip()) % 4)
            raw = base64.b64decode(padded, altchars=b"-_", validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("malformed workload secret key material") from exc
        if len(raw) != _KEY_BYTES:
            raise ValueError("workload secret keys must be 32 bytes")
        keys[key_id] = raw
        order.append(key_id)
    return WorkloadKeyring(current_key_id=order[0], keys=keys)


def configured_keyring() -> WorkloadKeyring | None:
    """Return the configured keyring, or None when unavailable/malformed."""
    from app.config import settings

    raw = (settings.workload_secret_encryption_keys or "").strip()
    if not raw:
        return None
    try:
        return parse_keyring(raw)
    except ValueError:
        return None


def secrets_configured() -> bool:
    """Whether secret encryption can be performed right now."""
    return configured_keyring() is not None


def secrets_enabled() -> bool:
    """The pilot flag plus a usable keyring (capability/admission gate)."""
    from app.config import settings

    return bool(settings.batch_jobs_secrets_enabled) and secrets_configured()


def aad_for(owner_id: uuid.UUID | str, secret_id: uuid.UUID | str, version: int) -> bytes:
    """Bind ciphertext to one owner, secret and version."""
    return f"{owner_id}|{secret_id}|{int(version)}".encode()


def encrypt_secret_value(
    plaintext: str | bytes,
    *,
    owner_id: uuid.UUID | str,
    secret_id: uuid.UUID | str,
    version: int,
    keyring: WorkloadKeyring | None = None,
) -> tuple[str, str]:
    """Encrypt with the current key; returns ``(key_id, stored_ciphertext)``.

    The stored form is base64(nonce || AES-GCM ciphertext+tag).
    """
    ring = keyring or configured_keyring()
    if ring is None:
        raise SecretUnavailableError("workload secret encryption is not configured")
    data = plaintext.encode("utf-8") if isinstance(plaintext, str) else bytes(plaintext)
    if len(data) > MAX_SECRET_VALUE_BYTES:
        raise ValueError("workload secret value exceeds the size bound")
    nonce = os.urandom(_NONCE_BYTES)
    ciphertext = AESGCM(ring.keys[ring.current_key_id]).encrypt(
        nonce, data, aad_for(owner_id, secret_id, version)
    )
    return ring.current_key_id, base64.b64encode(nonce + ciphertext).decode("ascii")


def decrypt_secret_value(
    stored_ciphertext: str,
    *,
    key_id: str,
    owner_id: uuid.UUID | str,
    secret_id: uuid.UUID | str,
    version: int,
    keyring: WorkloadKeyring | None = None,
) -> bytes:
    """Decrypt a pinned version; AAD or key mismatch fails closed."""
    ring = keyring or configured_keyring()
    if ring is None:
        raise SecretUnavailableError("workload secret encryption is not configured")
    key = ring.keys.get(key_id)
    if key is None:
        raise SecretDecryptError("unknown workload secret key")
    try:
        raw = base64.b64decode(stored_ciphertext.encode("ascii"), validate=True)
    except (binascii.Error, ValueError, UnicodeEncodeError) as exc:
        raise SecretDecryptError("malformed workload secret ciphertext") from exc
    if len(raw) <= _NONCE_BYTES:
        raise SecretDecryptError("malformed workload secret ciphertext")
    nonce, ciphertext = raw[:_NONCE_BYTES], raw[_NONCE_BYTES:]
    try:
        return AESGCM(key).decrypt(nonce, ciphertext, aad_for(owner_id, secret_id, version))
    except InvalidTag as exc:
        raise SecretDecryptError("workload secret authentication failed") from exc


__all__ = [
    "MAX_SECRET_VALUE_BYTES",
    "SecretDecryptError",
    "SecretUnavailableError",
    "WorkloadKeyring",
    "aad_for",
    "configured_keyring",
    "decrypt_secret_value",
    "encrypt_secret_value",
    "parse_keyring",
    "secrets_configured",
    "secrets_enabled",
]
