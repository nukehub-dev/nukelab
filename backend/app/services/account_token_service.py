# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Hashed, single-use, expiring tokens for password reset and email verification.

The plaintext token is a high-entropy secret shown to the user exactly once
(in the emailed link). Only its SHA-256 hash is persisted, which doubles as
the indexed lookup key. Issuing a token for a purpose invalidates every
outstanding token for the same user and purpose, and consuming a token
stamps ``used_at`` so it can never be replayed.

Delivery goes through the celery-worker email seam (``send_account_email``
task, backed by ``EmailService``): callers commit the token row first, then
enqueue; enqueue or SMTP failures are logged and never propagated.
"""

import hashlib
import logging
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.account_token import (
    PURPOSE_EMAIL_VERIFICATION,
    PURPOSE_PASSWORD_RESET,
    AccountToken,
)
from app.models.refresh_token import RefreshToken
from app.models.user import User

logger = logging.getLogger(__name__)


def _now_naive() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def hash_account_token(plaintext: str) -> str:
    """Return the stored SHA-256 lookup hash for a plaintext token."""
    return hashlib.sha256(plaintext.encode()).hexdigest()


def frontend_base_url() -> str:
    return (settings.frontend_url or settings.public_url).rstrip("/")


def build_account_link(path: str, plaintext: str) -> str:
    return f"{frontend_base_url()}{path}?token={plaintext}"


def enqueue_account_email(to_email: str, kind: str, link: str) -> bool:
    """Hand an account email to the celery worker; never raise.

    The worker sends through ``EmailService`` with the same SMTP settings
    the worker container already receives for notification email.
    """
    try:
        from app.tasks import send_account_email

        send_account_email.delay(to_email=to_email, kind=kind, link=link)
        return True
    except Exception:
        logger.exception("Failed to enqueue account email (%s)", kind)
        return False


class AccountTokenService:
    """Issue, consume and invalidate account tokens for one session."""

    def __init__(self, db: AsyncSession):
        self.db = db

    def _ttl_for(self, purpose: str) -> timedelta:
        if purpose == PURPOSE_PASSWORD_RESET:
            return timedelta(hours=settings.password_reset_token_ttl_hours)
        return timedelta(hours=settings.email_verification_token_ttl_hours)

    async def invalidate_outstanding(self, user_id, purpose: str | None = None) -> None:
        """Invalidate every unused token for a user (optionally one purpose)."""
        stmt = select(AccountToken).where(
            AccountToken.user_id == user_id,
            AccountToken.used_at.is_(None),
        )
        if purpose is not None:
            stmt = stmt.where(AccountToken.purpose == purpose)
        result = await self.db.execute(stmt)
        now = _now_naive()
        for row in result.scalars().all():
            row.used_at = now
        await self.db.flush()

    async def issue(
        self,
        user: User,
        purpose: str,
        email: str | None = None,
        ttl: timedelta | None = None,
    ) -> tuple[AccountToken, str]:
        """Create a token for ``user`` and return ``(row, plaintext)``.

        Outstanding tokens for the same purpose are invalidated first. The
        caller owns the transaction: commit before emailing the plaintext.
        """
        await self.invalidate_outstanding(user.id, purpose)
        plaintext = secrets.token_urlsafe(32)
        row = AccountToken(
            user_id=user.id,
            purpose=purpose,
            token_hash=hash_account_token(plaintext),
            email=email,
            expires_at=_now_naive() + (ttl or self._ttl_for(purpose)),
        )
        self.db.add(row)
        await self.db.flush()
        return row, plaintext

    async def consume(self, plaintext: str, purpose: str) -> tuple[AccountToken, User] | None:
        """Consume a token, returning ``(row, user)`` or ``None``.

        Returns ``None`` for unknown, wrong-purpose, already-used, or expired
        tokens without revealing which check failed. On success the token is
        marked used (flushed, not committed) so replay is impossible even
        within the caller's transaction.
        """
        if not plaintext:
            return None
        result = await self.db.execute(
            select(AccountToken)
            .where(
                AccountToken.token_hash == hash_account_token(plaintext),
                AccountToken.purpose == purpose,
            )
            .with_for_update()
        )
        row = result.scalar_one_or_none()
        if row is None or row.used_at is not None or row.expires_at <= _now_naive():
            return None
        result = await self.db.execute(select(User).where(User.id == row.user_id))
        user = result.scalar_one_or_none()
        if user is None:
            return None
        row.used_at = _now_naive()
        await self.db.flush()
        return row, user

    async def get_by_email_case_insensitive(self, email: str) -> User | None:
        normalized = (email or "").strip()
        if not normalized:
            return None
        result = await self.db.execute(
            select(User).where(func.lower(User.email) == normalized.lower())
        )
        return result.scalar_one_or_none()

    async def revoke_user_refresh_tokens(self, user_id) -> None:
        """Revoke every outstanding refresh token for a user (flush only)."""
        result = await self.db.execute(
            select(RefreshToken).where(
                RefreshToken.user_id == user_id,
                RefreshToken.revoked_at.is_(None),
            )
        )
        now = _now_naive()
        for rt in result.scalars().all():
            rt.revoked_at = now
        await self.db.flush()

    async def request_password_reset(self, email: str) -> bool:
        """Issue and email a reset token if the account exists and is active.

        Returns whether a token was issued; unauthenticated callers must not
        surface this distinction (see the password-reset request endpoint).
        Commits the token before enqueueing the email.
        """
        user = await self.get_by_email_case_insensitive(email)
        if user is None or not user.is_active:
            return False
        target_email = user.email
        _row, plaintext = await self.issue(user, PURPOSE_PASSWORD_RESET)
        await self.db.commit()
        enqueue_account_email(
            target_email,
            PURPOSE_PASSWORD_RESET,
            build_account_link("/reset-password", plaintext),
        )
        return True

    async def request_email_verification(self, user: User) -> AccountToken:
        """Issue and email a verification token for the user's current email."""
        target_email = user.email
        row, plaintext = await self.issue(user, PURPOSE_EMAIL_VERIFICATION, email=target_email)
        await self.db.commit()
        enqueue_account_email(
            target_email,
            PURPOSE_EMAIL_VERIFICATION,
            build_account_link("/verify-email", plaintext),
        )
        return row
