# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""TOTP two-factor enrollment, confirmation, verification and pending tokens.

Storage: the base32 secret lives on the user row as Fernet ciphertext via
``core/token_encryption`` (derived from JWT_SECRET, the same platform-internal
material that already protects OAuth refresh tokens; verification needs the
plaintext, so hash-only storage cannot work here). Recovery codes are stored
only as SHA-256 hashes in ``user_recovery_codes`` and are single-use.

Audit: enroll/confirm/disable and successful verification are fail-closed —
the ``ActivityService`` row is staged and flushed in the mutation
transaction, and an unavailable audit trail rolls back with
``500 audit_unavailable`` (the plan/user admin pocket pattern). Failed
attempts are recorded best-effort and never change the response.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import token_signing, totp
from app.core.permissions import Permission
from app.core.security import has_permission
from app.models.user import User
from app.models.user_recovery_code import UserRecoveryCode
from app.services.activity_service import ActivityService

logger = logging.getLogger(__name__)

PENDING_PURPOSE = "totp_pending"
MODE_CHALLENGE = "challenge"
MODE_SETUP_REQUIRED = "setup_required"


def _now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


class TwoFactorService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def _stage_audit(self, action: str, user: User, details: dict[str, Any]) -> None:
        """Stage an explicit audit row in this transaction (fail-closed)."""
        try:
            ActivityService(self.db).record(
                action=action,
                target_type="user",
                target_id=str(user.id),
                actor_id=str(user.id),
                details=details,
                after_state={"totp_enabled": bool(user.totp_enabled)},
            )
            await self.db.flush()
        except Exception:
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "audit_unavailable"},
            ) from None

    async def record_failure(self, user_id: str, action: str = "totp.verify_failed") -> None:
        """Record a failed attempt best-effort; never masks the error response."""
        try:
            ActivityService(self.db).record(
                action=action,
                target_type="user",
                target_id=str(user_id),
                actor_id=str(user_id),
                details={},
            )
            await self.db.flush()
            await self.db.commit()
        except Exception:
            await self.db.rollback()
            logger.warning("Failed to record %s audit for user %s", action, user_id)

    # -- pending tokens ---------------------------------------------------------

    @staticmethod
    def create_pending_token(user: User, mode: str) -> str:
        """Short-lived purpose-scoped token; never valid as an access token."""
        return token_signing.create_access_token(
            {
                "sub": user.username,
                "role": user.role,
                "purpose": PENDING_PURPOSE,
                "totp_mode": mode,
            },
            expires_delta=timedelta(minutes=settings.auth_2fa_pending_token_minutes),
        )

    @staticmethod
    def decode_pending_token(token: str) -> dict[str, Any]:
        """Verify a pending token's signature/expiry/purpose (raises on tamper)."""
        payload = token_signing.decode_access_token(token)
        if payload.get("purpose") != PENDING_PURPOSE:
            raise jwt.InvalidTokenError("Token is not a two-factor pending token")
        if payload.get("totp_mode") not in (MODE_CHALLENGE, MODE_SETUP_REQUIRED):
            raise jwt.InvalidTokenError("Unknown two-factor pending mode")
        if not payload.get("sub"):
            raise jwt.InvalidTokenError("Pending token missing subject")
        return payload

    async def resolve_pending_user(self, token: str) -> tuple[User, str]:
        """Return (user, mode) for a pending token, or raise 401."""
        try:
            payload = self.decode_pending_token(token)
        except jwt.InvalidTokenError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired two-factor token",
            ) from None
        result = await self.db.execute(select(User).where(User.username == payload["sub"]))
        user = result.scalar_one_or_none()
        if not user or not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired two-factor token",
            )
        return user, payload["totp_mode"]

    # -- policy -----------------------------------------------------------------

    @staticmethod
    def requires_setup(user: User) -> bool:
        """True when policy forces this (ADMIN_ACCESS) user to enroll."""
        return bool(
            settings.auth_require_2fa_for_admins
            and not user.totp_enabled
            and has_permission(user, Permission.ADMIN_ACCESS)
        )

    # -- status -----------------------------------------------------------------

    async def status(self, user: User) -> dict[str, Any]:
        remaining = await self.db.scalar(
            select(func.count())
            .select_from(UserRecoveryCode)
            .where(UserRecoveryCode.user_id == user.id, UserRecoveryCode.used_at.is_(None))
        )
        return {
            "enabled": user.totp_enabled,
            "enabled_at": user.totp_enabled_at.isoformat() if user.totp_enabled_at else None,
            "pending_enrollment": bool(user.totp_secret_encrypted) and not user.totp_enabled,
            "recovery_codes_remaining": int(remaining or 0),
            "has_password": bool(user.password_hash),
            "setup_required_for_admin": self.requires_setup(user),
            "policy_requires_2fa_for_admins": bool(settings.auth_require_2fa_for_admins),
        }

    # -- enrollment ---------------------------------------------------------------

    async def enroll(self, user: User) -> dict[str, Any]:
        """(Re)generate the secret + recovery codes; enabled only on confirm."""
        from app.core.token_encryption import encrypt_token

        secret = totp.generate_secret()
        recovery_codes = totp.generate_recovery_codes()

        user.totp_secret_encrypted = encrypt_token(secret)
        user.totp_enabled_at = None
        user.totp_last_step = None
        user.totp_last_used_at = None
        await self.db.execute(delete(UserRecoveryCode).where(UserRecoveryCode.user_id == user.id))
        for code in recovery_codes:
            self.db.add(UserRecoveryCode(user_id=user.id, code_hash=totp.hash_recovery_code(code)))
        await self.db.flush()
        await self._stage_audit("totp.enroll", user, {})
        await self.db.commit()
        return {
            "secret": secret,
            "otpauth_uri": totp.otpauth_uri(secret, user.email or user.username),
            "recovery_codes": recovery_codes,
        }

    async def confirm(self, user: User, code: str, timestamp: float | None = None) -> bool:
        """Verify a live code against the pending secret and enable TOTP."""
        if not user.totp_secret_encrypted:
            return False
        from app.core.token_encryption import decrypt_token

        try:
            secret = decrypt_token(user.totp_secret_encrypted)
        except Exception:
            logger.warning("Stored TOTP secret for user %s could not be decrypted", user.id)
            return False
        matched = totp.verify_totp(secret, code, last_step=user.totp_last_step, timestamp=timestamp)
        if matched is None:
            return False
        now = _now_naive()
        user.totp_enabled_at = now
        user.totp_last_step = matched
        user.totp_last_used_at = now
        await self.db.flush()
        await self._stage_audit("totp.confirm", user, {})
        await self.db.commit()
        return True

    # -- verification -------------------------------------------------------------

    async def verify_code(
        self, user: User, code: str, timestamp: float | None = None
    ) -> str | None:
        """Verify a login code: ``"totp"`` / ``"recovery"`` on success, else None."""
        if not user.totp_enabled:
            return None
        from app.core.token_encryption import decrypt_token

        try:
            secret = decrypt_token(user.totp_secret_encrypted)  # type: ignore[arg-type]
        except Exception:
            logger.warning("Stored TOTP secret for user %s could not be decrypted", user.id)
            return None

        matched = totp.verify_totp(secret, code, last_step=user.totp_last_step, timestamp=timestamp)
        now = _now_naive()
        if matched is not None:
            user.totp_last_step = matched
            user.totp_last_used_at = now
            await self.db.flush()
            await self._stage_audit("totp.verify_success", user, {"method": "totp"})
            await self.db.commit()
            return "totp"

        import hmac

        expected = totp.hash_recovery_code(code)
        result = await self.db.execute(
            select(UserRecoveryCode).where(
                UserRecoveryCode.user_id == user.id, UserRecoveryCode.used_at.is_(None)
            )
        )
        for row in result.scalars().all():
            if hmac.compare_digest(row.code_hash, expected):
                row.used_at = now
                user.totp_last_used_at = now
                await self.db.flush()
                await self._stage_audit("totp.verify_success", user, {"method": "recovery"})
                await self.db.commit()
                return "recovery"
        return None

    # -- disable ------------------------------------------------------------------

    async def disable(
        self, user: User, password: str | None = None, code: str | None = None
    ) -> bool:
        """Disable TOTP after password re-confirmation.

        Password users must re-enter their current password (the same proof
        change-password requires). OAuth-only users have no password, so
        they must present a current authenticator code instead — a live JWT
        alone never removes the second factor.
        """
        if user.password_hash:
            if not password:
                return False
            from app.api.auth import verify_password

            if not verify_password(password, user.password_hash):
                return False
        else:
            if not code or not user.totp_secret_encrypted:
                return False
            from app.core.token_encryption import decrypt_token

            matched = totp.verify_totp(
                decrypt_token(user.totp_secret_encrypted), code, last_step=user.totp_last_step
            )
            if matched is None:
                return False

        user.totp_secret_encrypted = None
        user.totp_enabled_at = None
        user.totp_last_step = None
        user.totp_last_used_at = None
        await self.db.execute(delete(UserRecoveryCode).where(UserRecoveryCode.user_id == user.id))
        await self.db.flush()
        await self._stage_audit("totp.disable", user, {})
        await self.db.commit()
        return True
