# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.time_utils import utc_now
from app.db.base import Base

PURPOSE_PASSWORD_RESET = "password_reset"
PURPOSE_EMAIL_VERIFICATION = "email_verification"


class AccountToken(Base):
    """Single-use, expiring token for account recovery and email verification.

    Only the SHA-256 hash of the plaintext token is stored (the plaintext is
    a high-entropy secret delivered once by email); ``token_hash`` doubles as
    the indexed lookup key. A token is consumed by stamping ``used_at`` and
    can never be replayed. ``email`` records the address the token was issued
    for so a verification token cannot verify a later, different address.
    """

    __tablename__ = "account_tokens"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    purpose = Column(String(50), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True, index=True)
    email = Column(String(255), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utc_now)

    user = relationship("User")

    def __repr__(self):
        return f"<AccountToken {self.id} purpose={self.purpose} user={self.user_id}>"
