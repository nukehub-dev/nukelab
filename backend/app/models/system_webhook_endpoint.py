# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import uuid

from sqlalchemy import Boolean, Column, DateTime, ForeignKey, String, Text
from sqlalchemy.dialects.postgresql import UUID

from app.core.time_utils import utc_now
from app.db.base import Base


class SystemWebhookEndpoint(Base):
    """Admin-configured platform webhook endpoint.

    The signing secret is stored only as Fernet ciphertext
    (``app.core.token_encryption``): HMAC signing needs the plaintext at
    delivery time, so a hash-only column cannot work here. The plaintext is
    returned exactly once, on create and on secret rotation.
    """

    __tablename__ = "system_webhook_endpoints"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name = Column(String(255), nullable=False)
    url = Column(String(2048), nullable=False)
    secret_ciphertext = Column(Text, nullable=False)

    # Event-family filter: an event matches when its family flag is set.
    # Families map from the event prefix (job./server./recovery./alert.).
    notify_jobs = Column(Boolean, nullable=False, default=False)
    notify_servers = Column(Boolean, nullable=False, default=False)
    notify_recovery = Column(Boolean, nullable=False, default=False)
    notify_alerts = Column(Boolean, nullable=False, default=False)

    is_active = Column(Boolean, nullable=False, default=True)

    last_delivery_at = Column(DateTime, nullable=True)
    last_delivery_status = Column(String(32), nullable=True)
    last_delivery_error = Column(String(500), nullable=True)

    created_by = Column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at = Column(DateTime, default=utc_now)
    updated_at = Column(DateTime, default=utc_now, onupdate=utc_now)

    def matches(self, event_type: str) -> bool:
        """Return True when this endpoint is subscribed to ``event_type``'s family."""
        if not isinstance(event_type, str):
            return False
        if event_type.startswith("job."):
            return bool(self.notify_jobs)
        if event_type.startswith("server."):
            return bool(self.notify_servers)
        if event_type.startswith("recovery."):
            return bool(self.notify_recovery)
        if event_type.startswith("alert."):
            return bool(self.notify_alerts)
        return False

    def to_dict(self):
        """Public view; never includes the secret or its ciphertext."""
        return {
            "id": str(self.id),
            "name": self.name,
            "url": self.url,
            "notify_jobs": bool(self.notify_jobs),
            "notify_servers": bool(self.notify_servers),
            "notify_recovery": bool(self.notify_recovery),
            "notify_alerts": bool(self.notify_alerts),
            "is_active": bool(self.is_active),
            "last_delivery_at": self.last_delivery_at.isoformat()
            if self.last_delivery_at
            else None,
            "last_delivery_status": self.last_delivery_status,
            "last_delivery_error": self.last_delivery_error,
            "created_by": str(self.created_by) if self.created_by else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
        }
