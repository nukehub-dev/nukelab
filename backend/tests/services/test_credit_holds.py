# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Credit hold ledger: spendable balance, release, settlement and idempotency."""

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import Permission
from app.core.roles import _rebuild_expansion_cache
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob
from app.models.credit_hold import CreditHold
from app.models.credit_transaction import CreditTransaction
from app.models.environment_revision import EnvironmentRevision
from app.models.environment_template import EnvironmentTemplate
from app.models.server import Server
from app.models.server_plan import ServerPlan
from app.models.user import User
from app.models.volume import Volume
from app.services.batch_job_evidence import ExecutionDisposition, JobExecutionEvidence
from app.services.credit_hold_service import (
    HELD,
    RELEASED,
    SETTLED,
    CreditHoldError,
    CreditHoldService,
)
from app.services.credit_service import CreditService
from tests.conftest import test_engine
from tests.services.test_batch_job_service import (
    make_environment,
    make_plan,
    make_volume,
)


async def _make_job(db, owner, **overrides):
    _, revision = await make_environment(db)
    plan = await make_plan(db)
    volume = await make_volume(db, owner)
    now = utc_now()
    job = BatchJob(
        user_id=owner.id,
        name=f"hold-job-{uuid.uuid4().hex[:8]}",
        idempotency_key_hash=uuid.uuid4().hex * 2,
        request_fingerprint=uuid.uuid4().hex * 2,
        revision_id=revision.id,
        plan_id=plan.id,
        volume_id=volume.id,
        argv=["true"],
        max_runtime_seconds=1800,
        state="queued",
        state_changed_at=now,
        queue_expires_at=now + timedelta(days=1),
        revision_snapshot={},
        plan_snapshot={},
        volume_snapshot={},
        fencing_token=uuid.uuid4(),
        created_at=now,
        updated_at=now,
        **overrides,
    )
    db.add(job)
    await db.flush()
    return job


@pytest.mark.asyncio
async def test_spendable_balance_subtracts_active_holds(db_session, test_user):
    first_job = await _make_job(db_session, test_user)
    second_job = await _make_job(db_session, test_user)

    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 100
    first = await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=first_job.id, amount=40
    )
    assert first.state == HELD
    assert await CreditHoldService.held_total(db_session, test_user.id) == 40
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 60

    await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=second_job.id, amount=60
    )
    assert await CreditHoldService.held_total(db_session, test_user.id) == 100
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 0
    assert await CreditHoldService.spendable_balance(db_session, uuid.uuid4()) == 0


@pytest.mark.asyncio
async def test_create_hold_rejects_nonpositive_and_insufficient(db_session, test_user):
    job = await _make_job(db_session, test_user)

    with pytest.raises(CreditHoldError, match="invalid_amount"):
        await CreditHoldService.create_hold(
            db_session, user_id=test_user.id, job_id=job.id, amount=0
        )
    with pytest.raises(CreditHoldError, match="insufficient_credits"):
        await CreditHoldService.create_hold(
            db_session, user_id=test_user.id, job_id=job.id, amount=101
        )
    with pytest.raises(CreditHoldError, match="user_not_found"):
        await CreditHoldService.create_hold(
            db_session, user_id=uuid.uuid4(), job_id=job.id, amount=1
        )
    assert await db_session.scalar(select(func.count()).select_from(CreditHold)) == 0


@pytest.mark.asyncio
async def test_hold_requires_spendable_balance_under_concurrent_holds(db_session, test_user):
    first_job = await _make_job(db_session, test_user)
    second_job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=first_job.id, amount=70
    )
    with pytest.raises(CreditHoldError, match="insufficient_credits"):
        await CreditHoldService.create_hold(
            db_session, user_id=test_user.id, job_id=second_job.id, amount=31
        )
    await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=second_job.id, amount=30
    )
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 0


@pytest.mark.asyncio
async def test_release_is_idempotent_and_restores_spendable(db_session, test_user):
    job = await _make_job(db_session, test_user)
    hold = await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=job.id, amount=25
    )

    assert await CreditHoldService.release(db_session, job.id) is True
    await db_session.flush()
    stored = await db_session.get(CreditHold, hold.id, populate_existing=True)
    assert stored.state == RELEASED
    assert stored.charged_credits == 0
    assert stored.settled_at is not None
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 100

    assert await CreditHoldService.release(db_session, job.id) is False
    assert await CreditHoldService.release(db_session, uuid.uuid4()) is False


