# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

"""Batch job retries, backoff spawn intents, and atomic parameter sweeps."""

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.time_utils import utc_now
from app.models.batch_job import BatchJob, BatchJobGroup
from app.models.credit_hold import CreditHold
from app.models.environment_revision import EnvironmentRevision
from app.models.environment_template import EnvironmentTemplate
from app.models.server_plan import ServerPlan
from app.models.user import User
from app.models.volume import Volume
from app.models.volume_operation import VolumeOperation
from app.schemas.batch_job import BatchJobSubmitRequest, BatchJobSweepRequest, RetryPolicy
from app.services.batch_job_dispatch_service import BatchJobDispatchService
from app.services.batch_job_finalizer import BatchJobFinalizer
from app.services.batch_job_retry_service import (
    BatchJobRetryService,
    compute_backoff_seconds,
    derived_child_idempotency_key,
    is_retryable_outcome,
    maybe_stamp_retry_intent,
    normalize_retry_policy,
)
from app.services.batch_job_service import BatchJobService, JobError
from app.services.credit_hold_service import HELD, CreditHoldService
from tests.conftest import test_engine
from tests.services.test_batch_job_runtime import (
    committed_admitted_job as committed_admitted_job,
)
from tests.services.test_batch_job_runtime import (
    committed_queued_job as committed_queued_job,
)
from tests.services.test_batch_job_runtime import load_job, make_driver, set_job
from tests.services.test_batch_job_service import make_resources, submit_request

ZERO_BACKOFF = {"max_attempts": 3, "backoff_base_seconds": 0, "backoff_cap_seconds": 0}


@pytest.fixture
def retries_enabled(monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_submission_enabled", True)
    return settings


async def _stamp_terminal(job_id, **values):
    """Write terminal fields and run the intent stamp in that transaction."""
    async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
        job = await db.get(BatchJob, job_id, populate_existing=True)
        for key, value in values.items():
            setattr(job, key, value)
        return maybe_stamp_retry_intent(job, utc_now())


async def _chain_children(root_id):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        return list(
            (
                await db.scalars(
                    select(BatchJob)
                    .where(BatchJob.root_id == root_id)
                    .order_by(BatchJob.attempt_number.asc())
                )
            ).all()
        )


async def _spawn_scan():
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        return await BatchJobRetryService(db).spawn_due_retries(limit=50)


async def _committed_fixture(*, cost_per_hour=0, balance=1000):
    """Real-commit owner/resources for tests that cross sessions (spawner)."""
    marker = uuid.uuid4().hex
    owner_id = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
        owner = User(
            id=owner_id,
            username=f"retry-{marker}",
            email=f"retry-{marker}@example.test",
            role="user",
            is_active=True,
            is_verified=True,
            nuke_balance=balance,
        )
        db.add(owner)
        await db.flush()
        _template, revision, plan, volume = await make_resources(
            db, owner, cost_per_hour=cost_per_hour
        )
    return SimpleNamespace(
        owner_id=owner_id,
        revision_id=revision.id,
        plan_id=plan.id,
        volume_id=volume.id,
    )


async def _cleanup_committed(owner_id):
    # Other suites share this test database; a concurrent truncation from a
    # parallel session can deadlock the delete order, so retry the whole
    # cleanup a few times before giving up.
    for attempt in range(5):
        try:
            async with AsyncSession(test_engine) as cleanup, cleanup.begin():
                await cleanup.execute(
                    delete(VolumeOperation).where(VolumeOperation.owner_id == owner_id)
                )
                await cleanup.execute(delete(CreditHold).where(CreditHold.user_id == owner_id))
                await cleanup.execute(delete(BatchJob).where(BatchJob.user_id == owner_id))
                await cleanup.execute(
                    delete(BatchJobGroup).where(BatchJobGroup.user_id == owner_id)
                )
                await cleanup.execute(delete(Volume).where(Volume.owner_id == owner_id))
                await cleanup.execute(
                    delete(EnvironmentRevision).where(
                        EnvironmentRevision.template_id.in_(
                            select(EnvironmentTemplate.id).where(
                                EnvironmentTemplate.slug.like("batch-env-%")
                            )
                        )
                    )
                )
                await cleanup.execute(
                    delete(EnvironmentTemplate).where(EnvironmentTemplate.slug.like("batch-env-%"))
                )
                await cleanup.execute(
                    delete(ServerPlan).where(ServerPlan.slug.like("batch-plan-%"))
                )
                await cleanup.execute(delete(User).where(User.id == owner_id))
            return
        except Exception as exc:  # deadlock / lock timeout from a parallel suite
            if attempt == 4 or "deadlock" not in str(exc).lower():
                raise
            await asyncio.sleep(0.5 * (attempt + 1))


async def _submit_committed(fixture, *, retry_policy=None, **overrides):
    payload = {
        "name": "Checksum run",
        "revision_id": fixture.revision_id,
        "plan_id": fixture.plan_id,
        "volume_id": fixture.volume_id,
        "argv": ["python", "/work/input.py"],
        "max_runtime_seconds": 600,
    }
    payload.update(overrides)
    if retry_policy is not None:
        payload["retry_policy"] = retry_policy
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, fixture.owner_id)
        return await BatchJobService(db).submit(
            owner, uuid.uuid4().hex, BatchJobSubmitRequest(**payload)
        )


