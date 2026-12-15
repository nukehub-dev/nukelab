# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""RFC 4226/6238 vectors and replay/window behaviour for the manual TOTP core."""

import base64

from app.core.totp import (
    current_step,
    decode_secret,
    generate_recovery_codes,
    generate_secret,
    hash_recovery_code,
    hotp,
    normalize_recovery_code,
    otpauth_uri,
    totp_code,
    verify_totp,
)

# RFC 6238 SHA-1 test secret: ASCII "12345678901234567890".
SECRET_BYTES = b"12345678901234567890"
SECRET_B32 = base64.b32encode(SECRET_BYTES).decode("ascii")

# (unix time, 8-digit RFC 6238 SHA-1 value, 6-digit truncation)
RFC6238_VECTORS = [
    (59, "94287082", "287082"),
    (1111111109, "07081804", "081804"),
    (1111111111, "14050471", "050471"),
    (1234567890, "89005924", "005924"),
    (2000000000, "69279037", "279037"),
    (20000000000, "65353130", "353130"),
]


def test_rfc6238_sha1_vectors():
    for timestamp, eight_digit, six_digit in RFC6238_VECTORS:
        assert totp_code(SECRET_B32, timestamp=timestamp) == six_digit
        assert hotp(SECRET_BYTES, timestamp // 30, digits=8) == eight_digit


def test_rfc4226_hotp_vectors():
    expected = [
        "755224",
        "287082",
        "359152",
        "969429",
        "338314",
        "254676",
        "287922",
        "162583",
        "399871",
        "520489",
    ]
    for counter, code in enumerate(expected):
        assert hotp(SECRET_BYTES, counter) == code


def test_secret_roundtrip_and_shape():
    secret = generate_secret()
    assert len(secret) == 32
    assert len(decode_secret(secret)) == 20
    grouped = " ".join(secret.lower()[i : i + 4] for i in range(0, 32, 4))
    assert decode_secret(grouped) == decode_secret(secret)


def test_verify_window_and_replay():
    step = current_step(1_700_000_000)
    ts = step * 30 + 5
    code = totp_code(SECRET_B32, timestamp=ts)
    assert (
        verify_totp(SECRET_B32, totp_code(SECRET_B32, timestamp=ts - 30), timestamp=ts) == step - 1
    )
    assert verify_totp(SECRET_B32, code, timestamp=ts) == step
    assert (
        verify_totp(SECRET_B32, totp_code(SECRET_B32, timestamp=ts + 30), timestamp=ts) == step + 1
    )
    assert verify_totp(SECRET_B32, totp_code(SECRET_B32, timestamp=ts + 60), timestamp=ts) is None
    assert verify_totp(SECRET_B32, totp_code(SECRET_B32, timestamp=ts - 60), timestamp=ts) is None
    # Replay: the accepted step (and anything older) is rejected afterwards.
    assert verify_totp(SECRET_B32, code, last_step=step, timestamp=ts) is None
    assert verify_totp(SECRET_B32, code, last_step=step, timestamp=ts + 30) is None
    later = totp_code(SECRET_B32, timestamp=ts + 30)
    assert verify_totp(SECRET_B32, later, last_step=step, timestamp=ts + 30) == step + 1


def test_verify_rejects_malformed_codes():
    ts = 1_700_000_000
    assert verify_totp(SECRET_B32, "", timestamp=ts) is None
    assert verify_totp(SECRET_B32, "12345", timestamp=ts) is None
    assert verify_totp(SECRET_B32, "1234567", timestamp=ts) is None
    assert verify_totp(SECRET_B32, "abcdef", timestamp=ts) is None
    assert verify_totp("!!!not-base32!!!", "123456", timestamp=ts) is None
    code = totp_code(SECRET_B32, timestamp=ts)
    assert verify_totp(SECRET_B32, f"{code[:3]} {code[3:]}", timestamp=ts) is not None


def test_otpauth_uri():
    uri = otpauth_uri(SECRET_B32, "user@example.com")
    assert uri.startswith("otpauth://totp/NukeLab:user%40example.com?")
    assert f"secret={SECRET_B32}" in uri
    assert "issuer=NukeLab" in uri
    assert "algorithm=SHA1" in uri and "digits=6" in uri and "period=30" in uri


def test_recovery_codes_shape_and_hashing():
    codes = generate_recovery_codes()
    assert len(codes) == 8
    assert len(set(codes)) == 8
    for code in codes:
        assert len(code) == 9 and code[4] == "-"
        normalized = normalize_recovery_code(code.lower().replace("-", " "))
        assert normalized == code.replace("-", "")
        assert len(hash_recovery_code(code)) == 64
        assert hash_recovery_code(code) == hash_recovery_code(normalized)