@pytest.mark.asyncio
async def test_settle_charges_actual_and_refunds_remainder(db_session, test_user):
    job = await _make_job(db_session, test_user)
    hold = await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=job.id, amount=10
    )

    result = await CreditHoldService.settle(
        db_session,
        job_id=job.id,
        charge=4,
        description="Batch job usage",
        meta={
            "rate_per_hour": 10,
            "authorized_credits": 10,
            "observed_seconds": 1440,
        },
    )
    assert result.charged == 4
    assert result.refunded == 6
    assert result.unpaid == 0
    assert result.state == SETTLED
    assert result.transaction_id is not None

    user = await db_session.get(User, test_user.id, populate_existing=True)
    assert user.nuke_balance == 96
    stored = await db_session.get(CreditHold, hold.id, populate_existing=True)
    assert stored.state == SETTLED
    assert stored.charged_credits == 4
    assert stored.transaction_id == result.transaction_id
    assert stored.settled_at is not None

    transaction = await db_session.scalar(
        select(CreditTransaction).where(CreditTransaction.id == result.transaction_id)
    )
    assert transaction.type == "batch_job_usage"
    assert transaction.amount == -4
    assert transaction.balance_after == 96
    assert transaction.meta["job_id"] == str(job.id)
    assert transaction.meta["charged"] == 4
    assert transaction.meta["refunded"] == 6
    assert transaction.meta["unpaid"] == 0

    replay = await CreditHoldService.settle(
        db_session,
        job_id=job.id,
        charge=10,
        description="Duplicate settlement",
        meta={"rate_per_hour": 10},
    )
    assert replay == result
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(CreditTransaction)
            .where(CreditTransaction.user_id == test_user.id)
        )
        == 1
    )
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 96
    assert await CreditHoldService.release(db_session, job.id) is False


@pytest.mark.asyncio
async def test_settle_zero_charge_creates_no_transaction(db_session, test_user):
    job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(db_session, user_id=test_user.id, job_id=job.id, amount=5)

    result = await CreditHoldService.settle(
        db_session,
        job_id=job.id,
        charge=0,
        description="Never started",
        meta={"rate_per_hour": 10, "observed_seconds": 0},
    )
    assert result.charged == 0
    assert result.refunded == 5
    assert result.unpaid == 0
    assert result.transaction_id is None
    assert (
        await db_session.scalar(
            select(func.count())
            .select_from(CreditTransaction)
            .where(CreditTransaction.user_id == test_user.id)
        )
        == 0
    )
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 100


@pytest.mark.asyncio
async def test_settle_partial_balance_keeps_refund_zero_and_records_unpaid(db_session, test_user):
    job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(db_session, user_id=test_user.id, job_id=job.id, amount=10)
    user = await db_session.get(User, test_user.id, populate_existing=True)
    user.nuke_balance = 3
    await db_session.flush()

    result = await CreditHoldService.settle(
        db_session,
        job_id=job.id,
        charge=10,
        description="Partial balance",
        meta={"rate_per_hour": 10, "observed_seconds": 3600},
    )
    assert result.charged == 3
    assert result.refunded == 0
    assert result.unpaid == 7
    assert result.state == SETTLED
    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 0
    hold = await db_session.scalar(select(CreditHold).where(CreditHold.job_id == job.id))
    assert hold.charged_credits == 3
    assert hold.unpaid_credits == 7
    transaction = await db_session.scalar(
        select(CreditTransaction).where(CreditTransaction.id == result.transaction_id)
    )
    assert transaction.amount == -3
    assert transaction.balance_after == 0
    assert transaction.meta["refunded"] == 0
    assert transaction.meta["unpaid"] == 7

    replay = await CreditHoldService.settle(
        db_session,
        job_id=job.id,
        charge=10,
        description="Replay",
        meta={},
    )
    assert replay.charged == 3
    assert replay.refunded == 0
    assert replay.unpaid == 7
    assert replay.transaction_id == result.transaction_id