async def _detail_committed(fixture, job_id):
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, fixture.owner_id)
        return await BatchJobService(db).get(owner, job_id)


# ── Pure classification / policy / backoff ───────────────────────────────────


@pytest.mark.parametrize(
    ("state", "outcome", "exit_code", "reason", "expected"),
    [
        ("failed", "failed", 3, "nonzero_exit", True),
        ("failed", "failed", 137, "oom_killed", True),
        ("failed", "failed", 1, None, True),
        ("timed_out", "timed_out", 124, "job_deadline_exceeded", True),
        ("timed_out", "timed_out", None, "job_deadline_exceeded", True),
        ("succeeded", "succeeded", 0, None, False),
        ("failed", "failed", 0, "nonzero_exit", False),
        ("failed", "failed", None, "nonzero_exit", False),
        ("failed", "failed", 3, "billing_unavailable", False),
        ("failed", "failed", 3, "insufficient_credits", False),
        ("failed", "failed", 3, "plan_unavailable", False),
        ("failed", "failed", 3, "plan_changed", False),
        ("failed", "failed", 3, "artifact_missing", False),
        ("failed", "failed", 3, "revision_unavailable", False),
        ("failed", "failed", 3, "quota_exceeded", False),
        ("failed", "failed", 137, "runtime_unverifiable", False),
        ("failed", "runtime_unverifiable", 137, "runtime_unverifiable", False),
        ("cancelled", "cancelled", 3, "request_cancelled", False),
        ("expired", "expired", None, "queue_expired", False),
        ("recovery_required", None, None, "runtime_unverifiable", False),
        ("queued", None, None, None, False),
    ],
)
def test_retryable_outcome_classification(state, outcome, exit_code, reason, expected):
    assert is_retryable_outcome(state, outcome, exit_code, reason) is expected


def test_backoff_is_deterministic_capped_exponential():
    policy = {"max_attempts": 5, "backoff_base_seconds": 30, "backoff_cap_seconds": 100}
    assert [compute_backoff_seconds(policy, attempt) for attempt in range(1, 6)] == [
        30,
        60,
        100,
        100,
        100,
    ]


def test_normalize_retry_policy_defaults_and_bounds(monkeypatch):
    assert normalize_retry_policy(None) == {
        "max_attempts": 1,
        "backoff_base_seconds": settings.batch_jobs_retry_default_backoff_seconds,
        "backoff_cap_seconds": settings.batch_jobs_retry_max_backoff_seconds,
    }
    with pytest.raises(ValueError, match="invalid_retry_policy"):
        normalize_retry_policy(
            {"max_attempts": 2, "backoff_base_seconds": 7200, "backoff_cap_seconds": 7200}
        )
    with pytest.raises(ValueError, match="invalid_retry_policy"):
        normalize_retry_policy(
            {"max_attempts": 2, "backoff_base_seconds": 100, "backoff_cap_seconds": 50}
        )
    monkeypatch.setattr(settings, "batch_jobs_retry_max_attempts", 2)
    with pytest.raises(ValueError, match="invalid_retry_policy"):
        normalize_retry_policy({"max_attempts": 3})
    with pytest.raises(ValidationError):
        RetryPolicy(max_attempts=6)


# ── Submission-time validation ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_submit_rejects_policy_beyond_config_caps(db_session, test_user, retries_enabled):
    _, revision, plan, volume = await make_resources(db_session, test_user)
    request = submit_request(
        revision,
        plan,
        volume,
        retry_policy=RetryPolicy(
            max_attempts=3, backoff_base_seconds=7200, backoff_cap_seconds=7200
        ),
    )
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)
    assert raised.value.code == "invalid_retry_policy"
    assert raised.value.status_code == 422
    assert raised.value.field == "retry_policy"


@pytest.mark.asyncio
async def test_paid_worst_case_above_root_cap_is_refused_at_submit(
    db_session, test_user, retries_enabled, monkeypatch
):
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_retry_max_total_credits_per_root", 10)
    test_user.nuke_balance = 1000
    await db_session.commit()
    _, revision, plan, volume = await make_resources(db_session, test_user, cost_per_hour=36)
    # Per attempt: ceil(36 * 600 / 3600) = 6 credits; two attempts = 12 > 10.
    request = submit_request(
        revision,
        plan,
        volume,
        retry_policy=RetryPolicy(max_attempts=2, backoff_base_seconds=0, backoff_cap_seconds=0),
    )
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit(test_user, uuid.uuid4().hex, request)
    assert raised.value.code == "retry_cost_cap_exceeded"
    assert raised.value.status_code == 422
    jobs = await db_session.scalar(
        select(func.count()).select_from(BatchJob).where(BatchJob.user_id == test_user.id)
    )
    holds = await db_session.scalar(
        select(func.count()).select_from(CreditHold).where(CreditHold.user_id == test_user.id)
    )
    assert jobs == 0
    assert holds == 0


