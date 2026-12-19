# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Environment template service for business logic.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Permission
from app.core.roles import get_role_permissions
from app.models.environment_template import EnvironmentTemplate


class EnvironmentService:
    """Environment template business logic"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_by_id(self, env_id: str) -> EnvironmentTemplate | None:
        """Get environment by ID"""
        result = await self.db.execute(
            select(EnvironmentTemplate).where(EnvironmentTemplate.id == uuid.UUID(env_id))
        )
        return result.scalar_one_or_none()

    async def get_by_slug(self, slug: str) -> EnvironmentTemplate | None:
        """Get environment by slug"""
        result = await self.db.execute(
            select(EnvironmentTemplate).where(EnvironmentTemplate.slug == slug)
        )
        return result.scalar_one_or_none()

    async def list_environments(
        self,
        category: str | None = None,
        is_active: bool | None = None,
        search: str | None = None,
        user_role: str | None = None,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List environments with filtering and pagination.

        Non-admin users (identified by user_role) only ever see public,
        active environments; the filter is applied in SQL so pagination
        counts stay correct.
        """

        query = select(EnvironmentTemplate)

        # Apply filters
        filters = []
        if category:
            filters.append(EnvironmentTemplate.category == category)
        if is_active is not None:
            filters.append(EnvironmentTemplate.is_active == is_active)
        if search:
            filters.append(
                or_(
                    EnvironmentTemplate.name.ilike(f"%{search}%"),
                    EnvironmentTemplate.description.ilike(f"%{search}%"),
                )
            )

        # Visibility: only admins may see private or inactive environments
        if user_role is not None and not self._is_admin_role(user_role):
            filters.append(EnvironmentTemplate.is_active.is_(True))
            filters.append(EnvironmentTemplate.is_public.is_(True))

        if filters:
            query = query.where(and_(*filters))

        # Count total
        count_query = select(func.count()).select_from(query.subquery())
        total_result = await self.db.execute(count_query)
        total = total_result.scalar()

        # Pagination
        query = query.order_by(EnvironmentTemplate.category, EnvironmentTemplate.name)
        query = query.offset((page - 1) * limit).limit(limit)

        result = await self.db.execute(query)
        environments = result.scalars().all()

        return {
            "items": [env.to_dict() for env in environments],
            "total": total,
            "page": page,
            "limit": limit,
            "pages": (total + limit - 1) // limit,
        }

    @staticmethod
    def _is_admin_role(user_role: str | None) -> bool:
        """Check if a role grants admin-level visibility."""
        user_perms = get_role_permissions(user_role) if user_role else []
        return Permission.ADMIN_ACCESS in user_perms or Permission.ALL in user_perms

    async def can_user_use_env(self, env_id: str, user_role: str | None = None) -> bool:
        """Check if a user can use an environment (spawn or attach servers).

        Admins may use anything; everyone else needs an active, public
        environment. Mirrors PlanService.can_user_use_plan.
        """
        env = await self.get_by_id(env_id)
        if not env or not env.is_active:
            return False

        if self._is_admin_role(user_role):
            return True

        return bool(env.is_public)

    async def create_environment(
        self,
        name: str,
        slug: str,
        image: str,
        description: str | None = None,
        dockerfile: str | None = None,
        packages: list[str] | None = None,
        environment_variables: dict[str, str] | None = None,
        volumes: list[dict] | None = None,
        ports: list[int] | None = None,
        icon: str | None = None,
        color: str | None = None,
        category: str | None = None,
        is_public: bool = True,
        is_starter: bool = False,
        created_by: str | None = None,
        tool_image: str | None = None,
        tool_mounts: list[str] | None = None,
    ) -> EnvironmentTemplate:
        """Create new environment template"""

        # Check for duplicate slug
        existing = await self.get_by_slug(slug)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Environment with slug '{slug}' already exists",
            )

        env = EnvironmentTemplate(
            name=name,
            slug=slug,
            description=description,
            image=image,
            tool_image=tool_image,
            tool_mounts=tool_mounts or [],
            dockerfile=dockerfile,
            packages=packages or [],
            environment_variables=environment_variables or {},
            volumes=volumes or [],
            ports=ports or [],
            icon=icon or "🖥️",
            color=color or "#3B82F6",
            category=category or "base",
            is_public=is_public,
            is_starter=is_starter,
            created_by=uuid.UUID(created_by) if created_by else None,
        )

        self.db.add(env)
        await self.db.commit()
        await self.db.refresh(env)

        return env

    async def update_environment(self, env_id: str, **updates) -> EnvironmentTemplate:
        """Update environment template"""

        env = await self.get_by_id(env_id)
        if not env:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Environment not found"
            )

        # Update fields
        for key, value in updates.items():
            if hasattr(env, key) and value is not None:
                setattr(env, key, value)

        env.updated_at = datetime.now(UTC).replace(tzinfo=None)
        await self.db.commit()
        await self.db.refresh(env)

        return env

    async def deactivate_environment(self, env_id: str) -> EnvironmentTemplate:
        """Deactivate environment"""
        return await self.update_environment(env_id, is_active=False)

    async def activate_environment(self, env_id: str) -> EnvironmentTemplate:
        """Activate environment"""
        return await self.update_environment(env_id, is_active=True)

    async def delete_environment(self, env_id: str) -> None:
        """Permanently delete environment"""
        env = await self.get_by_id(env_id)
        if not env:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Environment not found"
            )

        await self.db.delete(env)
        await self.db.commit()

    async def clone_environment(
        self, env_id: str, new_name: str, new_slug: str
    ) -> EnvironmentTemplate:
        """Clone an existing environment"""

        source = await self.get_by_id(env_id)
        if not source:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Source environment not found"
            )

        return await self.create_environment(
            name=new_name,
            slug=new_slug,
            image=source.image,
            tool_image=source.tool_image,
            tool_mounts=source.tool_mounts,
            description=source.description,
            dockerfile=source.dockerfile,
            packages=source.packages,
            environment_variables=source.environment_variables,
            volumes=source.volumes,
            ports=source.ports,
            icon=source.icon,
            color=source.color,
            category=source.category,
            is_public=source.is_public,
            created_by=str(source.created_by) if source.created_by else None,
        )