@pytest.mark.asyncio
async def test_settle_clamps_charge_to_the_hold(db_session, test_user):
    job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(db_session, user_id=test_user.id, job_id=job.id, amount=5)
    result = await CreditHoldService.settle(
        db_session,
        job_id=job.id,
        charge=50,
        description="Over authorization",
        meta={},
    )
    assert result.charged == 5
    assert result.refunded == 0
    assert result.unpaid == 0
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 95


@pytest.mark.asyncio
async def test_settle_without_a_hold_is_a_noop(db_session, test_user):
    result = await CreditHoldService.settle(
        db_session,
        job_id=uuid.uuid4(),
        charge=10,
        description="No hold",
        meta={},
    )
    assert result.charged == 0
    assert result.refunded == 0
    assert result.unpaid == 0
    assert result.state == "none"
    assert result.transaction_id is None


@pytest.mark.asyncio
async def test_settle_after_release_charges_nothing(db_session, test_user):
    job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(db_session, user_id=test_user.id, job_id=job.id, amount=8)
    await CreditHoldService.release(db_session, job.id)

    result = await CreditHoldService.settle(
        db_session,
        job_id=job.id,
        charge=8,
        description="Released hold",
        meta={},
    )
    assert result.charged == 0
    assert result.refunded == 0
    assert result.unpaid == 0
    assert result.state == RELEASED
    assert result.transaction_id is None
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 100


async def _ledger_count(db, user_id):
    return int(
        await db.scalar(
            select(func.count())
            .select_from(CreditTransaction)
            .where(CreditTransaction.user_id == user_id)
        )
        or 0
    )


@pytest.mark.asyncio
async def test_settle_batch_job_charges_one_credit_for_subsecond_run(db_session, test_user):
    job = await _make_job(db_session, test_user)
    hold = await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=job.id, amount=18
    )
    started = utc_now() - timedelta(seconds=10)
    finished = started + timedelta(milliseconds=500)

    result = await CreditHoldService.settle_batch_job(
        db_session,
        job_id=job.id,
        rate_per_hour=36,
        max_runtime_seconds=1800,
        execution_evidence=JobExecutionEvidence(
            ExecutionDisposition.OBSERVED_START, started, finished
        ),
        description="Subsecond run",
        meta={"authorized_credits": 18},
    )

    assert result.charged == 1
    assert result.refunded == 17
    assert result.unpaid == 0
    assert result.state == SETTLED
    assert result.transaction_id is not None
    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 99
    stored_hold = await db_session.get(CreditHold, hold.id, populate_existing=True)
    assert stored_hold.state == SETTLED
    assert stored_hold.charged_credits == 1
    assert stored_hold.transaction_id == result.transaction_id
    transaction = await db_session.scalar(
        select(CreditTransaction).where(CreditTransaction.id == result.transaction_id)
    )
    assert transaction.amount == -1
    assert transaction.balance_after == 99
    assert transaction.meta["observed_seconds"] == 0.5
    assert transaction.meta["proof_of_start"] is True
    assert transaction.meta["rate_per_hour"] == 36
    assert transaction.meta["refunded"] == 17
    assert await _ledger_count(db_session, test_user.id) == 1
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 99


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("elapsed", "expected_charge"),
    [
        (timedelta(seconds=99, microseconds=999999), 1),
        (timedelta(seconds=100), 1),
        (timedelta(seconds=100, microseconds=1), 2),
        (timedelta(seconds=601, milliseconds=500), 7),
    ],
)
async def test_settle_batch_job_uses_exact_fractional_duration(
    db_session, test_user, elapsed, expected_charge
):
    job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(db_session, user_id=test_user.id, job_id=job.id, amount=18)
    started = utc_now() - timedelta(hours=1)

    result = await CreditHoldService.settle_batch_job(
        db_session,
        job_id=job.id,
        rate_per_hour=36,
        max_runtime_seconds=1800,
        execution_evidence=JobExecutionEvidence(
            ExecutionDisposition.OBSERVED_START, started, started + elapsed
        ),
        description="Fractional run",
        meta={"authorized_credits": 18},
    )

    assert result.charged == expected_charge
    assert result.refunded == 18 - expected_charge
    assert result.unpaid == 0
    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 100 - expected_charge
    assert await _ledger_count(db_session, test_user.id) == 1


