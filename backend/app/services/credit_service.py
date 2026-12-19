# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""
Credit service for managing user credits.
"""

import uuid
from datetime import datetime
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.permissions import Permission
from app.core.security import has_permission
from app.core.time_utils import utc_today_start
from app.models.credit_transaction import CreditTransaction
from app.models.user import User
from app.services.credit_hold_service import CreditHoldService
from app.services.notification_service import NotificationService

logger = get_logger(__name__)

# Transaction type used for daily-allowance grants. Kept as a constant so the
# unique partial-index companion and the idempotency logic in
# grant_daily_allowance stay in sync.
DAILY_ALLOWANCE_TYPE = "daily_allowance"


class CreditService:
    """Credit business logic"""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_balance(self, user_id: str) -> int:
        """Get user's current credit balance"""
        result = await self.db.execute(
            select(User.nuke_balance).where(User.id == uuid.UUID(user_id))
        )
        balance = result.scalar_one_or_none()
        return balance if balance is not None else 0

    async def get_spendable_balance(self, user_id: str) -> int:
        """Balance available after active batch-job holds are reserved."""
        return await CreditHoldService.spendable_balance(self.db, user_id)

    async def _lock_user(self, user_id: str) -> User:
        result = await self.db.execute(
            select(User)
            .where(User.id == uuid.UUID(user_id))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        user = result.scalar_one_or_none()
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"User {user_id} not found",
            )
        return user

    async def get_transaction_history(
        self,
        user_id: str,
        transaction_type: str | None = None,
        from_date: datetime | None = None,
        to_date: datetime | None = None,
        page: int = 1,
        limit: int = 50,
        sort_by: str = "created_at",
        sort_order: str = "desc",
    ) -> dict[str, Any]:
        """Get user's credit transaction history"""

        query = select(CreditTransaction).where(CreditTransaction.user_id == uuid.UUID(user_id))

        if transaction_type:
            query = query.where(CreditTransaction.type == transaction_type)

        if from_date:
            query = query.where(CreditTransaction.created_at >= from_date)

        if to_date:
            query = query.where(CreditTransaction.created_at <= to_date)

        # Dynamic sorting
        sort_column = getattr(CreditTransaction, sort_by, CreditTransaction.created_at)
        if sort_order == "desc":
            query = query.order_by(sort_column.desc())
        else:
            query = query.order_by(sort_column.asc())

        # Get total count
        count_query = select(func.count()).select_from(query.subquery())
        total_result = await self.db.execute(count_query)
        total = total_result.scalar()

        # Apply pagination
        offset = (page - 1) * limit
        query = query.offset(offset).limit(limit)

        result = await self.db.execute(query)
        transactions = result.scalars().all()

        return {
            "transactions": [t.to_dict() for t in transactions],
            "pagination": {
                "page": page,
                "limit": limit,
                "total": total,
                "total_pages": (total + limit - 1) // limit,
            },
        }

    async def _create_transaction(
        self,
        user_id: str,
        amount: int,
        transaction_type: str,
        description: str,
        actor_id: str | None = None,
        server_id: str | None = None,
        meta: dict | None = None,
        *,
        commit: bool = True,
    ) -> CreditTransaction:
        """Create a credit transaction and update user balance.

        Locks the user row with SELECT ... FOR UPDATE so concurrent
        transactions cannot both read the same balance and double-spend
        / double-grant. The balance is re-read from the locked row
        (authoritative) rather than from the unguarded get_balance().

        Positive amounts are clamped to the system-wide max balance
        (settings.credits_max_balance read live from the DB via
        SettingService.get_max_balance) so a user's balance never
        exceeds the cap. The transaction records the *actual* credited
        amount, which may be less than requested; if the cap fully
        absorbs the grant, a 0-amount transaction is still recorded (for
        the daily-allowance idempotency marker and audit clarity).

        ``commit=False`` flushes the ledger row and leaves the transaction
        boundary to the caller, so a multi-field user update commits balance,
        ledger and profile fields exactly once.
        """

        # Lock the user row for the duration of this transaction so
        # concurrent credits/debits serialize on the row lock. Refresh the
        # identity-mapped instance in case another writer won the lock first.
        user = await self._lock_user(user_id)
        current_balance = user.nuke_balance or 0

        # Clamp positive grants to the configured max balance.
        # The cap is read live so admin changes propagate to all workers.
        effective_amount = amount
        if amount > 0:
            from app.services.setting_service import SettingService

            max_balance = await SettingService(self.db).get_max_balance()
            if max_balance > 0 and current_balance + amount > max_balance:
                effective_amount = max(0, max_balance - current_balance)

        new_balance = current_balance + effective_amount

        if effective_amount < 0:
            # Held credits are reserved for outstanding batch jobs. A debit may
            # only consume the spendable remainder, even though the balance
            # itself has not been reduced by the hold.
            held = await CreditHoldService.held_total(self.db, user.id)
            if current_balance - held + effective_amount < 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Insufficient credits. Current: {current_balance}, "
                        f"Held: {held}, Required: {abs(amount)}"
                    ),
                )
        if new_balance < 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Insufficient credits. Current: {current_balance}, Required: {abs(amount)}",
            )

        # Preserve the caller's metadata as-is; only add clamping audit
        # fields when the grant had to be reduced to fit the max-balance cap.
        normalized_meta = dict(meta) if meta else {}
        if effective_amount != amount:
            normalized_meta["capped"] = True
            normalized_meta["requested_amount"] = amount
            normalized_meta["granted_amount"] = effective_amount

        # Update user balance on the locked row
        user.nuke_balance = new_balance

        # Create transaction record
        transaction = CreditTransaction(
            user_id=uuid.UUID(user_id),
            amount=effective_amount,
            balance_after=new_balance,
            type=transaction_type,
            description=description,
            actor_id=uuid.UUID(actor_id) if actor_id else None,
            server_id=uuid.UUID(server_id) if server_id else None,
            meta=normalized_meta,
        )

        self.db.add(transaction)
        if commit:
            await self.db.commit()
            await self.db.refresh(transaction)
        else:
            await self.db.flush()

        return transaction

    async def grant_daily_allowance(self, user_id: str) -> CreditTransaction:
        """Grant daily allowance to a user.

        Idempotent per UTC day: races between concurrent callers (manual
        endpoint + scheduled auto-grant job) are resolved by the unique
        partial index uq_credit_tx_daily_allowance_per_user_per_day.
        We first check cheaply, then rely on the index as the
        authoritative guard: if two callers pass the check and try to
        insert, the second raises IntegrityError which we map to the
        existing "already granted today" 400 response.
        """
        # Lock the user row to serialize concurrent grant attempts in
        # the same worker process (the unique index handles cross-process).
        result = await self.db.execute(
            select(User).where(User.id == uuid.UUID(user_id)).with_for_update()
        )
        user = result.scalar_one_or_none()

        if not user or not user.is_active:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="User not found or inactive"
            )

        # Cheap pre-check: already granted today?
        today_start = utc_today_start()
        result = await self.db.execute(
            select(CreditTransaction).where(
                and_(
                    CreditTransaction.user_id == uuid.UUID(user_id),
                    CreditTransaction.type == DAILY_ALLOWANCE_TYPE,
                    CreditTransaction.created_at >= today_start,
                )
            )
        )
        existing = result.scalar_one_or_none()

        if existing:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Daily allowance already granted today",
            )

        # Attempt the grant. The unique index is the last line of
        # defense against cross-process races; if a concurrent insert
        # wins, we surface the same 400 to the caller instead of 500.
        # Use the effective allowance (override if currently active,
        # else the base amount) so time-boxed boosts take effect for
        # every grant while the override window is open.
        effective_allowance = user.effective_daily_allowance
        try:
            transaction = await self._create_transaction(
                user_id=user_id,
                amount=effective_allowance,
                transaction_type=DAILY_ALLOWANCE_TYPE,
                description=f"Daily allowance: {effective_allowance} credits",
                meta={
                    "source": "auto_grant",
                    "override_active": user.has_active_allowance_override,
                },
            )
        except IntegrityError:
            # The unique partial index fired — another worker just
            # granted the allowance. Roll back the failed insert and
            # return the canonical "already granted" response.
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Daily allowance already granted today",
            ) from None

        # Notify user only if the grant actually added credits.
        # _create_transaction clamps to 0 when the user is at the
        # max-balance cap; recording a 0-amount daily_allowance tx is
        # intentional — it still satisfies the unique index so we don't
        # retry today, but there's no balance change worth notifying.
        if transaction.amount > 0:
            notif_service = NotificationService(self.db)
            await notif_service.daily_allowance(
                user_id=user_id,
                amount=transaction.amount,
                new_balance=transaction.balance_after,
            )

        return transaction

    async def consume_credits(
        self, user_id: str, amount: int, description: str, server_id: str | None = None
    ) -> CreditTransaction:
        """Consume credits for server usage"""
        return await self._create_transaction(
            user_id=user_id,
            amount=-amount,
            transaction_type="server_usage",
            description=description,
            server_id=server_id,
        )

    async def reconcile_server_billing(self, server, plan) -> int:
        """
        Reconcile exact billing when a server stops.
        Calculates exact runtime cost and bills the difference
        from what was already charged via periodic ticks.
        Returns the additional amount billed (0 if nothing to bill).
        The stop caller commits the ledger entry and server cost together.
        """
        if not server.started_at or not server.stopped_at:
            return 0
        if not plan or plan.cost_per_hour <= 0:
            return 0

        # Exact runtime in seconds. Paused intervals are billing-frozen:
        # completed pauses are accumulated in paused_seconds on resume (and
        # folded by stop-from-paused), and a still-open pause interval up to
        # stopped_at counts too if a caller reconciles without folding.
        duration = server.stopped_at - server.started_at
        duration_seconds = duration.total_seconds()
        paused_seconds = float(getattr(server, "paused_seconds", 0.0) or 0.0)
        paused_at = getattr(server, "paused_at", None)
        if paused_at is not None and server.stopped_at > paused_at:
            paused_seconds += (server.stopped_at - paused_at).total_seconds()
        duration_seconds -= paused_seconds

        if duration_seconds <= 0:
            return 0

        # Exact cost for the full runtime
        exact_cost = int((duration_seconds / 3600) * plan.cost_per_hour)
        if exact_cost <= 0:
            exact_cost = 1  # Minimum 1 credit

        # What was already billed via ticks
        already_billed = server.total_cost or 0

        # Amount still owed
        additional_cost = exact_cost - already_billed

        if additional_cost <= 0:
            return 0

        # Hold creation, settlement and debits all serialize on this user row.
        user_id = str(server.user_id)
        user = await self._lock_user(user_id)
        held = await CreditHoldService.held_total(self.db, user.id)
        available = max(0, (user.nuke_balance or 0) - held)
        charge = min(available, additional_cost)
        unpaid = additional_cost - charge
        if charge:
            duration = self._format_duration(duration_seconds)
            description = (
                f"Server usage reconciliation: '{server.name}' "
                f"({duration} at {plan.cost_per_hour} NUKE/hour)"
            )
            if unpaid:
                description = (
                    f"Partial server usage reconciliation: '{server.name}' "
                    f"({duration} at {plan.cost_per_hour} NUKE/hour). Remaining {unpaid} NUKE unpaid."
                )
            server.total_cost = already_billed + charge
            await self._create_transaction(
                user_id=user_id,
                amount=-charge,
                transaction_type="server_usage",
                description=description,
                server_id=str(server.id),
                commit=False,
            )
        if unpaid:
            logger.warning(
                "[CREDIT] Server %s stopped with unpaid balance: %s NUKE (user had %s spendable)",
                server.id,
                unpaid,
                available,
            )
        return charge

    def _format_duration(self, seconds: int) -> str:
        """Format seconds into a human-readable duration"""
        hours = int(seconds // 3600)
        minutes = int((seconds % 3600) // 60)
        secs = int(seconds % 60)
        if hours > 0:
            return f"{hours}h {minutes}m {secs}s"
        elif minutes > 0:
            return f"{minutes}m {secs}s"
        else:
            return f"{secs}s"

    async def grant_credits(
        self,
        user_id: str,
        amount: int,
        actor_id: str,
        reason: str,
        source: str = "admin_panel",
        meta_extra: dict | None = None,
    ) -> CreditTransaction:
        """Grant credits to a user (admin action)"""
        return await self._create_transaction(
            user_id=user_id,
            amount=amount,
            transaction_type="admin_grant",
            description=f"Admin grant: {reason}",
            actor_id=actor_id,
            meta={"reason": reason, "source": source, **(meta_extra or {})},
        )

    async def deduct_credits(
        self, user_id: str, amount: int, actor_id: str, reason: str
    ) -> CreditTransaction:
        """Deduct credits from a user (admin action)"""
        return await self._create_transaction(
            user_id=user_id,
            amount=-amount,
            transaction_type="admin_deduct",
            description=f"Admin deduction: {reason}",
            actor_id=actor_id,
            meta={"reason": reason, "source": "admin_panel"},
        )

    async def set_balance(
        self,
        user_id: str,
        target_balance: int,
        *,
        actor: User,
        reason: str,
        source: str = "admin_panel",
        meta: dict | None = None,
        commit: bool = True,
    ) -> CreditTransaction | None:
        """Set a user's balance to an absolute value through the ledger.

        The user row is locked before the current balance and active holds are
        read, so an absolute admin change cannot overwrite a concurrent debit,
        hold creation or settlement. The absolute target is converted to a
        delta: increases need ``credits:grant`` and obey the max-balance cap;
        decreases need ``credits:deduct`` and may only consume spendable
        credits, never funds reserved by an active batch-job hold.
        """
        if (
            isinstance(target_balance, bool)
            or not isinstance(target_balance, int)
            or target_balance < 0
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Credit balance must be a non-negative integer",
            )

        user = await self._lock_user(user_id)
        current_balance = int(user.nuke_balance or 0)
        delta = target_balance - current_balance
        if delta == 0:
            return None

        if delta > 0:
            if not has_permission(actor, Permission.CREDITS_GRANT):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Insufficient permissions to grant credits",
                )
        else:
            if not has_permission(actor, Permission.CREDITS_DEDUCT):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Insufficient permissions to deduct credits",
                )
            held = await CreditHoldService.held_total(self.db, user.id)
            if current_balance - held + delta < 0:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=(
                        f"Insufficient spendable credits. Current: {current_balance}, "
                        f"Held: {held}, Requested balance: {target_balance}"
                    ),
                )

        return await self._create_transaction(
            user_id=user_id,
            amount=delta,
            transaction_type="admin_grant" if delta > 0 else "admin_deduct",
            description=f"Admin balance adjustment: {reason}",
            actor_id=str(actor.id),
            meta={
                "reason": reason,
                "source": source,
                "previous_balance": current_balance,
                "requested_balance": target_balance,
                **(meta or {}),
            },
            commit=commit,
        )

    async def check_sufficient_credits(self, user_id: str, required: int) -> bool:
        """Check if user has sufficient spendable credits"""
        balance = await self.get_spendable_balance(user_id)
        return balance >= required

    async def get_low_credit_users(
        self, threshold: int = 100, page: int = 1, limit: int = 50
    ) -> dict[str, Any]:
        """Get users with low credits"""
        # Get total count
        count_query = select(func.count()).select_from(
            select(User)
            .where(and_(User.is_active.is_(True), User.nuke_balance <= threshold))
            .subquery()
        )
        total_result = await self.db.execute(count_query)
        total = total_result.scalar()

        # Get paginated results
        offset = (page - 1) * limit
        result = await self.db.execute(
            select(User)
            .where(and_(User.is_active.is_(True), User.nuke_balance <= threshold))
            .order_by(User.nuke_balance.asc())
            .offset(offset)
            .limit(limit)
        )
        users = result.scalars().all()

        return {
            "count": total,
            "users": [
                {
                    "id": str(u.id),
                    "username": u.username,
                    "nuke_balance": u.nuke_balance,
                    "daily_allowance": u.daily_allowance,
                    "email": u.email,
                }
                for u in users
            ],
            "pagination": {
                "page": page,
                "limit": limit,
                "total": total,
                "total_pages": (total + limit - 1) // limit,
            },
        }

    async def get_credit_summary(self, user_id: str) -> dict[str, Any]:
        """Get credit summary for a user"""
        balance = await self.get_balance(user_id)
        held = await CreditHoldService.held_total(self.db, user_id)

        # Get today's consumption
        today_start = utc_today_start()
        result = await self.db.execute(
            select(func.sum(CreditTransaction.amount)).where(
                and_(
                    CreditTransaction.user_id == uuid.UUID(user_id),
                    CreditTransaction.created_at >= today_start,
                    CreditTransaction.type == "server_usage",
                )
            )
        )
        today_consumed = result.scalar() or 0

        # Get total earned
        result = await self.db.execute(
            select(func.sum(CreditTransaction.amount)).where(
                and_(CreditTransaction.user_id == uuid.UUID(user_id), CreditTransaction.amount > 0)
            )
        )
        total_earned = result.scalar() or 0

        # Get total consumed
        result = await self.db.execute(
            select(func.sum(CreditTransaction.amount)).where(
                and_(CreditTransaction.user_id == uuid.UUID(user_id), CreditTransaction.amount < 0)
            )
        )
        total_consumed = abs(result.scalar() or 0)

        return {
            "user_id": user_id,
            "current_balance": balance,
            "held": held,
            "spendable": balance - held,
            "today_consumed": abs(today_consumed),
            "total_earned": total_earned,
            "total_consumed": total_consumed,
        }