# ── Finalizer-driven spawn ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_failed_terminal_spawns_retry_child_through_finalizer(
    committed_admitted_job, retries_enabled
):
    fixture = committed_admitted_job
    await set_job(fixture.job_id, retry_policy=dict(ZERO_BACKOFF, max_attempts=2))
    parent = await load_job(fixture.job_id)

    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        result = await BatchJobFinalizer(db, fixture.driver).finalize(
            fixture.job_id,
            fencing_token=fixture.admission.fencing_token,
            state="failed",
            outcome_code="failed",
            reason_code="nonzero_exit",
            proof_class="runtime",
            exit_code=3,
            executor_terminated=True,
        )

    assert result.applied is True
    parent = await load_job(fixture.job_id)
    assert parent.state == "failed"
    assert parent.retry_spawn_pending is False
    assert parent.retry_spawned_child_id is not None
    child = await load_job(parent.retry_spawned_child_id)
    assert child.parent_id == parent.id
    assert child.root_id == parent.id
    assert child.attempt_number == 2
    assert child.state == "queued"
    assert child.argv == parent.argv
    assert child.request_fingerprint == parent.request_fingerprint
    assert child.retry_policy["max_attempts"] == 2
    assert child.next_attempt_at == parent.next_attempt_at or child.next_attempt_at is not None
    ttl = timedelta(seconds=settings.batch_jobs_queue_ttl_seconds)
    assert child.queue_expires_at == child.next_attempt_at + ttl


@pytest.mark.asyncio
async def test_cancelled_and_policy_failures_never_spawn(retries_enabled):
    fixture = await _committed_fixture()
    try:
        cases = [
            {
                "state": "cancelled",
                "outcome_code": "cancelled",
                "exit_code": 3,
                "reason_code": "request_cancelled",
            },
            {
                "state": "expired",
                "outcome_code": "expired",
                "exit_code": None,
                "reason_code": "queue_expired",
            },
            {
                "state": "failed",
                "outcome_code": "failed",
                "exit_code": None,
                "reason_code": "billing_unavailable",
            },
            {
                "state": "failed",
                "outcome_code": "failed",
                "exit_code": None,
                "reason_code": "plan_unavailable",
            },
            {
                "state": "failed",
                "outcome_code": "failed",
                "exit_code": 137,
                "reason_code": "runtime_unverifiable",
            },
            {
                "state": "succeeded",
                "outcome_code": "succeeded",
                "exit_code": 0,
                "reason_code": None,
            },
        ]
        parent_ids = []
        for terminal in cases:
            detail = await _submit_committed(
                fixture,
                retry_policy=RetryPolicy(
                    max_attempts=3, backoff_base_seconds=0, backoff_cap_seconds=0
                ),
            )
            parent_ids.append(detail.id)
            stamped = await _stamp_terminal(
                detail.id,
                finished_at=utc_now(),
                result_recorded_at=utc_now(),
                **terminal,
            )
            assert stamped is False

        await set_job(parent_ids[0], state="recovery_required", reason_code="runtime_unverifiable")
        report = await _spawn_scan()
        assert report.spawned == 0
        children = await _chain_children(parent_ids[0])
        assert len(children) == 1
    finally:
        await _cleanup_committed(fixture.owner_id)


# ── Crash recovery / idempotency ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_intent_redrive_creates_exactly_one_child(retries_enabled):
    fixture = await _committed_fixture()
    try:
        detail = await _submit_committed(
            fixture,
            retry_policy=RetryPolicy(max_attempts=3, backoff_base_seconds=0, backoff_cap_seconds=0),
        )
        assert detail.attempt_number == 1
        assert detail.root_id == detail.id
        assert detail.retry_policy.max_attempts == 3

        # Simulate a finalizer that stamped the intent and committed, then died
        # before spawning: terminal retryable row, pending intent, no child.
        await set_job(
            detail.id,
            state="failed",
            outcome_code="failed",
            exit_code=3,
            reason_code="nonzero_exit",
            finished_at=utc_now(),
            result_recorded_at=utc_now(),
            retry_spawn_pending=True,
            next_attempt_at=utc_now() - timedelta(seconds=1),
        )

        first = await _spawn_scan()
        assert (first.spawned, first.replayed, first.exhausted) == (1, 0, 0)
        second = await _spawn_scan()
        assert second.spawned == 0 and second.replayed == 0
        chain = await _chain_children(detail.id)
        assert [job.attempt_number for job in chain] == [1, 2]
        child_id = chain[1].id

        # Crash after the child committed but before the intent cleared: the
        # derived key replays the same child instead of creating a second one.
        await set_job(
            detail.id,
            retry_spawn_pending=True,
            next_attempt_at=utc_now() - timedelta(seconds=1),
        )
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            replay = await BatchJobRetryService(db).spawn_retry(detail.id)
        assert replay.outcome == "replayed"
        assert replay.child_id == child_id
        chain = await _chain_children(detail.id)
        assert len(chain) == 2

        parent_detail = await _detail_committed(fixture, detail.id)
        assert [a.attempt_number for a in parent_detail.attempts] == [1, 2]
        assert parent_detail.attempts[1].id == child_id
        child_detail = await _detail_committed(fixture, child_id)
        assert child_detail.parent_id == detail.id
        assert child_detail.attempt_number == 2
        assert child_detail.retry_policy.max_attempts == 3
    finally:
        await _cleanup_committed(fixture.owner_id)