@pytest.mark.asyncio
async def test_settle_batch_job_prestart_outcome_refunds_zero_charge(db_session, test_user):
    job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(db_session, user_id=test_user.id, job_id=job.id, amount=5)

    result = await CreditHoldService.settle_batch_job(
        db_session,
        job_id=job.id,
        rate_per_hour=36,
        max_runtime_seconds=1800,
        execution_evidence=JobExecutionEvidence(ExecutionDisposition.PROVED_UNSTARTED),
        description="Never started",
        meta={},
    )

    assert result.charged == 0
    assert result.refunded == 5
    assert result.unpaid == 0
    assert result.state == SETTLED
    assert result.transaction_id is None
    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 100
    assert await _ledger_count(db_session, test_user.id) == 0
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 100


@pytest.mark.asyncio
async def test_settle_batch_job_replay_after_terminal_settlement_is_idempotent(
    db_session, test_user
):
    job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(db_session, user_id=test_user.id, job_id=job.id, amount=18)
    started = utc_now() - timedelta(seconds=10)

    first = await CreditHoldService.settle_batch_job(
        db_session,
        job_id=job.id,
        rate_per_hour=36,
        max_runtime_seconds=1800,
        execution_evidence=JobExecutionEvidence(
            ExecutionDisposition.OBSERVED_START, started, started + timedelta(milliseconds=500)
        ),
        description="First settlement",
        meta={},
    )
    replay = await CreditHoldService.settle_batch_job(
        db_session,
        job_id=job.id,
        rate_per_hour=36,
        max_runtime_seconds=1800,
        execution_evidence=JobExecutionEvidence(
            ExecutionDisposition.OBSERVED_START, started, started + timedelta(days=2)
        ),
        description="Replay",
        meta={},
    )

    assert replay == first
    assert await _ledger_count(db_session, test_user.id) == 1
    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 99
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 99


@pytest.mark.asyncio
async def test_settle_batch_job_preserves_hold_when_evidence_is_untrustworthy(
    db_session, test_user
):
    job = await _make_job(db_session, test_user)
    hold = await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=job.id, amount=5
    )
    now = utc_now()

    with pytest.raises(CreditHoldError, match="settlement_evidence_untrusted"):
        await CreditHoldService.settle_batch_job(
            db_session,
            job_id=job.id,
            rate_per_hour=36,
            max_runtime_seconds=1800,
            execution_evidence=JobExecutionEvidence(ExecutionDisposition.UNKNOWN),
            description="Start could not be observed",
        )
    with pytest.raises(CreditHoldError, match="settlement_evidence_untrusted"):
        await CreditHoldService.settle_batch_job(
            db_session,
            job_id=job.id,
            rate_per_hour=36,
            max_runtime_seconds=1800,
            execution_evidence=JobExecutionEvidence(ExecutionDisposition.OBSERVED_START, None, now),
            description="Lost start evidence",
            meta={},
        )
    with pytest.raises(CreditHoldError, match="settlement_evidence_untrusted"):
        await CreditHoldService.settle_batch_job(
            db_session,
            job_id=job.id,
            rate_per_hour=36,
            max_runtime_seconds=1800,
            execution_evidence=JobExecutionEvidence(
                ExecutionDisposition.OBSERVED_START, now, now - timedelta(seconds=1)
            ),
            description="Conflicting timestamps",
            meta={},
        )

    stored_hold = await db_session.get(CreditHold, hold.id, populate_existing=True)
    assert stored_hold.state == HELD
    assert stored_hold.charged_credits == 0
    assert stored_hold.settled_at is None
    stored_job = await db_session.get(BatchJob, job.id, populate_existing=True)
    assert stored_job.state == "queued"
    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 100
    assert await _ledger_count(db_session, test_user.id) == 0
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 95


@pytest.mark.asyncio
async def test_settle_batch_job_clamps_reconciliation_lag_to_max_runtime(db_session, test_user):
    job = await _make_job(db_session, test_user)
    hold = await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=job.id, amount=18
    )
    started = utc_now() - timedelta(days=2)

    result = await CreditHoldService.settle_batch_job(
        db_session,
        job_id=job.id,
        rate_per_hour=36,
        max_runtime_seconds=1800,
        execution_evidence=JobExecutionEvidence(
            ExecutionDisposition.OBSERVED_START, started, utc_now()
        ),
        description="Late reconciliation",
        meta={},
    )

    assert result.charged == 18
    assert result.refunded == 0
    assert result.unpaid == 0
    stored_hold = await db_session.get(CreditHold, hold.id, populate_existing=True)
    assert stored_hold.charged_credits == 18
    transaction = await db_session.scalar(
        select(CreditTransaction).where(CreditTransaction.id == result.transaction_id)
    )
    assert transaction.meta["observed_seconds"] == 1800.0
    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 82


