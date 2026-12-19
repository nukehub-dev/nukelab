# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""AES-GCM workload-secret encryption: AAD binding and keyring rotation."""

import base64
import os
import uuid

import pytest

from app.config import settings
from app.core.workload_secret_encryption import (
    SecretDecryptError,
    SecretUnavailableError,
    decrypt_secret_value,
    encrypt_secret_value,
    parse_keyring,
    secrets_enabled,
)


def _key(seed: bytes) -> str:
    return base64.b64encode(seed).decode()


KEY_A = _key(b"A" * 32)
KEY_B = _key(b"B" * 32)
OWNER = uuid.uuid4()
SECRET = uuid.uuid4()


def test_roundtrip_binds_owner_secret_and_version():
    ring = parse_keyring(f"k1:{KEY_A}")
    key_id, ciphertext = encrypt_secret_value(
        "s3cr3t-value", owner_id=OWNER, secret_id=SECRET, version=1, keyring=ring
    )
    assert key_id == "k1"
    assert "s3cr3t-value" not in ciphertext
    plaintext = decrypt_secret_value(
        ciphertext, key_id=key_id, owner_id=OWNER, secret_id=SECRET, version=1, keyring=ring
    )
    assert plaintext == b"s3cr3t-value"


@pytest.mark.parametrize(
    "owner_id,secret_id,version",
    [
        (uuid.uuid4(), SECRET, 1),
        (OWNER, uuid.uuid4(), 1),
        (OWNER, SECRET, 2),
    ],
)
def test_aad_tamper_fails_closed(owner_id, secret_id, version):
    ring = parse_keyring(f"k1:{KEY_A}")
    key_id, ciphertext = encrypt_secret_value(
        "s3cr3t-value", owner_id=OWNER, secret_id=SECRET, version=1, keyring=ring
    )
    with pytest.raises(SecretDecryptError):
        decrypt_secret_value(
            ciphertext,
            key_id=key_id,
            owner_id=owner_id,
            secret_id=secret_id,
            version=version,
            keyring=ring,
        )


def test_tampered_ciphertext_fails():
    ring = parse_keyring(f"k1:{KEY_A}")
    key_id, ciphertext = encrypt_secret_value(
        "value", owner_id=OWNER, secret_id=SECRET, version=1, keyring=ring
    )
    raw = bytearray(base64.b64decode(ciphertext))
    raw[-1] ^= 1
    with pytest.raises(SecretDecryptError):
        decrypt_secret_value(
            base64.b64encode(bytes(raw)).decode(),
            key_id=key_id,
            owner_id=OWNER,
            secret_id=SECRET,
            version=1,
            keyring=ring,
        )


def test_keyring_rotation_decrypts_old_versions():
    old_ring = parse_keyring(f"old:{KEY_A}")
    key_id, ciphertext = encrypt_secret_value(
        "legacy", owner_id=OWNER, secret_id=SECRET, version=3, keyring=old_ring
    )
    rotated = parse_keyring(f"new:{KEY_B},old:{KEY_A}")
    plaintext = decrypt_secret_value(
        ciphertext, key_id=key_id, owner_id=OWNER, secret_id=SECRET, version=3, keyring=rotated
    )
    assert plaintext == b"legacy"
    # New encryptions use the first (current) key.
    new_key_id, _ = encrypt_secret_value(
        "fresh", owner_id=OWNER, secret_id=SECRET, version=4, keyring=rotated
    )
    assert new_key_id == "new"
    # A dropped key cannot decrypt.
    with pytest.raises(SecretDecryptError):
        decrypt_secret_value(
            ciphertext,
            key_id=key_id,
            owner_id=OWNER,
            secret_id=SECRET,
            version=3,
            keyring=parse_keyring(f"new:{KEY_B}"),
        )


@pytest.mark.parametrize(
    "value",
    [
        "",
        "no-colon-here",
        f"k1:{_key(b'short')}",
        f"k1:{KEY_A},k1:{KEY_B}",
        f"bad id!:{KEY_A}",
        "k1:not-base64!!!",
        f"k1:{KEY_A},",
    ],
)
def test_malformed_keyring_rejected(value):
    with pytest.raises(ValueError):
        parse_keyring(value)


def test_unconfigured_keyring_is_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", "")
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", True)
    assert not secrets_enabled()
    with pytest.raises(SecretUnavailableError):
        encrypt_secret_value("x", owner_id=OWNER, secret_id=SECRET, version=1)


def test_enabled_requires_flag_and_keys(monkeypatch):
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", f"k1:{KEY_A}")
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", False)
    assert not secrets_enabled()
    monkeypatch.setattr(settings, "batch_jobs_secrets_enabled", True)
    assert secrets_enabled()
    # Random key material round-trips through settings-based encryption.
    key_id, ciphertext = encrypt_secret_value(
        os.urandom(16).hex(), owner_id=OWNER, secret_id=SECRET, version=1
    )
    assert decrypt_secret_value(
        ciphertext, key_id=key_id, owner_id=OWNER, secret_id=SECRET, version=1
    )


def test_parse_keyring_none_is_required_error():
    with pytest.raises(ValueError, match="required"):
        parse_keyring(None)


def test_configured_keyring_malformed_setting_is_none(monkeypatch):
    from app.core.workload_secret_encryption import configured_keyring, secrets_configured

    monkeypatch.setattr(settings, "workload_secret_encryption_keys", "not-a-valid-keyring")
    assert configured_keyring() is None
    assert not secrets_configured()


def test_oversized_value_rejected_at_bound():
    from app.core.workload_secret_encryption import MAX_SECRET_VALUE_BYTES

    ring = parse_keyring(f"k1:{KEY_A}")
    with pytest.raises(ValueError, match="size bound"):
        encrypt_secret_value(
            "x" * (MAX_SECRET_VALUE_BYTES + 1),
            owner_id=OWNER,
            secret_id=SECRET,
            version=1,
            keyring=ring,
        )


def test_decrypt_without_keyring_is_unavailable(monkeypatch):
    monkeypatch.setattr(settings, "workload_secret_encryption_keys", "")
    with pytest.raises(SecretUnavailableError):
        decrypt_secret_value("AAAA", key_id="k1", owner_id=OWNER, secret_id=SECRET, version=1)


def test_malformed_ciphertext_fails_closed():
    ring = parse_keyring(f"k1:{KEY_A}")
    with pytest.raises(SecretDecryptError, match="malformed"):
        decrypt_secret_value(
            "!!!not-base64!!!",
            key_id="k1",
            owner_id=OWNER,
            secret_id=SECRET,
            version=1,
            keyring=ring,
        )
    # Valid base64 but shorter than a nonce: still malformed, never a crash.
    short = base64.b64encode(b"tiny").decode()
    with pytest.raises(SecretDecryptError, match="malformed"):
        decrypt_secret_value(
            short, key_id="k1", owner_id=OWNER, secret_id=SECRET, version=1, keyring=ring
        )
