# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Activity logging service for audit trail.
"""

import uuid
from typing import Any

from sqlalchemy import and_, desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.activity_log import ActivityLog


class ActivityService:
    """Activity logging business logic"""

    def __init__(self, db: AsyncSession):
        self.db = db

    def record(
        self,
        action: str,
        target_type: str,
        target_id: str | None = None,
        actor_id: str | None = None,
        details: dict[str, Any] | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        before_state: dict[str, Any] | None = None,
        after_state: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> ActivityLog:
        """Add an activity row without committing the caller's transaction."""
        log = ActivityLog(
            actor_id=uuid.UUID(actor_id) if actor_id else None,
            action=action,
            target_type=target_type,
            target_id=uuid.UUID(target_id) if target_id else None,
            details=details or {},
            before_state=before_state or {},
            after_state=after_state or {},
            request_id=uuid.UUID(request_id) if request_id else None,
            ip_address=ip_address,
            user_agent=user_agent,
        )
        self.db.add(log)
        return log

    async def log(
        self,
        action: str,
        target_type: str,
        target_id: str | None = None,
        actor_id: str | None = None,
        details: dict[str, Any] | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        before_state: dict[str, Any] | None = None,
        after_state: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> ActivityLog:
        """Log an activity"""
        log = self.record(
            action=action,
            target_type=target_type,
            target_id=target_id,
            actor_id=actor_id,
            details=details,
            ip_address=ip_address,
            user_agent=user_agent,
            before_state=before_state,
            after_state=after_state,
            request_id=request_id,
        )
        await self.db.commit()
        await self.db.refresh(log)

        return log

    async def get_logs(
        self,
        actor_id: str | None = None,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[ActivityLog]:
        """Get activity logs with filtering"""
        query = select(ActivityLog)

        if actor_id:
            query = query.where(ActivityLog.actor_id == uuid.UUID(actor_id))

        if action:
            query = query.where(ActivityLog.action == action)

        if target_type:
            query = query.where(ActivityLog.target_type == target_type)

        if target_id:
            query = query.where(ActivityLog.target_id == uuid.UUID(target_id))

        query = query.order_by(desc(ActivityLog.created_at)).offset(offset).limit(limit)

        result = await self.db.execute(query)
        return result.scalars().all()

    async def get_user_activity(
        self, user_id: str, limit: int = 50, offset: int = 0
    ) -> list[ActivityLog]:
        """Get activity for a specific user"""
        result = await self.db.execute(
            select(ActivityLog)
            .where(ActivityLog.actor_id == uuid.UUID(user_id))
            .order_by(desc(ActivityLog.created_at))
            .offset(offset)
            .limit(limit)
        )
        return result.scalars().all()

    async def get_workspace_activity(
        self, workspace_id: str, limit: int = 50, offset: int = 0
    ) -> list[ActivityLog]:
        """Get activity logs for a specific workspace"""
        result = await self.db.execute(
            select(ActivityLog)
            .where(
                and_(
                    ActivityLog.target_type == "workspace",
                    ActivityLog.target_id == uuid.UUID(workspace_id),
                )
            )
            .order_by(desc(ActivityLog.created_at))
            .offset(offset)
            .limit(limit)
        )
        return result.scalars().all()
