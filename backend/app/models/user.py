# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import hashlib
import uuid

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.time_utils import utc_now
from app.db.base import Base


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    username = Column(String(255), unique=True, nullable=False, index=True)
    email = Column(String(255), unique=True, nullable=False)
    first_name = Column(String(255), nullable=True)
    last_name = Column(String(255), nullable=True)
    password_hash = Column(String(255), nullable=True)
    role = Column(String(50), default="user", nullable=False)

    # OAuth tracking. oauth_provider stores the real issuer/provider
    # identifier (issuer URL when known), not a placeholder label.
    oauth_provider = Column(String(255), nullable=True)
    oauth_id = Column(String(255), nullable=True)

    # NUKE Currency & Quotas
    nuke_balance = Column(Integer, default=100)
    daily_allowance = Column(Integer, default=10)
    # Time-boxed boost: while override_until > now, grant_daily_allowance
    # uses daily_allowance_override instead of daily_allowance. Expires
    # automatically (no write needed at revert); cleanup task nulls
    # expired rows purely for storage hygiene.
    daily_allowance_override = Column(Integer, nullable=True)
    daily_allowance_override_until = Column(DateTime, nullable=True)
    last_nuke_reset = Column(DateTime, nullable=True)

    # Avatar
    avatar_url = Column(String(500), nullable=True)

    # Profile visibility
    profile_visibility = Column(String(20), default="private", nullable=False)

    # Profile (flexible JSONB)
    # Stores: timezone, phone, department, organization, etc.
    profile = Column(JSON, default=dict)

    # Preferences (app-specific settings)
    # Stores: theme, accent_color, oled_mode, language, default_environment, default_plan, notifications
    preferences = Column(JSON, default=dict)

    # Security tracking
    # Stores: login_count, failed_attempts, locked_until.
    # (mfa state lives in the dedicated totp_* columns below, not here.)
    security = Column(JSON, default=dict)

    # TOTP two-factor authentication. The base32 secret is stored only as
    # Fernet ciphertext (core/token_encryption, derived from JWT_SECRET like
    # OAuth refresh tokens — acceptable for this platform-internal secret
    # because verification needs the plaintext). totp_enabled_at is set
    # only after a live code confirms enrollment; totp_last_step makes an
    # accepted code single-use across its whole validity window.
    totp_secret_encrypted = Column(Text, nullable=True)
    totp_enabled_at = Column(DateTime, nullable=True)
    totp_last_step = Column(BigInteger, nullable=True)
    totp_last_used_at = Column(DateTime, nullable=True)

    # Status
    is_active = Column(Boolean, default=True)
    is_verified = Column(Boolean, default=False)
    email_verified_at = Column(DateTime, nullable=True)

    # When true, the user cannot create credit requests (admin-imposed block).
    credit_requests_blocked = Column(Boolean, default=False)
    # Optional expiry for the block; NULL = indefinite. Expiry is implicit
    # (has_active_credit_request_block reads utc_now()) — no cleanup task.
    credit_requests_blocked_until = Column(DateTime, nullable=True)

    # Audit
    last_login = Column(DateTime, nullable=True)
    login_count = Column(Integer, default=0)

    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)

    # Relationships
    servers = relationship("Server", back_populates="user", cascade="all, delete-orphan")
    volumes = relationship("Volume", back_populates="owner", cascade="all, delete-orphan")
    api_tokens = relationship("ApiToken", back_populates="user", cascade="all, delete-orphan")
    notifications = relationship(
        "Notification", back_populates="user", cascade="all, delete-orphan"
    )
    push_subscriptions = relationship(
        "PushSubscription", back_populates="user", cascade="all, delete-orphan"
    )
    owned_workspaces = relationship(
        "SharedWorkspace", back_populates="owner", cascade="all, delete-orphan"
    )
    workspace_memberships = relationship(
        "WorkspaceMember", back_populates="user", cascade="all, delete-orphan"
    )
    workspace_invitations_received = relationship(
        "WorkspaceInvitation",
        foreign_keys="WorkspaceInvitation.user_id",
        back_populates="user",
        cascade="all, delete-orphan",
    )
    workspace_invitations_sent = relationship(
        "WorkspaceInvitation",
        foreign_keys="WorkspaceInvitation.invited_by",
        back_populates="inviter",
        cascade="all, delete-orphan",
    )
    plan_access = relationship(
        "UserPlanAccess",
        back_populates="user",
        cascade="all, delete-orphan",
        foreign_keys="UserPlanAccess.user_id",
    )
    recovery_codes = relationship(
        "UserRecoveryCode", back_populates="user", cascade="all, delete-orphan"
    )

    @property
    def totp_enabled(self) -> bool:
        """True once enrollment has been confirmed with a live code."""
        return bool(self.totp_enabled_at and self.totp_secret_encrypted)

    def __repr__(self):
        return f"<User {self.username}>"

    @property
    def display_name(self):
        """Return full name or username"""
        if self.first_name or self.last_name:
            parts = [p for p in [self.first_name, self.last_name] if p]
            return " ".join(parts)
        return self.username

    @property
    def has_active_allowance_override(self) -> bool:
        """True iff a time-boxed override is currently in effect."""
        return (
            self.daily_allowance_override is not None
            and self.daily_allowance_override_until is not None
            and self.daily_allowance_override_until > utc_now()
        )

    @property
    def has_active_credit_request_block(self) -> bool:
        """True iff the credit request block is currently in effect.

        The block expires implicitly when credit_requests_blocked_until
        passes; reads utc_now() so no cleanup task is needed.
        """
        return bool(self.credit_requests_blocked) and (
            self.credit_requests_blocked_until is None
            or self.credit_requests_blocked_until > utc_now()
        )

    @property
    def effective_daily_allowance(self) -> int:
        """The allowance amount actually used at grant time.

        Returns the override amount while the override window is active,
        otherwise the base daily_allowance. Reads `utc_now()` so the
        revert is implicit — a periodic cleanup task can null expired
        rows for storage hygiene without affecting correctness.
        """
        if self.has_active_allowance_override:
            return self.daily_allowance_override
        return self.daily_allowance

    def get_gravatar_url(self, size=200, default="identicon"):
        """Generate Gravatar URL from email"""
        email_hash = hashlib.md5(
            self.email.lower().strip().encode(), usedforsecurity=False
        ).hexdigest()
        return f"https://www.gravatar.com/avatar/{email_hash}?s={size}&d={default}&r=pg"

    def get_avatar_url(self, size=200):
        """Get avatar URL (Gravatar or custom)"""
        prefs = self.preferences or {}
        use_gravatar = prefs.get("use_gravatar", False)

        if use_gravatar:
            return self.get_gravatar_url(size=size)
        if self.avatar_url:
            return self.avatar_url
        return ""

    def to_dict(self):
        """Serialize user to dictionary"""
        return {
            "id": str(self.id),
            "username": self.username,
            "email": self.email,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "display_name": self.display_name,
            "avatar_url": self.get_avatar_url(),
            "role": self.role,
            "nuke_balance": self.nuke_balance,
            "daily_allowance": self.daily_allowance,
            "daily_allowance_override": self.daily_allowance_override,
            "daily_allowance_override_until": (
                self.daily_allowance_override_until.isoformat()
                if self.daily_allowance_override_until
                else None
            ),
            "effective_daily_allowance": self.effective_daily_allowance,
            "has_active_allowance_override": self.has_active_allowance_override,
            "profile": self.profile or {},
            "preferences": self.preferences or {},
            "profile_visibility": self.profile_visibility or "private",
            "oauth_provider": self.oauth_provider,
            "is_active": self.is_active,
            "is_verified": self.is_verified,
            "credit_requests_blocked": self.credit_requests_blocked,
            "credit_requests_blocked_until": (
                self.credit_requests_blocked_until.isoformat()
                if self.credit_requests_blocked_until
                else None
            ),
            "has_active_credit_request_block": self.has_active_credit_request_block,
            "totp_enabled": self.totp_enabled,
            "totp_enabled_at": self.totp_enabled_at.isoformat() if self.totp_enabled_at else None,
            "last_login": self.last_login.isoformat() if self.last_login else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
        }