@pytest.mark.asyncio
async def test_settlement_cannot_consume_another_jobs_held_credits(db_session, test_user):
    first_job = await _make_job(db_session, test_user)
    second_job = await _make_job(db_session, test_user)
    first_hold = await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=first_job.id, amount=10
    )
    second_hold = await CreditHoldService.create_hold(
        db_session, user_id=test_user.id, job_id=second_job.id, amount=4
    )
    # Simulate a legacy underfunded account: both authorizations were created
    # against a larger balance that has since been spent outside the hold.
    user = await db_session.get(User, test_user.id, populate_existing=True)
    user.nuke_balance = 5
    await db_session.flush()

    first = await CreditHoldService.settle_batch_job(
        db_session,
        job_id=first_job.id,
        rate_per_hour=10,
        max_runtime_seconds=3600,
        execution_evidence=JobExecutionEvidence(
            ExecutionDisposition.OBSERVED_START, utc_now() - timedelta(hours=1), utc_now()
        ),
        description="First job",
        meta={},
    )
    assert first.charged == 1
    assert first.unpaid == 9
    assert first.refunded == 0
    assert first.state == SETTLED

    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 4
    stored_second = await db_session.get(CreditHold, second_hold.id, populate_existing=True)
    assert stored_second.state == HELD
    assert await CreditHoldService.held_total(db_session, test_user.id) == 4
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 0

    second = await CreditHoldService.settle(
        db_session,
        job_id=second_job.id,
        charge=4,
        description="Second job",
        meta={},
    )
    assert second.charged == 4
    assert second.unpaid == 0
    assert second.refunded == 0
    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 0
    stored_first = await db_session.get(CreditHold, first_hold.id, populate_existing=True)
    assert stored_first.charged_credits == 1
    assert stored_first.unpaid_credits == 9
    assert await _ledger_count(db_session, test_user.id) == 2


@pytest.mark.asyncio
async def test_set_balance_at_active_hold_total_is_allowed_below_is_rejected(
    db_session, test_user, admin_user
):
    job = await _make_job(db_session, test_user)
    await CreditHoldService.create_hold(db_session, user_id=test_user.id, job_id=job.id, amount=40)
    service = CreditService(db_session)

    adjusted = await service.set_balance(
        str(test_user.id),
        40,
        actor=admin_user,
        reason="Leave only the held funds",
    )
    assert adjusted is not None
    assert adjusted.amount == -60
    assert adjusted.balance_after == 40

    with pytest.raises(HTTPException) as rejected:
        await service.set_balance(
            str(test_user.id),
            39,
            actor=admin_user,
            reason="Dip into held funds",
        )
    assert rejected.value.status_code == 400

    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 40
    assert await CreditHoldService.held_total(db_session, test_user.id) == 40
    assert await CreditHoldService.spendable_balance(db_session, test_user.id) == 0
    assert await _ledger_count(db_session, test_user.id) == 1


@pytest.mark.asyncio
async def test_set_balance_direction_requires_matching_permission(
    db_session, test_user, support_user
):
    from app.core.roles import ROLE_PERMISSIONS

    service = CreditService(db_session)

    # Support may grant but not deduct.
    granted = await service.set_balance(str(test_user.id), 150, actor=support_user, reason="Grant")
    assert granted is not None
    assert granted.amount == 50
    with pytest.raises(HTTPException) as denied:
        await service.set_balance(str(test_user.id), 120, actor=support_user, reason="Deduct")
    assert denied.value.status_code == 403

    # A deduct-only actor cannot grant.
    ROLE_PERMISSIONS["support"] = [Permission.CREDITS_DEDUCT]
    _rebuild_expansion_cache()
    with pytest.raises(HTTPException) as denied:
        await service.set_balance(str(test_user.id), 200, actor=support_user, reason="Grant")
    assert denied.value.status_code == 403
    deducted = await service.set_balance(
        str(test_user.id), 120, actor=support_user, reason="Deduct"
    )
    assert deducted is not None
    assert deducted.amount == -30

    # A role without either permission cannot change the balance at all.
    with pytest.raises(HTTPException) as denied:
        await service.set_balance(str(test_user.id), 100, actor=test_user, reason="Self")
    assert denied.value.status_code == 403

    stored_user = await db_session.get(User, test_user.id, populate_existing=True)
    assert stored_user.nuke_balance == 120
    assert await _ledger_count(db_session, test_user.id) == 2


