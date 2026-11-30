# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Credit authorization holds for paid batch jobs.

A hold reserves a user's maximum possible batch-job charge until the job reaches
a proof-backed terminal result. Callers own the surrounding transaction; every
operation in this module flushes but never commits. The user row is always
locked before any hold row so concurrent holds, settlements and interactive
debits serialize on one ordered lock set.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.time_utils import utc_now
from app.models.credit_hold import CreditHold
from app.models.credit_transaction import CreditTransaction
from app.models.user import User
from app.services.batch_job_evidence import ExecutionDisposition, JobExecutionEvidence

logger = get_logger(__name__)

HELD = "held"
SETTLED = "settled"
RELEASED = "released"
NONE = "none"
BATCH_JOB_USAGE_TYPE = "batch_job_usage"


class CreditHoldError(Exception):
    """Typed hold failure carrying a stable machine-readable code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class HoldSettlement:
    """Result of one idempotent hold settlement."""

    charged: int
    refunded: int
    state: str
    transaction_id: uuid.UUID | None
    unpaid: int


def _as_uuid(value: uuid.UUID | str) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def _no_hold() -> HoldSettlement:
    return HoldSettlement(
        charged=0,
        refunded=0,
        state=NONE,
        transaction_id=None,
        unpaid=0,
    )


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _billable_microseconds(
    *,
    proof_of_start: bool,
    started_at: datetime | None,
    finished_at: datetime | None,
    max_runtime_seconds: int,
) -> int:
    """Return billable elapsed microseconds for one settled execution.

    A proved pre-start outcome cannot bill time. A proved start requires both
    timestamps in order; missing or conflicting evidence raises so the caller
    preserves the hold instead of writing a fabricated charge or refund. The
    interval is clamped to the frozen maximum runtime, so a late reconciliation
    pass cannot bill more than the authorized execution window.
    """
    if not proof_of_start:
        return 0
    if not isinstance(started_at, datetime) or not isinstance(finished_at, datetime):
        raise CreditHoldError("settlement_evidence_untrusted")
    elapsed = _naive_utc(finished_at) - _naive_utc(started_at)
    if elapsed < timedelta(0):
        raise CreditHoldError("settlement_evidence_untrusted")
    elapsed_us = elapsed // timedelta(microseconds=1)
    max_us = max(0, int(max_runtime_seconds or 0)) * 1_000_000
    return min(elapsed_us, max_us)


def batch_job_charge(
    *,
    rate_per_hour: int,
    max_runtime_seconds: int,
    proof_of_start: bool,
    started_at: datetime | None,
    finished_at: datetime | None,
) -> tuple[int, float]:
    """Return ``(charge, observed_seconds)`` from the frozen billing policy.

    A positively observed execution owes at least one credit, even when it ran
    for less than a second. Duration is measured from exact timestamps rather
    than truncated integer seconds; the hold remains the hard upper bound and
    is applied later by :meth:`CreditHoldService.settle_batch_job`.
    """
    elapsed_us = _billable_microseconds(
        proof_of_start=proof_of_start,
        started_at=started_at,
        finished_at=finished_at,
        max_runtime_seconds=max_runtime_seconds,
    )
    observed_seconds = elapsed_us / 1_000_000
    rate = int(rate_per_hour or 0)
    if not proof_of_start or rate <= 0:
        return 0, observed_seconds
    # Exact integer ceil(rate * seconds / 3600) without float rounding drift.
    charge = max(1, -(-(rate * elapsed_us) // 3_600_000_000))
    return charge, observed_seconds


class CreditHoldService:
    """Create, release and settle one job-scoped credit hold at a time."""

    @staticmethod
    async def _held_total(db: AsyncSession, user_id: uuid.UUID) -> int:
        value = await db.scalar(
            select(func.coalesce(func.sum(CreditHold.amount), 0)).where(
                CreditHold.user_id == user_id,
                CreditHold.state == HELD,
            )
        )
        return int(value or 0)

    @staticmethod
    async def held_total(db: AsyncSession, user_id: uuid.UUID | str) -> int:
        return await CreditHoldService._held_total(db, _as_uuid(user_id))

    @staticmethod
    async def spendable_balance(db: AsyncSession, user_id: uuid.UUID | str) -> int:
        """Return balance minus every active hold; a missing user has none."""
        uid = _as_uuid(user_id)
        balance = await db.scalar(select(User.nuke_balance).where(User.id == uid))
        if balance is None:
            return 0
        return int(balance) - await CreditHoldService._held_total(db, uid)

    @staticmethod
    async def _locked_user(db: AsyncSession, user_id: uuid.UUID) -> User | None:
        return await db.scalar(
            select(User)
            .where(User.id == user_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def create_hold(
        db: AsyncSession,
        *,
        user_id: uuid.UUID | str,
        job_id: uuid.UUID | str,
        amount: int,
    ) -> CreditHold:
        """Lock the user, prove spendable balance, then insert one held row."""
        if isinstance(amount, bool) or not isinstance(amount, int) or amount <= 0:
            raise CreditHoldError("invalid_amount")
        uid = _as_uuid(user_id)
        jid = _as_uuid(job_id)
        user = await CreditHoldService._locked_user(db, uid)
        if user is None:
            raise CreditHoldError("user_not_found")
        existing = await db.scalar(
            select(CreditHold)
            .where(CreditHold.job_id == jid)
            .execution_options(populate_existing=True)
        )
        if existing is not None:
            raise CreditHoldError("hold_exists")
        held = await CreditHoldService._held_total(db, uid)
        if int(user.nuke_balance or 0) - held < amount:
            raise CreditHoldError("insufficient_credits")
        hold = CreditHold(
            user_id=uid,
            job_id=jid,
            amount=amount,
            state=HELD,
            charged_credits=0,
            unpaid_credits=0,
            created_at=utc_now(),
        )
        db.add(hold)
        await db.flush()
        return hold

    @staticmethod
    async def _locked_hold(db: AsyncSession, job_id: uuid.UUID) -> CreditHold | None:
        return await db.scalar(
            select(CreditHold)
            .where(CreditHold.job_id == job_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

    @staticmethod
    async def _locked_hold_and_user(
        db: AsyncSession, job_id: uuid.UUID
    ) -> tuple[CreditHold | None, User | None]:
        """Find the hold, then take the user row lock before locking the hold."""
        hold = await db.scalar(
            select(CreditHold)
            .where(CreditHold.job_id == job_id)
            .execution_options(populate_existing=True)
        )
        if hold is None:
            return None, None
        user = await CreditHoldService._locked_user(db, hold.user_id)
        hold = await CreditHoldService._locked_hold(db, job_id)
        return hold, user

    @staticmethod
    async def release(db: AsyncSession, job_id: uuid.UUID | str) -> bool:
        """Idempotently release one held row without charging anything."""
        jid = _as_uuid(job_id)
        hold = await db.scalar(
            select(CreditHold)
            .where(CreditHold.job_id == jid)
            .execution_options(populate_existing=True)
        )
        if hold is None:
            return False
        # Keep the user-then-hold lock order shared by holds and settlement.
        await CreditHoldService._locked_user(db, hold.user_id)
        hold = await CreditHoldService._locked_hold(db, jid)
        if hold is None or hold.state != HELD:
            return False
        hold.state = RELEASED
        hold.charged_credits = 0
        hold.unpaid_credits = 0
        hold.settled_at = utc_now()
        await db.flush()
        return True

    @staticmethod
    async def _apply_settlement(
        db: AsyncSession,
        hold: CreditHold,
        user: User | None,
        *,
        charge: int,
        description: str,
        meta: dict[str, Any] | None = None,
    ) -> HoldSettlement:
        """Write one idempotent settlement for an already locked held row."""
        requested = int(charge or 0)
        bounded = max(0, min(requested, int(hold.amount)))
        balance = max(0, int(user.nuke_balance or 0)) if user is not None else 0
        # Holds are authorizations, not balance deductions. A settlement may
        # only consume the balance that is not reserved by another held row;
        # otherwise one legacy underfunded job could spend another job's funds.
        held = await CreditHoldService._held_total(db, hold.user_id)
        other_held = max(0, held - int(hold.amount))
        available = max(0, balance - other_held)
        charged = min(bounded, available)
        # Unpaid is the part of the requested bill the balance could not cover.
        # Refund is only the authorization that was never billable; an unpaid
        # remainder is debt, not a refund.
        unpaid = bounded - charged
        refunded = int(hold.amount) - bounded
        new_balance = balance - charged

        transaction_id: uuid.UUID | None = None
        if charged > 0:
            if user is not None:
                user.nuke_balance = new_balance
            payload = dict(meta or {})
            payload.update(
                {
                    "job_id": str(hold.job_id),
                    "charged": charged,
                    "refunded": refunded,
                    "unpaid": unpaid,
                }
            )
            transaction = CreditTransaction(
                user_id=hold.user_id,
                amount=-charged,
                balance_after=new_balance,
                type=BATCH_JOB_USAGE_TYPE,
                description=description,
                meta=payload,
            )
            db.add(transaction)
            await db.flush()
            transaction_id = transaction.id

        hold.state = SETTLED
        hold.charged_credits = charged
        hold.unpaid_credits = unpaid
        hold.transaction_id = transaction_id
        hold.settled_at = utc_now()
        await db.flush()

        if unpaid > 0 or refunded > 0:
            logger.info(
                "Batch job credit hold settled",
                extra={
                    "job_id": str(hold.job_id),
                    "held_amount": int(hold.amount),
                    "charged": charged,
                    "refunded": refunded,
                    "unpaid": unpaid,
                },
            )
        return HoldSettlement(
            charged=charged,
            refunded=refunded,
            state=SETTLED,
            transaction_id=transaction_id,
            unpaid=unpaid,
        )

    @staticmethod
    async def settle(
        db: AsyncSession,
        *,
        job_id: uuid.UUID | str,
        charge: int,
        description: str,
        meta: dict[str, Any] | None = None,
    ) -> HoldSettlement:
        """Charge actual usage up to the hold and the current balance.

        Never raises for an insufficient balance: the charge is clamped and the
        unpaid remainder is reported. The end state is stored on the hold and a
        repeat call returns the same result without a second transaction.
        """
        jid = _as_uuid(job_id)
        hold, user = await CreditHoldService._locked_hold_and_user(db, jid)
        if hold is None:
            return _no_hold()
        if hold.state == SETTLED:
            return CreditHoldService._stored_settlement(hold)
        if hold.state == RELEASED:
            return HoldSettlement(
                charged=0,
                refunded=0,
                state=RELEASED,
                transaction_id=None,
                unpaid=0,
            )
        return await CreditHoldService._apply_settlement(
            db,
            hold,
            user,
            charge=charge,
            description=description,
            meta=meta,
        )

    @staticmethod
    async def settle_batch_job(
        db: AsyncSession,
        *,
        job_id: uuid.UUID | str,
        rate_per_hour: int,
        max_runtime_seconds: int,
        execution_evidence: JobExecutionEvidence,
        description: str,
        meta: dict[str, Any] | None = None,
    ) -> HoldSettlement:
        """Settle one paid job from proof of start and its observed interval.

        A started execution without trustworthy timestamps raises
        ``CreditHoldError("settlement_evidence_untrusted")`` before any write so
        the caller's transaction preserves the hold. The caller must keep that
        job unresolved (or ``recovery_required``) instead of finalizing it from
        ambiguous evidence. A proved pre-start outcome settles at zero.
        """
        jid = _as_uuid(job_id)
        hold, user = await CreditHoldService._locked_hold_and_user(db, jid)
        if hold is None:
            return _no_hold()
        if hold.state == SETTLED:
            return CreditHoldService._stored_settlement(hold)
        if hold.state == RELEASED:
            return HoldSettlement(
                charged=0,
                refunded=0,
                state=RELEASED,
                transaction_id=None,
                unpaid=0,
            )

        if execution_evidence.disposition == ExecutionDisposition.PROVED_UNSTARTED:
            if (
                execution_evidence.started_at is not None
                or execution_evidence.finished_at is not None
            ):
                raise CreditHoldError("settlement_evidence_untrusted")
            proof_of_start = False
        elif execution_evidence.disposition == ExecutionDisposition.OBSERVED_START:
            proof_of_start = True
        else:
            raise CreditHoldError("settlement_evidence_untrusted")

        charge, observed_seconds = batch_job_charge(
            rate_per_hour=rate_per_hour,
            max_runtime_seconds=max_runtime_seconds,
            proof_of_start=proof_of_start,
            started_at=execution_evidence.started_at,
            finished_at=execution_evidence.finished_at,
        )
        payload = dict(meta or {})
        payload.update(
            {
                "rate_per_hour": int(rate_per_hour or 0),
                "max_runtime_seconds": int(max_runtime_seconds or 0),
                "observed_seconds": observed_seconds,
                "proof_of_start": bool(proof_of_start),
            }
        )
        return await CreditHoldService._apply_settlement(
            db,
            hold,
            user,
            charge=charge,
            description=description,
            meta=payload,
        )

    @staticmethod
    def _stored_settlement(hold: CreditHold) -> HoldSettlement:
        charged = int(hold.charged_credits or 0)
        unpaid = int(hold.unpaid_credits or 0)
        return HoldSettlement(
            charged=charged,
            refunded=int(hold.amount) - charged - unpaid,
            state=SETTLED,
            transaction_id=hold.transaction_id,
            unpaid=unpaid,
        )


__all__ = [
    "BATCH_JOB_USAGE_TYPE",
    "batch_job_charge",
    "CreditHoldError",
    "CreditHoldService",
    "HELD",
    "HoldSettlement",
    "NONE",
    "RELEASED",
    "SETTLED",
]