@pytest.mark.asyncio
async def test_backoff_gates_spawn_and_dispatch_until_due(retries_enabled, committed_queued_job):
    fixture = await _committed_fixture()
    try:
        detail = await _submit_committed(
            fixture,
            retry_policy=RetryPolicy(
                max_attempts=2, backoff_base_seconds=3600, backoff_cap_seconds=3600
            ),
        )
        await set_job(
            detail.id,
            state="failed",
            outcome_code="failed",
            exit_code=3,
            reason_code="nonzero_exit",
            finished_at=utc_now(),
            result_recorded_at=utc_now(),
            retry_spawn_pending=True,
            next_attempt_at=utc_now() + timedelta(hours=1),
        )
        report = await _spawn_scan()
        assert report.spawned == 0
        assert len(await _chain_children(detail.id)) == 1
    finally:
        await _cleanup_committed(fixture.owner_id)

    fixture = committed_queued_job
    future = utc_now() + timedelta(hours=1)
    await set_job(
        fixture.job_id,
        created_at=utc_now().replace(year=2015),
        next_attempt_at=future,
    )
    driver = make_driver()
    sent = []
    async with AsyncSession(test_engine) as db:
        await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=5)
    job = await load_job(fixture.job_id)
    assert job.state == "queued"
    assert str(fixture.job_id) not in sent

    await set_job(fixture.job_id, next_attempt_at=utc_now() - timedelta(seconds=1))
    async with AsyncSession(test_engine) as db:
        await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=5)
    job = await load_job(fixture.job_id)
    assert job.state == "starting"
    assert str(fixture.job_id) in sent


# ── Per-attempt billing ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_child_gets_own_hold_and_spawn_billing_failure_exhausts(retries_enabled, monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_allow_paid_plans", True)
    monkeypatch.setattr(settings, "credits_enabled", True)
    monkeypatch.setattr(settings, "batch_jobs_retry_max_total_credits_per_root", 1000)
    fixture = await _committed_fixture(cost_per_hour=36, balance=100)
    try:
        detail = await _submit_committed(
            fixture,
            retry_policy=RetryPolicy(max_attempts=3, backoff_base_seconds=0, backoff_cap_seconds=0),
        )
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            parent_hold = await db.scalar(select(CreditHold).where(CreditHold.job_id == detail.id))
        assert parent_hold is not None and parent_hold.state == HELD and parent_hold.amount == 6

        stamped = await _stamp_terminal(
            detail.id,
            state="failed",
            outcome_code="failed",
            exit_code=3,
            reason_code="nonzero_exit",
            finished_at=utc_now(),
            result_recorded_at=utc_now(),
        )
        assert stamped is True
        # Simulate the finalizer settling the parent attempt before the spawn.
        async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
            await CreditHoldService.release(db, detail.id)

        report = await _spawn_scan()
        assert report.spawned == 1
        chain = await _chain_children(detail.id)
        child = chain[1]
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            child_hold = await db.scalar(select(CreditHold).where(CreditHold.job_id == child.id))
            assert child_hold is not None
            assert child_hold.state == HELD and child_hold.amount == 6
        # Attempt 2 fails the same way; draining the balance below one more
        # per-attempt hold exhausts the chain at spawn time.
        async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
            await CreditHoldService.release(db, child.id)
        async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
            owner = await db.get(User, fixture.owner_id)
            owner.nuke_balance = 3

        stamped = await _stamp_terminal(
            child.id,
            state="failed",
            outcome_code="failed",
            exit_code=3,
            reason_code="nonzero_exit",
            finished_at=utc_now(),
            result_recorded_at=utc_now(),
        )
        assert stamped is True
        report = await _spawn_scan()
        assert (report.spawned, report.exhausted) == (0, 1)
        exhausted_parent = await load_job(child.id)
        assert exhausted_parent.retry_spawn_pending is False
        assert exhausted_parent.retry_exhausted_reason == "billing_unavailable"
        assert len(await _chain_children(detail.id)) == 2
    finally:
        await _cleanup_committed(fixture.owner_id)


