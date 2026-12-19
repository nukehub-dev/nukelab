# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import uuid

from sqlalchemy import Column, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.time_utils import utc_now
from app.db.base import Base


class UserRecoveryCode(Base):
    """One hashed, single-use TOTP recovery code for a user.

    Only the SHA-256 hash of the normalized code is stored; the plaintext
    is shown once at enrollment. ``used_at`` stamps consumption so a code
    can never be replayed.
    """

    __tablename__ = "user_recovery_codes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    code_hash = Column(String(64), nullable=False, index=True)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=utc_now)

    user = relationship("User", back_populates="recovery_codes")

    def __repr__(self):
        return f"<UserRecoveryCode {self.id} user={self.user_id} used={self.used_at is not None}>"