@pytest_asyncio.fixture
async def committed_hold_world():
    """Committed jobs, an owner and an admin actor for cross-session races."""
    marker = uuid.uuid4().hex
    owner_id = uuid.uuid4()
    actor_id = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as seed, seed.begin():
        owner = User(
            id=owner_id,
            username=f"hold_{marker}",
            email=f"{marker}@example.test",
            role="user",
            is_active=True,
            nuke_balance=100,
        )
        actor = User(
            id=actor_id,
            username=f"hold_admin_{marker}",
            email=f"hold_admin_{marker}@example.test",
            role="admin",
            is_active=True,
            nuke_balance=0,
        )
        seed.add_all([owner, actor])
        await seed.flush()
        _, revision = await make_environment(seed)
        plan = await make_plan(seed)
        volume = await make_volume(seed, owner)
        jobs = []
        for index in range(2):
            now = utc_now()
            job = BatchJob(
                user_id=owner_id,
                name=f"hold-race-{marker}-{index}",
                idempotency_key_hash=uuid.uuid4().hex * 2,
                request_fingerprint=uuid.uuid4().hex * 2,
                revision_id=revision.id,
                plan_id=plan.id,
                volume_id=volume.id,
                argv=["true"],
                max_runtime_seconds=1800,
                state="queued",
                state_changed_at=now,
                queue_expires_at=now + timedelta(days=1),
                revision_snapshot={},
                plan_snapshot={},
                volume_snapshot={},
                fencing_token=uuid.uuid4(),
                created_at=now,
                updated_at=now,
            )
            seed.add(job)
            await seed.flush()
            jobs.append(job.id)
    fixture = SimpleNamespace(
        owner_id=owner_id,
        actor_id=actor_id,
        job_ids=jobs,
        template_id=revision.template_id,
        plan_id=plan.id,
        volume_id=volume.id,
    )
    try:
        yield fixture
    finally:
        async with AsyncSession(test_engine) as cleanup, cleanup.begin():
            await cleanup.execute(delete(CreditHold).where(CreditHold.user_id == owner_id))
            await cleanup.execute(delete(BatchJob).where(BatchJob.user_id == owner_id))
            await cleanup.execute(delete(Volume).where(Volume.owner_id == owner_id))
            await cleanup.execute(
                delete(EnvironmentRevision).where(
                    EnvironmentRevision.template_id == fixture.template_id
                )
            )
            await cleanup.execute(
                delete(EnvironmentTemplate).where(EnvironmentTemplate.id == fixture.template_id)
            )
            await cleanup.execute(delete(ServerPlan).where(ServerPlan.id == fixture.plan_id))
            await cleanup.execute(delete(User).where(User.id.in_([owner_id, actor_id])))


@pytest.mark.asyncio
async def test_concurrent_holds_serialize_on_the_user_row(committed_hold_world):
    fixture = committed_hold_world
    barrier = asyncio.Barrier(2)

    async def hold(job_id):
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            await asyncio.wait_for(barrier.wait(), timeout=5)
            try:
                created = await CreditHoldService.create_hold(
                    db, user_id=fixture.owner_id, job_id=job_id, amount=60
                )
                await db.commit()
                return created.id
            except CreditHoldError as exc:
                await db.rollback()
                return exc.code

    results = await asyncio.wait_for(
        asyncio.gather(hold(fixture.job_ids[0]), hold(fixture.job_ids[1])),
        timeout=10,
    )
    assert sum(isinstance(result, uuid.UUID) for result in results) == 1
    assert results.count("insufficient_credits") == 1

    async with AsyncSession(test_engine) as verify:
        assert (
            await verify.scalar(
                select(func.count())
                .select_from(CreditHold)
                .where(CreditHold.user_id == fixture.owner_id, CreditHold.state == HELD)
            )
            == 1
        )
        assert await CreditHoldService.spendable_balance(verify, fixture.owner_id) == 40


