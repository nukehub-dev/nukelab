# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
User service for business logic.
"""

import uuid
from datetime import UTC, datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import get_password_hash
from app.core.permissions import Permission
from app.core.roles import VALID_ROLES, get_role_level, is_valid_role
from app.core.security import has_permission
from app.models.user import User
from app.services.activity_service import ActivityService
from app.services.token_revocation_service import token_revocation_service


class UserService:
    """User business logic"""

    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def _user_snapshot(user: User) -> dict[str, Any]:
        """Bounded user state stored on explicit audit rows (no email/secrets)."""
        return {
            "id": str(user.id) if user.id else None,
            "username": user.username,
            "role": user.role,
            "is_active": user.is_active,
        }

    async def _stage_audit(
        self,
        *,
        action: str,
        actor_id: str | None,
        target_id: str,
        details: dict[str, Any] | None = None,
        before_state: dict[str, Any] | None = None,
        after_state: dict[str, Any] | None = None,
    ) -> None:
        """Stage an explicit audit row in the caller's transaction (fail-closed).

        The flush forces the audit insert before the caller commits, so an
        unavailable audit trail blocks the admin mutation. Callers without an
        actor (self-service/internal paths) skip the explicit row.
        """
        if actor_id is None:
            return
        try:
            ActivityService(self.db).record(
                action=action,
                target_type="user",
                target_id=target_id,
                actor_id=str(actor_id),
                details=details or {},
                before_state=before_state or {},
                after_state=after_state or {},
            )
            await self.db.flush()
        except Exception:
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail={"code": "audit_unavailable"},
            ) from None

    async def get_by_id(self, user_id: str) -> User | None:
        """Get user by ID"""
        result = await self.db.execute(select(User).where(User.id == uuid.UUID(user_id)))
        return result.scalar_one_or_none()

    async def _get_by_id_for_update(self, user_id: str) -> User | None:
        """Load the user row under lock for a multi-field update."""
        result = await self.db.execute(
            select(User)
            .where(User.id == uuid.UUID(user_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        return result.scalar_one_or_none()

    async def get_by_username(self, username: str) -> User | None:
        """Get user by username"""
        result = await self.db.execute(select(User).where(User.username == username))
        return result.scalar_one_or_none()

    async def get_by_email(self, email: str) -> User | None:
        """Get user by email"""
        result = await self.db.execute(select(User).where(User.email == email))
        return result.scalar_one_or_none()

    async def list_users(
        self,
        role: str | None = None,
        status: str | None = None,
        search: str | None = None,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        page: int = 1,
        limit: int = 20,
    ) -> dict[str, Any]:
        """List users with filtering and pagination"""

        # Build query
        query = select(User)

        # Apply filters
        if role and role != "all":
            query = query.where(User.role == role)

        if status:
            if status == "active":
                query = query.where(User.is_active.is_(True))
            elif status == "disabled":
                query = query.where(User.is_active.is_(False))

        if search:
            search_filter = or_(
                User.username.ilike(f"%{search}%"),
                User.email.ilike(f"%{search}%"),
                User.first_name.ilike(f"%{search}%"),
                User.last_name.ilike(f"%{search}%"),
            )
            query = query.where(search_filter)

        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        total_result = await self.db.execute(count_query)
        total = total_result.scalar()

        # Apply sorting
        sort_column = getattr(User, sort_by, User.created_at)
        if sort_order == "desc":
            query = query.order_by(sort_column.desc())
        else:
            query = query.order_by(sort_column.asc())

        # Apply pagination
        offset = (page - 1) * limit
        query = query.offset(offset).limit(limit)

        result = await self.db.execute(query)
        users = result.scalars().all()

        return {
            "users": users,
            "pagination": {
                "page": page,
                "limit": limit,
                "total": total,
                "total_pages": (total + limit - 1) // limit,
            },
        }

    async def create_user(
        self,
        username: str,
        email: str,
        password: str,
        role: str = "user",
        first_name: str | None = None,
        last_name: str | None = None,
        avatar_url: str | None = None,
        use_gravatar: bool = True,
        credits: int | None = None,
        daily_allowance: int | None = None,
        created_by: User | None = None,
    ) -> User:
        """Create a new user.

        ``credits`` defaults to the persisted system signup initial balance
        (``credits_initial_balance``). Pass an explicit value to override it.

        ``daily_allowance`` defaults to the persisted system default
        (``credits_daily_allowance``). Pass an explicit value to override it.
        """

        # Validate role
        if not is_valid_role(role):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid role. Must be one of: {', '.join(VALID_ROLES)}",
            )

        # Check username uniqueness
        existing = await self.get_by_username(username)
        if existing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT, detail="Username already exists"
            )

        # Check email uniqueness
        existing = await self.get_by_email(email)
        if existing:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Email already exists")

        # Resolve credits and daily allowance defaults from system settings
        # when not explicitly provided so all new users start consistently.
        from app.services.setting_service import SettingService

        setting_service = SettingService(self.db)
        if credits is None:
            credits = await setting_service.get_initial_balance()
        if daily_allowance is None:
            daily_allowance = await setting_service.get_daily_allowance()

        # Create user
        user = User(
            username=username,
            email=email,
            password_hash=get_password_hash(password),
            role=role,
            first_name=first_name,
            last_name=last_name,
            avatar_url=avatar_url,
            nuke_balance=credits,
            daily_allowance=daily_allowance,
            is_active=True,
            is_verified=True,
            preferences={"use_gravatar": use_gravatar},
        )

        self.db.add(user)
        await self.db.flush()
        await self._stage_audit(
            action="user.create",
            actor_id=str(created_by.id) if created_by is not None else None,
            target_id=str(user.id),
            details={"username": user.username, "role": user.role},
            after_state=self._user_snapshot(user),
        )
        await self.db.commit()
        await self.db.refresh(user)

        return user

    async def update_user(
        self, user_id: str, data: dict[str, Any], updated_by: User | None = None
    ) -> User:
        """Update user fields and any credit adjustment in one transaction."""
        # Lock the row for the whole update so an absolute balance change and
        # the accompanying profile fields commit atomically and cannot
        # overwrite a concurrent debit, hold or settlement.
        user = await self._get_by_id_for_update(user_id)
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

        # Update allowed fields
        allowed_fields = [
            "first_name",
            "last_name",
            "email",
            "avatar_url",
            "profile",
            "preferences",
            "profile_visibility",
        ]

        # Absolute admin balance changes go through the locked, hold-aware
        # ledger path rather than writing nuke_balance directly. This runs
        # before other field mutations because the credit service re-reads the
        # locked row; the row lock stays held until this update's single commit
        # and the credit service flushes without committing, so profile fields
        # cannot persist beside a rejected or half-applied balance change.
        if "nuke_balance" in data and data["nuke_balance"] is not None:
            if updated_by is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="An actor is required to update credits",
                )
            target_balance = data["nuke_balance"]
            if (
                isinstance(target_balance, bool)
                or not isinstance(target_balance, int)
                or target_balance < 0
            ):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Credit balance must be a non-negative integer",
                )
            previous_balance = int(user.nuke_balance or 0)
            if previous_balance != target_balance:
                from app.services.credit_service import CreditService

                transaction = await CreditService(self.db).set_balance(
                    user_id=user_id,
                    target_balance=target_balance,
                    actor=updated_by,
                    reason="admin user update",
                    source="user_update",
                    commit=False,
                )
                if transaction is not None:
                    from app.services.activity_service import ActivityService

                    ActivityService(self.db).record(
                        action="credits.set_balance",
                        target_type="user",
                        target_id=user_id,
                        actor_id=str(updated_by.id),
                        details={
                            "transaction_id": str(transaction.id),
                            "previous_balance": previous_balance,
                            "requested_balance": target_balance,
                            "posted_balance": transaction.balance_after,
                        },
                    )

        # Explicit role-change audit is staged just before the single commit
        # below; only an actual role change by an identified actor is recorded.
        role_before = user.role
        role_after: str | None = None

        # Only users with users:update permission can update role
        if "role" in data and updated_by:
            if not has_permission(updated_by, Permission.USERS_UPDATE):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Insufficient permissions to update role",
                )
            # Hierarchy check: can only modify users at or below your own level
            updater_level = get_role_level(updated_by.role)
            target_level = get_role_level(user.role)
            if target_level > updater_level:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cannot modify users with higher privileges",
                )
            # Hierarchy check: can only assign roles at or below your own level
            new_role_level = get_role_level(data["role"])
            if new_role_level > updater_level:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Cannot assign roles higher than your own",
                )
            if is_valid_role(data["role"]):
                user.role = data["role"]
                if data["role"] != role_before:
                    role_after = data["role"]
            else:
                raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid role")

            # Role changed: revoke outstanding access tokens so the old role
            # cannot be used to access resources.
            await token_revocation_service.revoke_user_tokens(sub=user.username)

        if "daily_allowance" in data and data["daily_allowance"] is not None:
            if updated_by is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="An actor is required to update daily allowance",
                )
            if user.daily_allowance != data["daily_allowance"]:
                if not has_permission(updated_by, Permission.CREDITS_GRANT):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Insufficient permissions to update daily allowance",
                    )
                user.daily_allowance = data["daily_allowance"]

        # Per-user credit request block. Same gating as daily_allowance:
        # an actor holding CREDITS_GRANT is required to flip the flag.
        if "credit_requests_blocked" in data and data["credit_requests_blocked"] is not None:
            if updated_by is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="An actor is required to update credit request block",
                )
            blocked = bool(data["credit_requests_blocked"])
            if user.credit_requests_blocked != blocked:
                if not has_permission(updated_by, Permission.CREDITS_GRANT):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Insufficient permissions to update credit request block",
                    )
                user.credit_requests_blocked = blocked

        # Optional expiry for the credit request block (None = indefinite
        # when blocking, cleared when unblocking). Same gate as the flag.
        if "credit_requests_blocked_until" in data:
            if updated_by is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="An actor is required to update credit request block",
                )
            if user.credit_requests_blocked_until != data["credit_requests_blocked_until"]:
                if not has_permission(updated_by, Permission.CREDITS_GRANT):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Insufficient permissions to update credit request block",
                    )
                user.credit_requests_blocked_until = data["credit_requests_blocked_until"]

        # Time-boxed allowance override. Set by passing both
        # daily_allowance_override (int) and daily_allowance_override_until
        # (ISO datetime or None to clear). Requires CREDITS_GRANT. The
        # override auto-expires (no write needed at revert); passing
        # override=None clears it immediately.
        if "daily_allowance_override" in data:
            if updated_by is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="An actor is required to set allowance override",
                )
            if not has_permission(updated_by, Permission.CREDITS_GRANT):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Insufficient permissions to set allowance override",
                )
            override_value = data["daily_allowance_override"]
            until_value = data.get("daily_allowance_override_until")
            if override_value is None:
                # Explicit clear
                user.daily_allowance_override = None
                user.daily_allowance_override_until = None
            else:
                if not isinstance(override_value, int) or override_value < 0:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Override amount must be a non-negative integer",
                    )
                if not until_value:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="An expiry (daily_allowance_override_until) is required to set an override",
                    )
                user.daily_allowance_override = override_value
                # Accept ISO strings or datetime; store naive UTC for
                # consistency with the rest of the schema.
                if isinstance(until_value, str):
                    parsed = datetime.fromisoformat(until_value.replace("Z", ""))
                    if parsed.tzinfo is not None:
                        parsed = parsed.astimezone(UTC).replace(tzinfo=None)
                    user.daily_allowance_override_until = parsed
                else:
                    # Already a datetime; assume naive UTC or convert tz-aware.
                    if until_value.tzinfo is not None:
                        until_value = until_value.astimezone(UTC).replace(tzinfo=None)
                    user.daily_allowance_override_until = until_value

        previous_email = user.email
        for field in allowed_fields:
            if field in data:
                setattr(user, field, data[field])

        email_changed = bool(data.get("email")) and data["email"] != previous_email
        if email_changed:
            user.is_verified = False
            user.email_verified_at = None

        user.updated_at = datetime.now(UTC).replace(tzinfo=None)
        if role_after is not None and updated_by is not None:
            await self._stage_audit(
                action="user.role_change",
                actor_id=str(updated_by.id),
                target_id=str(user.id),
                details={
                    "previous_role": role_before,
                    "new_role": role_after,
                    "username": user.username,
                },
                before_state={"id": str(user.id), "username": user.username, "role": role_before},
                after_state=self._user_snapshot(user),
            )
        await self.db.commit()
        await self.db.refresh(user)

        if email_changed:
            from app.services.account_token_service import AccountTokenService

            await AccountTokenService(self.db).request_email_verification(user)
            await self.db.refresh(user)

        return user

    async def delete_user(
        self, user_id: str, *, actor_id: str | None = None, reason: str | None = None
    ) -> None:
        """Delete a user only after owned runtime resources and artifacts are cleaned up.

        With ``actor_id`` the deletion is staged with an explicit
        ``user.delete`` audit row in the same transaction; the row's
        ``target_id`` has no FK, so it survives the user deletion. Avatar
        files are removed only after the commit succeeds.
        """
        import os

        from app.config import settings

        user = await self.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        before_state = self._user_snapshot(user)
        user_id_str = str(user.id)

        await self.prepare_user_deletion(user)

        await self.db.delete(user)
        details: dict[str, Any] = {"username": before_state["username"]}
        if reason is not None:
            details["reason"] = reason
        await self._stage_audit(
            action="user.delete",
            actor_id=actor_id,
            target_id=user_id_str,
            details=details,
            before_state=before_state,
            after_state={},
        )
        await self.db.commit()

        # Clean up local avatar files only after the DB commit succeeds
        avatars_dir = os.path.join(settings.upload_dir, "avatars")
        if os.path.isdir(avatars_dir):
            for old_file in os.listdir(avatars_dir):
                if old_file.startswith(user_id_str):
                    os.remove(os.path.join(avatars_dir, old_file))

    async def prepare_user_deletion(self, user: User) -> None:
        """Reserve deletion under admission after checking physical resource cleanup."""
        from sqlalchemy import delete

        from app.models.server import Server
        from app.models.volume import Volume
        from app.models.volume_backup import VolumeBackup
        from app.models.volume_operation import VolumeOperation
        from app.models.volume_restore import VolumeRestore
        from app.services.admission_service import acquire_admission_lock
        from app.services.volume_operation_service import ACTIVE_STATES

        await acquire_admission_lock(self.db)
        if (
            await self.db.scalar(select(Volume.id).where(Volume.owner_id == user.id).limit(1))
            or await self.db.scalar(select(Server.id).where(Server.user_id == user.id).limit(1))
            or await self.db.scalar(
                select(VolumeBackup.id)
                .where(VolumeBackup.user_id == user.id, VolumeBackup.status != "deleted")
                .limit(1)
            )
            or await self.db.scalar(
                select(VolumeRestore.id)
                .where(
                    VolumeRestore.user_id == user.id,
                    VolumeRestore.status.in_(["pending", "in_progress", "recovery_required"]),
                )
                .limit(1)
            )
            or await self.db.scalar(
                select(VolumeOperation.operation_id)
                .where(
                    VolumeOperation.owner_id == user.id, VolumeOperation.state.in_(ACTIVE_STATES)
                )
                .limit(1)
            )
        ):
            raise HTTPException(409, detail={"code": "user_resources_require_cleanup"})
        await self.db.execute(
            delete(VolumeOperation).where(
                VolumeOperation.owner_id == user.id, VolumeOperation.state.not_in(ACTIVE_STATES)
            )
        )

    async def disable_user(
        self,
        user_id: str,
        disabled: bool = True,
        reason: str | None = None,
        *,
        actor_id: str | None = None,
    ) -> User:
        """Enable or disable user (audited as user.disable/user.enable with an actor)."""
        user = await self.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")
        before_state = self._user_snapshot(user)

        user.is_active = not disabled

        # Update security tracking
        security = dict(user.security or {})
        if disabled:
            security["disabled_reason"] = reason
            security["disabled_at"] = datetime.now(UTC).replace(tzinfo=None).isoformat()
        else:
            security.pop("disabled_reason", None)
            security.pop("disabled_at", None)

        user.security = security
        details: dict[str, Any] = {"disabled": disabled, "username": user.username}
        if reason is not None:
            details["reason"] = reason
        await self._stage_audit(
            action="user.disable" if disabled else "user.enable",
            actor_id=actor_id,
            target_id=str(user.id),
            details=details,
            before_state=before_state,
            after_state=self._user_snapshot(user),
        )
        await self.db.commit()
        await self.db.refresh(user)

        if disabled:
            # Deactivation revokes all outstanding access tokens immediately.
            await token_revocation_service.revoke_user_tokens(sub=user.username)

        return user

    async def change_password(self, user_id: str, current_password: str, new_password: str) -> bool:
        """Change user password"""
        from app.api.auth import verify_password

        user = await self.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

        # Verify current password
        if not verify_password(current_password, user.password_hash):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail="Current password is incorrect"
            )

        # Update password
        user.password_hash = get_password_hash(new_password)

        # Update security tracking
        security = dict(user.security or {})
        security["password_changed_at"] = datetime.now(UTC).replace(tzinfo=None).isoformat()
        user.security = security

        await self.db.commit()

        # Revoke all outstanding access tokens so the old password cannot be used
        # to maintain a session.
        await token_revocation_service.revoke_user_tokens(sub=user.username)

        return True

    async def discover_users(self, search: str | None = None, limit: int = 50) -> list[User]:
        """Discover public users for collaboration.

        Returns only users with profile_visibility='public'.
        Filters by username, first_name, or last_name if search is provided.
        """
        query = select(User).where(User.profile_visibility == "public", User.is_active)

        if search:
            search_filter = or_(
                User.username.ilike(f"%{search}%"),
                User.first_name.ilike(f"%{search}%"),
                User.last_name.ilike(f"%{search}%"),
            )
            query = query.where(search_filter)

        query = query.order_by(User.username.asc()).limit(limit)
        result = await self.db.execute(query)
        return list(result.scalars().all())

    async def get_user_stats(self, user_id: str) -> dict[str, Any]:
        """Get user statistics"""
        from app.models.server import Server

        user = await self.get_by_id(user_id)
        if not user:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found")

        # Count servers
        result = await self.db.execute(select(func.count()).where(Server.user_id == user.id))
        server_count = result.scalar()

        result = await self.db.execute(
            select(func.count()).where(and_(Server.user_id == user.id, Server.status == "running"))
        )
        running_count = result.scalar()

        return {
            "user_id": str(user.id),
            "server_count": server_count,
            "running_servers": running_count,
            "nuke_balance": user.nuke_balance,
            "daily_allowance": user.daily_allowance,
            "role": user.role,
            "is_active": user.is_active,
            "created_at": user.created_at.isoformat() if user.created_at else None,
            "last_login": user.last_login.isoformat() if user.last_login else None,
        }