# ── Sweeps ───────────────────────────────────────────────────────────────────


def sweep_request(revision, plan, volume, **overrides):
    payload = {
        "name": "Grid search",
        "revision_id": revision.id,
        "plan_id": plan.id,
        "volume_id": volume.id,
        "parameters": [
            ["python", "/work/run.py", "--lr", "0.1"],
            ["python", "/work/run.py", "--lr", "0.01"],
            ["python", "/work/run.py", "--lr", "0.001"],
        ],
        "max_runtime_seconds": 600,
    }
    payload.update(overrides)
    return BatchJobSweepRequest(**payload)


@pytest.mark.asyncio
async def test_sweep_is_atomic_replayable_and_cap_checked(
    db_session, test_user, retries_enabled, monkeypatch
):
    monkeypatch.setattr(settings, "batch_jobs_max_queued_per_owner", 10)
    _, revision, plan, volume = await make_resources(db_session, test_user)
    service = BatchJobService(db_session)

    # One invalid member refuses the whole group: no group, no children.
    bad = sweep_request(
        revision,
        plan,
        volume,
        parameters=[["python", "ok.py"], ["python", "bad\x00arg"]],
    )
    with pytest.raises(JobError) as raised:
        await service.submit_sweep(test_user, uuid.uuid4().hex, bad)
    assert raised.value.code == "invalid_request"
    groups = await db_session.scalar(select(func.count()).select_from(BatchJobGroup))
    jobs = await db_session.scalar(
        select(func.count()).select_from(BatchJob).where(BatchJob.user_id == test_user.id)
    )
    assert groups == 0 and jobs == 0

    group = await service.submit_sweep(
        test_user, "sweep-key-1", sweep_request(revision, plan, volume)
    )
    assert group.replayed is False
    assert group.total == 3
    assert group.status == "active"
    assert [child.name for child in group.children] == [
        "Grid search (1/3)",
        "Grid search (2/3)",
        "Grid search (3/3)",
    ]
    assert all(child.group_id == group.id for child in group.children)
    assert all(child.state == "queued" for child in group.children)

    replay = await service.submit_sweep(
        test_user, "sweep-key-1", sweep_request(revision, plan, volume)
    )
    assert replay.id == group.id and replay.replayed is True
    jobs = await db_session.scalar(
        select(func.count()).select_from(BatchJob).where(BatchJob.user_id == test_user.id)
    )
    assert jobs == 3

    conflict = sweep_request(revision, plan, volume, parameters=[["python", "/work/other.py"]])
    with pytest.raises(JobError) as raised:
        await service.submit_sweep(test_user, "sweep-key-1", conflict)
    assert raised.value.code == "idempotency_conflict"

    # Conservative queued-cap accounting: this owner already holds three
    # queued members, so a further three cannot fit a cap of five.
    monkeypatch.setattr(settings, "batch_jobs_max_queued_per_owner", 5)
    with pytest.raises(JobError) as raised:
        await service.submit_sweep(test_user, "sweep-key-2", sweep_request(revision, plan, volume))
    assert raised.value.code == "queue_full"
    assert raised.value.status_code == 409
    groups = await db_session.scalar(select(func.count()).select_from(BatchJobGroup))
    assert groups == 1