@pytest.mark.asyncio
async def test_concurrent_adjustment_and_hold_creation_cannot_double_spend(committed_hold_world):
    fixture = committed_hold_world
    barrier = asyncio.Barrier(2)

    async def adjust():
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            actor = await db.get(User, fixture.actor_id)
            await asyncio.wait_for(barrier.wait(), timeout=5)
            try:
                transaction = await CreditService(db).set_balance(
                    str(fixture.owner_id), 50, actor=actor, reason="Concurrent adjustment"
                )
                await db.commit()
                return transaction.amount if transaction else 0
            except HTTPException as exc:
                await db.rollback()
                return exc.status_code

    async def hold():
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            await asyncio.wait_for(barrier.wait(), timeout=5)
            try:
                await CreditHoldService.create_hold(
                    db, user_id=fixture.owner_id, job_id=fixture.job_ids[0], amount=60
                )
                await db.commit()
                return "held"
            except CreditHoldError as exc:
                await db.rollback()
                return exc.code

    adjusted, held = await asyncio.wait_for(asyncio.gather(adjust(), hold()), timeout=10)
    async with AsyncSession(test_engine) as verify:
        balance = int(
            await verify.scalar(select(User.nuke_balance).where(User.id == fixture.owner_id))
        )
        held_total = await CreditHoldService.held_total(verify, fixture.owner_id)
        ledger = int(
            await verify.scalar(
                select(func.count())
                .select_from(CreditTransaction)
                .where(CreditTransaction.user_id == fixture.owner_id)
            )
            or 0
        )

    if held == "held":
        assert adjusted == 400
        assert balance == 100
        assert held_total == 60
        assert ledger == 0
    else:
        assert held == "insufficient_credits"
        assert adjusted == -50
        assert balance == 50
        assert held_total == 0
        assert ledger == 1


@pytest.mark.asyncio
async def test_server_stop_billing_waits_for_concurrent_hold(committed_hold_world):
    fixture = committed_hold_world
    server_id = uuid.uuid4()
    stopped_at = utc_now()
    async with AsyncSession(test_engine) as seed, seed.begin():
        seed.add(
            Server(
                id=server_id,
                user_id=fixture.owner_id,
                name="stopped-with-hold",
                status="stopped",
                started_at=stopped_at - timedelta(hours=1),
                stopped_at=stopped_at,
                total_cost=0,
            )
        )

    async def reconcile(connection_ready):
        async with AsyncSession(test_engine) as db, db.begin():
            server = await db.get(Server, server_id)
            connection_ready.set_result(await db.scalar(select(func.pg_backend_pid())))
            return await CreditService(db).reconcile_server_billing(
                server, SimpleNamespace(cost_per_hour=10)
            )

    try:
        async with AsyncSession(test_engine) as holder, holder.begin():
            await CreditHoldService.create_hold(
                holder, user_id=fixture.owner_id, job_id=fixture.job_ids[0], amount=95
            )
            connection_ready = asyncio.get_running_loop().create_future()
            async with asyncio.TaskGroup() as tasks:
                billing = tasks.create_task(reconcile(connection_ready))
                async with asyncio.timeout(5):
                    pid = await connection_ready
                    while not await holder.scalar(select(func.pg_blocking_pids(pid))):
                        await asyncio.sleep(0.01)
                await holder.commit()
        assert billing.result() == 5

        async with AsyncSession(test_engine) as verify:
            server = await verify.get(Server, server_id)
            assert server.total_cost == 5
            assert await CreditHoldService.held_total(verify, fixture.owner_id) == 95
            assert await CreditService(verify).get_balance(str(fixture.owner_id)) == 95
            transaction = await verify.scalar(
                select(CreditTransaction).where(CreditTransaction.server_id == server_id)
            )
            assert (transaction.amount, transaction.balance_after) == (-5, 95)
    finally:
        async with AsyncSession(test_engine) as cleanup, cleanup.begin():
            await cleanup.execute(delete(Server).where(Server.id == server_id))