@pytest.mark.asyncio
async def test_sweep_member_count_bound(db_session, test_user, retries_enabled, monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_sweep_max_children", 2)
    _, revision, plan, volume = await make_resources(db_session, test_user)
    with pytest.raises(JobError) as raised:
        await BatchJobService(db_session).submit_sweep(
            test_user, uuid.uuid4().hex, sweep_request(revision, plan, volume)
        )
    assert raised.value.code == "invalid_request"
    assert raised.value.field == "parameters"


@pytest.mark.asyncio
async def test_group_cancel_mixed_member_outcomes(retries_enabled, monkeypatch):
    monkeypatch.setattr(settings, "batch_jobs_max_queued_per_owner", 10)
    fixture = await _committed_fixture()
    try:
        request = sweep_request(
            SimpleNamespace(id=fixture.revision_id),
            SimpleNamespace(id=fixture.plan_id),
            SimpleNamespace(id=fixture.volume_id),
        )
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            owner = await db.get(User, fixture.owner_id)
            service = BatchJobService(db)
            group = await service.submit_sweep(owner, uuid.uuid4().hex, request)
        queued_id, running_id, done_id = [child.id for child in group.children]
        await set_job(running_id, state="running")
        await set_job(
            done_id,
            state="succeeded",
            outcome_code="succeeded",
            finished_at=utc_now(),
            result_recorded_at=utc_now(),
        )

        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            owner = await db.get(User, fixture.owner_id)
            response = await BatchJobService(db).cancel_group(owner, group.id)

        assert (response.success_count, response.failure_count) == (3, 0)
        outcomes = {item.job_id: item.outcome for item in response.results}
        assert outcomes[queued_id] == "cancelled"
        assert outcomes[running_id] == "cancellation_requested"
        assert outcomes[done_id] == "already_terminal"
        assert response.group.status == "active"  # the cancelling member is still active
        assert (await load_job(queued_id)).state == "cancelled"
        assert (await load_job(running_id)).state == "cancelling"
    finally:
        await _cleanup_committed(fixture.owner_id)


@pytest.mark.asyncio
async def test_sweep_children_queue_sequentially_on_one_volume(
    committed_queued_job, retries_enabled, monkeypatch
):
    # Lift the per-owner active cap so the exclusive volume guard (not the
    # active cap) is what keeps the second member queued.
    monkeypatch.setattr(settings, "batch_jobs_max_active_per_owner", 5)
    fixture = committed_queued_job
    await set_job(
        fixture.job_id,
        state="cancelled",
        outcome_code="cancelled",
        finished_at=utc_now(),
        result_recorded_at=utc_now(),
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as db:
        owner = await db.get(User, fixture.owner_id)
        group = await BatchJobService(db).submit_sweep(
            owner,
            uuid.uuid4().hex,
            BatchJobSweepRequest(
                name="Sequential sweep",
                revision_id=fixture.revision_id,
                plan_id=fixture.plan_id,
                volume_id=fixture.volume_id,
                parameters=[["python", "a.py"], ["python", "b.py"]],
                max_runtime_seconds=600,
            ),
        )
    first_id, second_id = [child.id for child in group.children]

    driver = make_driver()
    sent = []
    async with AsyncSession(test_engine) as db:
        report = await BatchJobDispatchService(db, driver, enqueue=sent.append).dispatch(limit=5)

    assert report.admitted == 1
    assert (await load_job(first_id)).state == "starting"
    second = await load_job(second_id)
    assert second.state == "queued"
    assert second.reason_code == "volume_busy"


# ── Classification / policy / stamp guards (pure) ──────────────────────────────


@pytest.mark.parametrize(
    ("outcome", "exit_code", "reason", "expected"),
    [
        (None, 3, "oom_killed", True),
        (None, 3, "nonzero_exit", True),
        (None, 3, None, True),
        (None, 3, "some_other_reason", False),
        (None, 0, None, False),
        (None, None, None, False),
    ],
)
def test_retryable_outcome_none_outcome_reason_gate(outcome, exit_code, reason, expected):
    assert is_retryable_outcome("failed", outcome, exit_code, reason) is expected


def test_normalize_retry_policy_rejects_bad_types_and_bounds(monkeypatch):
    for raw in (
        {"max_attempts": True},
        {"max_attempts": 2.5},
        {"max_attempts": 0},
        {"max_attempts": 6},
        {"max_attempts": 2, "backoff_base_seconds": -1},
        {"max_attempts": 2, "backoff_cap_seconds": -1},
        {"max_attempts": 2, "backoff_base_seconds": 86401, "backoff_cap_seconds": 86401},
    ):
        with pytest.raises(ValueError, match="invalid_retry_policy"):
            normalize_retry_policy(raw)
    # Missing max_attempts in a present policy defaults to the no-retry 1.
    assert (
        normalize_retry_policy({"backoff_base_seconds": 0, "backoff_cap_seconds": 0})[
            "max_attempts"
        ]
        == 1
    )
    # Object-style policy (attribute access) normalizes the same way.
    policy = normalize_retry_policy(
        SimpleNamespace(max_attempts=2, backoff_base_seconds=5, backoff_cap_seconds=9)
    )
    assert policy == {"max_attempts": 2, "backoff_base_seconds": 5, "backoff_cap_seconds": 9}
    # Configured caps bind below the hard caps.
    monkeypatch.setattr(settings, "batch_jobs_retry_max_backoff_seconds", 60)
    with pytest.raises(ValueError, match="invalid_retry_policy"):
        normalize_retry_policy(
            {"max_attempts": 2, "backoff_base_seconds": 61, "backoff_cap_seconds": 61}
        )


def test_maybe_stamp_retry_intent_guards():
    now = utc_now()
    base = {
        "retry_spawn_pending": False,
        "retry_spawned_child_id": None,
        "retry_policy": dict(ZERO_BACKOFF),
        "attempt_number": 1,
        "state": "failed",
        "outcome_code": "failed",
        "exit_code": 3,
        "reason_code": "nonzero_exit",
    }

    def variant(**overrides):
        return SimpleNamespace(**{**base, **overrides})

    assert maybe_stamp_retry_intent(variant(retry_spawn_pending=True), now) is False
    assert maybe_stamp_retry_intent(variant(retry_spawned_child_id=uuid.uuid4()), now) is False
    assert maybe_stamp_retry_intent(variant(retry_policy={"max_attempts": 99}), now) is False
    assert maybe_stamp_retry_intent(variant(attempt_number=3), now) is False
    stamped = SimpleNamespace(**base)
    assert maybe_stamp_retry_intent(stamped, now) is True
    assert stamped.retry_spawn_pending is True
    assert stamped.next_attempt_at == now  # ZERO_BACKOFF policy


def test_derived_child_key_hash_and_report_dict():
    from app.services.batch_job_retry_service import (
        SpawnReport,
        derived_child_key_hash,
    )

    parent = SimpleNamespace(
        idempotency_key_hash="a" * 64, request_fingerprint="b" * 64, attempt_number=2
    )
    assert derived_child_idempotency_key(parent) != derived_child_idempotency_key(
        SimpleNamespace(
            idempotency_key_hash="a" * 64, request_fingerprint="b" * 64, attempt_number=1
        )
    )
    assert derived_child_key_hash(parent) == derived_child_key_hash(parent)
    assert len(derived_child_key_hash(parent)) == 64
    report = SpawnReport(scanned=3, spawned=1, replayed=1, exhausted=0, deferred=1, errors=0)
    assert report.as_dict() == {
        "scanned": 3,
        "spawned": 1,
        "replayed": 1,
        "exhausted": 0,
        "deferred": 1,
        "errors": 0,
    }


# ── Spawn service outcomes ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_spawn_retry_missing_parent(db_session):
    result = await BatchJobRetryService(db_session).spawn_retry(uuid.uuid4())
    assert result.outcome == "missing"
    assert result.child_id is None


@pytest.mark.asyncio
async def test_spawn_retry_requires_clean_session(db_session, test_user):
    from app.models.volume import Volume

    db_session.add(Volume(name=f"dirty-{uuid.uuid4().hex[:8]}", owner_id=test_user.id))
    with pytest.raises(RuntimeError, match="clean session"):
        await BatchJobRetryService(db_session).spawn_retry(uuid.uuid4())


@pytest.mark.asyncio
async def test_clear_and_mark_exhausted_missing_parent_are_noops(db_session):
    service = BatchJobRetryService(db_session)
    await service._clear_intent(uuid.uuid4(), uuid.uuid4())
    await service._mark_exhausted(uuid.uuid4(), "whatever")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_limit", [0, 501, True, 1.5, "10"])
async def test_spawn_due_retries_rejects_bad_limit(db_session, bad_limit):
    with pytest.raises(ValueError, match="between 1 and 500"):
        await BatchJobRetryService(db_session).spawn_due_retries(limit=bad_limit)


@pytest.mark.asyncio
async def test_spawn_retry_not_due_then_replayed(retries_enabled):
    fixture = await _committed_fixture()
    try:
        parent = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        assert await _stamp_terminal(
            parent.id,
            state="failed",
            outcome_code="failed",
            exit_code=3,
            reason_code="nonzero_exit",
        )
        await set_job(parent.id, next_attempt_at=utc_now() + timedelta(hours=1))
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            early = await BatchJobRetryService(db).spawn_retry(parent.id)
        assert early.outcome == "not_due"

        await set_job(parent.id, next_attempt_at=utc_now() - timedelta(seconds=1))
        report = await _spawn_scan()
        assert report.spawned == 1
        spawned_parent = await load_job(parent.id)
        assert spawned_parent.retry_spawned_child_id is not None

        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            again = await BatchJobRetryService(db).spawn_retry(parent.id)
        assert again.outcome == "replayed"
        assert again.child_id == spawned_parent.retry_spawned_child_id
        assert again.replayed is True
    finally:
        await _cleanup_committed(fixture.owner_id)


@pytest.mark.asyncio
async def test_spawn_retry_deferred_on_capacity_and_exhausted_on_billing(
    retries_enabled, monkeypatch
):
    from unittest.mock import AsyncMock

    fixture = await _committed_fixture()
    try:
        first = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        second = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        for parent in (first, second):
            assert await _stamp_terminal(
                parent.id,
                state="failed",
                outcome_code="failed",
                exit_code=3,
                reason_code="nonzero_exit",
            )
        monkeypatch.setattr(
            BatchJobService,
            "submit",
            AsyncMock(
                side_effect=[
                    JobError("job_limit_reached", 409),
                    JobError("insufficient_credits", 402),
                ]
            ),
        )
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            service = BatchJobRetryService(db)
            deferred = await service.spawn_retry(first.id)
            exhausted = await service.spawn_retry(second.id)
        assert deferred.outcome == "deferred"
        assert exhausted.outcome == "exhausted"
        first_row = await load_job(first.id)
        assert first_row.retry_spawn_pending is True  # intent kept for a later scan
        assert first_row.retry_exhausted_reason is None
        second_row = await load_job(second.id)
        assert second_row.retry_spawn_pending is False
        assert second_row.retry_exhausted_reason == "billing_unavailable"
    finally:
        await _cleanup_committed(fixture.owner_id)


@pytest.mark.asyncio
async def test_spawn_retry_owner_inactive_exhausts(retries_enabled):
    fixture = await _committed_fixture()
    try:
        parent = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        assert await _stamp_terminal(
            parent.id,
            state="failed",
            outcome_code="failed",
            exit_code=3,
            reason_code="nonzero_exit",
        )
        async with AsyncSession(test_engine, expire_on_commit=False) as db, db.begin():
            owner = await db.get(User, fixture.owner_id)
            owner.is_active = False
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            result = await BatchJobRetryService(db).spawn_retry(parent.id)
        assert result.outcome == "exhausted"
        row = await load_job(parent.id)
        assert row.retry_exhausted_reason == "permission_revoked"
        assert row.retry_spawn_pending is False
    finally:
        await _cleanup_committed(fixture.owner_id)


@pytest.mark.asyncio
async def test_spawn_retry_invalid_policy_and_attempt_cap_exhaust(retries_enabled):
    fixture = await _committed_fixture()
    try:
        bad_policy = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        capped = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        await set_job(
            bad_policy.id,
            retry_policy={"max_attempts": 99, "backoff_base_seconds": 0, "backoff_cap_seconds": 0},
            retry_spawn_pending=True,
            next_attempt_at=utc_now() - timedelta(seconds=1),
        )
        await set_job(
            capped.id,
            attempt_number=3,
            retry_spawn_pending=True,
            next_attempt_at=utc_now() - timedelta(seconds=1),
        )
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            service = BatchJobRetryService(db)
            invalid = await service.spawn_retry(bad_policy.id)
            capped_result = await service.spawn_retry(capped.id)
        assert invalid.outcome == "exhausted"
        assert (await load_job(bad_policy.id)).retry_exhausted_reason == "invalid_retry_policy"
        assert capped_result.outcome == "exhausted"
        assert (await load_job(capped.id)).retry_exhausted_reason == "max_attempts_exceeded"
    finally:
        await _cleanup_committed(fixture.owner_id)


@pytest.mark.asyncio
async def test_spawn_due_scan_survives_bad_intent_and_counts(retries_enabled, monkeypatch):
    fixture = await _committed_fixture()
    try:
        bad = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        good = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        for parent in (bad, good):
            assert await _stamp_terminal(
                parent.id,
                state="failed",
                outcome_code="failed",
                exit_code=3,
                reason_code="nonzero_exit",
            )
        original_spawn = BatchJobRetryService.spawn_retry

        async def flaky_spawn(self, parent_id):
            if parent_id == bad.id:
                raise RuntimeError("spawn exploded")
            return await original_spawn(self, parent_id)

        monkeypatch.setattr(BatchJobRetryService, "spawn_retry", flaky_spawn)
        report = await _spawn_scan()
        assert report.errors == 1
        assert report.spawned == 1
        assert (await load_job(good.id)).retry_spawned_child_id is not None
        assert (await load_job(bad.id)).retry_spawn_pending is True  # untouched for next scan
    finally:
        await _cleanup_committed(fixture.owner_id)


@pytest.mark.asyncio
async def test_spawn_due_scan_counts_replayed_intents(retries_enabled):
    fixture = await _committed_fixture()
    try:
        parent = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        assert await _stamp_terminal(
            parent.id,
            state="failed",
            outcome_code="failed",
            exit_code=3,
            reason_code="nonzero_exit",
        )
        assert (await _spawn_scan()).spawned == 1
        # Re-arm the intent on an already-spawned parent: the scan must count
        # it as replayed instead of creating a second child.
        await set_job(parent.id, retry_spawn_pending=True, next_attempt_at=None)
        report = await _spawn_scan()
        assert report.replayed == 1
        assert report.spawned == 0
        children = await _chain_children(parent.id)
        assert len(children) == 2  # parent + one child only
    finally:
        await _cleanup_committed(fixture.owner_id)


@pytest.mark.asyncio
async def test_spawn_with_malformed_frozen_inputs_spawns_without_inputs(retries_enabled):
    fixture = await _committed_fixture()
    try:
        parent = await _submit_committed(fixture, retry_policy=dict(ZERO_BACKOFF))
        await set_job(
            parent.id,
            state="failed",
            outcome_code="failed",
            exit_code=3,
            reason_code="nonzero_exit",
            input_volumes=[{"volume_id": "not-a-uuid", "mount_path": "inputs/x"}],
            retry_spawn_pending=True,
            next_attempt_at=utc_now() - timedelta(seconds=1),
        )
        async with AsyncSession(test_engine, expire_on_commit=False) as db:
            result = await BatchJobRetryService(db).spawn_retry(parent.id)
        assert result.outcome == "spawned"
        child = await load_job(result.child_id)
        assert child.parent_id == parent.id
        assert not child.input_volumes
    finally:
        await _cleanup_committed(fixture.owner_id)