@pytest.mark.asyncio
async def test_concurrent_adjustment_and_interactive_debit_serialize(committed_hold_world):
    fixture = committed_hold_world
    barrier = asyncio.Barrier(2)

    async def adjust():
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            actor = await db.get(User, fixture.actor_id)
            await asyncio.wait_for(barrier.wait(), timeout=5)
            try:
                transaction = await CreditService(db).set_balance(
                    str(fixture.owner_id), 0, actor=actor, reason="Concurrent adjustment"
                )
                await db.commit()
                return transaction.amount if transaction else 0
            except HTTPException as exc:
                await db.rollback()
                return exc.status_code

    async def debit():
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            await asyncio.wait_for(barrier.wait(), timeout=5)
            try:
                await CreditService(db).consume_credits(
                    str(fixture.owner_id), 100, "Concurrent interactive debit"
                )
                await db.commit()
                return "debited"
            except HTTPException as exc:
                await db.rollback()
                return exc.status_code

    adjusted, debited = await asyncio.wait_for(asyncio.gather(adjust(), debit()), timeout=10)
    async with AsyncSession(test_engine) as verify:
        balance = int(
            await verify.scalar(select(User.nuke_balance).where(User.id == fixture.owner_id))
        )
        held_total = await CreditHoldService.held_total(verify, fixture.owner_id)
        ledger = int(
            await verify.scalar(
                select(func.count())
                .select_from(CreditTransaction)
                .where(CreditTransaction.user_id == fixture.owner_id)
            )
            or 0
        )

    assert balance == 0
    assert held_total == 0
    assert ledger == 1
    if debited == "debited":
        assert adjusted == 0
    else:
        assert debited == 400
        assert adjusted == -100


@pytest.mark.asyncio
async def test_concurrent_adjustment_and_settlement_serialize(committed_hold_world):
    fixture = committed_hold_world
    async with AsyncSession(test_engine, expire_on_commit=False) as seed:
        await CreditHoldService.create_hold(
            seed, user_id=fixture.owner_id, job_id=fixture.job_ids[0], amount=10
        )
        await seed.commit()
    barrier = asyncio.Barrier(2)

    async def adjust():
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            actor = await db.get(User, fixture.actor_id)
            await asyncio.wait_for(barrier.wait(), timeout=5)
            try:
                transaction = await CreditService(db).set_balance(
                    str(fixture.owner_id), 50, actor=actor, reason="Concurrent adjustment"
                )
                await db.commit()
                return transaction.amount if transaction else 0
            except HTTPException as exc:
                await db.rollback()
                return exc.status_code

    async def settle():
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            await asyncio.wait_for(barrier.wait(), timeout=5)
            result = await CreditHoldService.settle(
                db,
                job_id=fixture.job_ids[0],
                charge=10,
                description="Concurrent settlement",
                meta={},
            )
            await db.commit()
            return result.charged

    adjusted, settled = await asyncio.wait_for(asyncio.gather(adjust(), settle()), timeout=10)
    async with AsyncSession(test_engine) as verify:
        balance = int(
            await verify.scalar(select(User.nuke_balance).where(User.id == fixture.owner_id))
        )
        held_total = await CreditHoldService.held_total(verify, fixture.owner_id)
        hold = await verify.scalar(
            select(CreditHold).where(CreditHold.job_id == fixture.job_ids[0])
        )
        usage_transactions = int(
            await verify.scalar(
                select(func.count())
                .select_from(CreditTransaction)
                .where(
                    CreditTransaction.user_id == fixture.owner_id,
                    CreditTransaction.type == "batch_job_usage",
                )
            )
            or 0
        )
        ledger = int(
            await verify.scalar(
                select(func.count())
                .select_from(CreditTransaction)
                .where(CreditTransaction.user_id == fixture.owner_id)
            )
            or 0
        )

    # Adjustment first: 100 -> 50, then settlement charges 10. Settlement
    # first: 100 -> 90, then adjustment sets the absolute target to 50.
    assert adjusted in (-50, -40)
    assert settled == 10
    assert hold.state == SETTLED
    assert hold.charged_credits == 10
    assert held_total == 0
    assert balance in (40, 50)
    assert usage_transactions == 1
    assert ledger == 2
