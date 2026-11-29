# Batch Jobs

Single-run batch jobs execute one noninteractive command in an approved
environment using an existing plan, one owned private volume, and the same
CPU/memory/disk reservations as server launches. A job is not an interactive
server: it has no public route, no network, no shell parsing, no restart policy,
and no scoped secret injection.

## Surfaces and permissions

| Surface | Route | Requirement |
|---|---|---|
| Owner capabilities | `GET /api/jobs/capabilities` | JWT + `jobs:read_own` |
| Eligible revisions | `GET /api/jobs/eligible-revisions` | JWT + `jobs:read_own` |
| Submit | `POST /api/jobs` | JWT + `jobs:write_own`, submission enabled, cohort match, `Idempotency-Key` |
| List/detail/logs | `GET /api/jobs`, `GET /api/jobs/{id}`, `GET /api/jobs/{id}/logs` | JWT + `jobs:read_own` |
| Cancel | `POST /api/jobs/{id}/cancel` | JWT + `jobs:write_own` |
| Admin visibility | `GET /api/admin/jobs`, `GET /api/admin/jobs/{id}` | JWT + `ADMIN_ACCESS` + any of `jobs:read_all`, `jobs:access_others`, `operations:read_all` |
| Safe admin cancel | `POST /api/admin/jobs/{id}/cancel` | JWT + `ADMIN_ACCESS` + (`jobs:write_all` or `operations:manage_all`) + bounded reason |
| Proof-only reconcile | `POST /api/admin/jobs/{id}/reconcile` | JWT + `ADMIN_ACCESS` + (`jobs:write_all` or `operations:manage_all`) + bounded reason |

Owner routes are JWT-only; API-token authentication is not accepted. Foreign and
unknown job IDs both return `job_not_found` (404). Disabling submission does not
disable reads, logs, or cancellation.

Jobs mirror the server cross-owner model: `jobs:read_all` grants sanitized
cross-owner visibility, `jobs:write_all` grants cross-owner cancel/reconcile and
implies own-write plus read-all/read-own, and `jobs:access_others` also implies
read-all/read-own. Admin defaults grant read-all and write-all to `admin` and
`moderator`; `support` gets read-all plus own-write; `super_admin` retains `*`.
The admin surface still requires `ADMIN_ACCESS`, so a custom role needs both the
grants and dashboard access. Operations read/manage remain compatibility
fallbacks for roles created before the Jobs grants existed.

Submission is disabled by default. `BATCH_JOBS_ALLOWED_USER_IDS` is an optional
comma-separated pilot cohort; when empty, the `jobs:write_own` grant defines
eligibility. A nonempty cohort narrows submission and admission eligibility.
Admission re-reads the current permission grant and cohort; cancellation
requires current write permission but remains available to an owner outside the
cohort, so removing access does not erase existing history.

## Journal

`batch_jobs` stores the durable owner intent and execution journal. Key groups:

- Request identity: owner, idempotency-key hash, canonical request fingerprint.
- Frozen selection: revision, plan, volume, literal `argv`, maximum runtime.
- Public state: `queued`, `starting`, `running`, `cancelling`,
  `recovery_required`, `succeeded`, `failed`, `cancelled`, `timed_out`,
  `expired`; plus a sanitized `reason_code`.
- Checkpoints: queue expiry, reservation, create request, start request, start
  observation, runtime deadline, stop request, finish.
- Immutable submission snapshots for the approved revision, plan values, and
  volume display identity.
- Reservation and exclusion: `reservation_active`, reserved CPU/memory/disk,
  volume operation ID and fencing token.
- Runtime identity, fenced executor and heartbeat, terminal result, cleanup
  state, log metadata, and billing journal (`billing_mode`, `authorized_credits`,
  `billing_rate_per_hour`, `billing_state`, `charged_credits`,
  `billing_transaction_id`).

`batch_job_logs` keeps one bounded payload row per job with encoding, truncation,
size, capture time, and expiry. `job_writer` is an exclusive
`volume_operations.kind`; a partial unique index allows one active backup,
restore, or job-writer guard per volume. Expired log payloads are physically
removed by a bounded scheduled purge; the terminal result and log metadata stay
intact.

`credit_holds` stores one authorization per paid job: owner and job references,
held amount, lifecycle state (`held`/`settled`/`released`), captured charge,
unpaid remainder, the single `batch_job_usage` transaction when the charge is
positive, and creation/settlement times. A unique job index prevents duplicate
authorizations; `(user_id, state)` serves spendable-balance sums.

The migrations are `b7d4e1c9a2f5` (tables/indexes), `e2c7a9f4d6b1`
(reservation columns and `job_writer` exclusion), `f1a2b3c4d5e6` (billing
journal and `credit_holds`), and `a3b8c1d4e5f6` (plan availability flags). The
current Alembic head is `a3b8c1d4e5f6`. See
[DATA-MODEL.md](DATA-MODEL.md) for field-level detail.

## Lifecycle

```
queued ──admit──> starting ──observed running──> running ──exit──> succeeded
   │                 │                            │              failed
   │                 ├──cancel────────────────────┤              cancelled
   │                 │                            └──deadline──> timed_out
   ├──expire/cancel─> expired/cancelled
   └─────────────── starting/running ──unverifiable──> recovery_required
```

- `queued` waits for an eligible revision, plan, volume, owner/fleet slot, and
  shared capacity. Queue age is bounded by `BATCH_JOBS_QUEUE_TTL_SECONDS`.
- `starting` owns a committed reservation and the exclusive volume guard while
  the runtime is prepared and created.
- `running` begins when the start is observed; the deadline is calculated from
  the observed start, not from submission.
- `cancelling` records a stop request. Resources stay reserved until termination
  and a proof-backed terminal result.
- `recovery_required` means the runtime outcome cannot be verified. It retains
  its reservation and volume guard and is never released by elapsed time.
- `succeeded` and `failed` come from observed exit evidence. `cancelled` and
  `timed_out` are applied only after a stop is confirmed; a natural exit that
  finished before the stop request or deadline is preserved instead.

## Submission and idempotency

Submission validates a bounded name, literal argument vector, and maximum
runtime. It requires an approved, non-revoked environment revision the actor can
use, an active CPU-only plan marked `allow_batch_jobs` that the actor can use,
and an owned active private volume. Plans with GPUs are rejected. A nonzero
hourly cost is accepted only when `BATCH_JOBS_ALLOW_PAID_PLANS=true`.

Admins create job plans in Admin → Plans with the **Batch jobs** availability
checkbox. The same hourly cost applies to servers and jobs; a job-only plan
unchecks **Servers** and is hidden from server deployment. The plan update guard
refuses to disable server availability while servers still use that plan.
Existing CPU plans are backfilled as job-enabled by migration `a3b8c1d4e5f6`;
GPU plans and new API-created plans opt in explicitly.

The owner dialog makes the frozen choices searchable. Environment revisions,
CPU plans, and owned private volumes use a searchable picker; the volume picker
links to `/volumes` and can refresh its list. All active CPU plans marked
`allow_batch_jobs` are shown, but nonzero-cost plans stay disabled with an
inline explanation while paid batch jobs are off, so the list is not silently
narrowed to zero-cost plans.

Maximum runtime accepts seconds, minutes, or hours and is converted to whole
seconds before submission; the backend still enforces the 60-second minimum and
the configured maximum.

`Idempotency-Key` is mandatory (1–128 visible ASCII characters). The unique
owner/key-hash index plus the canonical request fingerprint make retries safe:
the same payload returns the original job with `replayed=true` and HTTP 200; a
different payload with the same key returns 409. A new submission returns 202.
The authoritative owner queue/active limit and the job insert share the admission
lock, so concurrent paid or zero-cost submissions cannot both claim the last
slot; a same-key replay is rechecked before a queue-full rejection.

Billing is frozen from the plan snapshot at submission. A zero-cost plan creates
no hold. A paid plan creates one `credit_holds` row for
`ceil(rate × max_runtime_seconds / 3600)` credits (minimum 1) in the same
transaction as the job, after taking the shared admission lock and locking the
user row. Insufficient spendable balance returns 402 `insufficient_credits` and
creates neither row. The capabilities response reports `billing_mode=paid` only
when the paid flag is on and always reports `secrets_enabled=false`.

## Admission

Dispatch selects queued jobs through a durable rotating cursor under the shared
admission lock. Selection is advisory; admission re-reads the row.

Before taking the admission lock, admission proves the exact approved artifact
from the frozen snapshot and immutable revision metadata. Registry-verified
revisions must resolve to the approved platform digest and matching local
identity; local-only revisions must match the recorded local image ID and
platform. The same proof applies to an approved toolchain image. A missing
artifact fails the queued job without reserving anything. A `preload_only`
registry policy never pulls during this step.

Also outside the lock, admission proves the exact selected volume: its declared
cap and known usage fit the plan's disk allocation, and — when
`BATCH_JOBS_REQUIRE_STORAGE_ENFORCEMENT=true` — the volume's `_data` path has a
positive XFS project hard limit on the expected backing filesystem with project
inheritance. Native quota queries never run under the admission lock. A capacity
overflow fails `quota_exceeded`; missing or unprovable required enforcement
leaves the job queued. Volume creation/update applies quota before committing the
capacity row.

Under the admission lock, admission rechecks:

- job state, queue expiry, owner activity, current `jobs:write_own`, and cohort;
- current revision approval, revocation, template activity, and identity match;
- plan activity, actor access, CPU-only shape, unchanged plan snapshot, and the
  paid flag when the frozen cost is nonzero;
- for a paid plan, one `held` authorization whose amount matches
  `authorized_credits` and a freshly locked user balance that still covers it;
- owned private active volume and availability;
- selected-volume identity, declared cap, known usage and enforcement policy
  still match the pre-lock proof; otherwise the job remains queued;
- per-owner active cap and the optional fleet cap (submission separately bounds
  the queued count under the same admission lock);
- shared allocatable CPU, memory, and disk pools;
- user quota, including the plan's per-user slot count.

Capacity or a busy volume leaves the job queued with a wait reason. Policy,
quota, billing, or artifact failures finish the queued job without creating a
runtime and release any hold. Successful admission acquires one `job_writer`
guard, writes the reservation and runtime identity, and commits `starting`
exactly once before any runtime I/O. Active jobs count in `QuotaService` and
`ResourcePoolService` accounting.

## Billing and credits

Zero-cost plans never create a hold and keep `billing_state="none"`. Paid plans
freeze `billing_rate_per_hour` and `authorized_credits` on the job and create one
`held` row in `credit_holds` at submission. Every debit path — interactive
launch, restart/resume, periodic server billing, stop reconciliation, and admin
deductions — uses spendable balance (total balance minus active held amounts),
so an interactive action cannot consume credits reserved for a queued or running
job.

Queued cancellation, queue expiry, admission rejection, and pre-start failure
release the hold at zero charge. A proof-backed terminal result settles one
bounded observed interval:

- A proved pre-start outcome charges zero. A positively observed start charges
  at least one credit even when the run lasted under one second.
- Duration uses exact timestamps, not truncated whole seconds, and is clamped to
  `[0, max_runtime_seconds]`; reconciliation lag cannot inflate the bill.
- `charge = min(authorized, max(1, ceil(rate × seconds / 3600)))` for a started
  paid job. The unused authorization is refunded.
- A started job with missing, invalid or reverse-ordered timestamps raises
  `settlement_evidence_untrusted` before any write. The fenced terminal
  transaction rolls back and the reservation, guard and hold stay protected for
  recovery; evidence is never coerced to zero.
- A charge may consume only the balance not reserved by other active holds. The
  captured charge is clamped to that spendable amount and any remainder is
  stored as unpaid debt without raising.
- A positive charge writes exactly one `batch_job_usage` transaction carrying
  job, rate, authorization, observed seconds, refund and unpaid metadata. A zero
  charge writes none.

`recovery_required` retains the hold until the proof-only finalizer settles or
releases it. Owner job responses expose only mode, charged, authorized, rate,
state, and unpaid; admin job rows stay sanitized and expose no hold ids or
transaction internals.

## Runtime profile

`run_batch_job` runs in `celery-worker` under the shared operation runner. The
lane claims preparation before touching the volume or toolchain, revalidates the
claim before create, and records the deterministic container identity before
claiming start. A duplicate delivery or monitor only inspects the recorded
identity; it never issues a second create or start.

Preparation:

1. Resolve the already-proved image from the admitted runtime identity. Never
   re-resolve a mutable tag.
2. Prepare the immutable toolchain cache read-only when the revision has one.
3. Run a bounded root prep container from the approved job image to fix
   ownership of the single `/work` volume, then remove it. The prep container has
   no network, no capabilities, no user-controlled arguments, and a timeout.
4. Build the sanitized environment from approved template variables, dropping
   platform auth/database/Redis/Celery/SMTP keys and fixed runtime keys, then add
   only job identity and CPU-count values.

The job container is created and then started under separate checkpoints. It
uses:

- fixed UID/GID `65532:65532`, a read-only rootfs, `CapDrop=ALL`,
  `no-new-privileges`, no network, no published ports, no restart policy;
- bounded CPU, memory, pids, `/tmp`, `/home`, and Docker log rotation;
- a literal entrypoint/argument vector with no shell parsing, plus a timeout
  wrapper for the requested maximum runtime;
- exactly one read-write private volume at `/work`, plus optional read-only
  toolchain mounts;
- deterministic name `nukelab-job-<job uuid>` and managed job/fence/workload
  labels.

Observed identity is validated against the job label, fence, workload, expected
image, and name before any stop, start adoption, or finalization.

## Monitoring and finalization

`monitor_batch_jobs` scans bounded active rows, oldest heartbeat first. It
inspects the recorded runtime and the deterministic name; an ambiguous identity
requires recovery. It may start a created container that has no start
checkpoint, but never creates another runtime after a create checkpoint. A
batch-job heartbeat may adopt the task executor's fenced claim at dispatch
handoff; launch, backup, and restore heartbeats refresh only their own claim.

Finalization is one fenced transaction owned by
`BatchJobAdmissionService.release_terminal()`: it writes the terminal
state/outcome/exit code and observed runtime identity, stores the bounded log
payload, settles the credit hold from the observed runtime, and releases the
volume guard. Every production lane calls it through
`BatchJobFinalizer.finalize(..., proof=JobReleaseProof)`; the finalizer re-checks
the freshly locked row for fence, reservation, state, executor claim, container
identity, create/start checkpoints, helper absence, and observation age before
mutating. A stale, mismatched, or ambiguous proof retains the reservation,
volume guard, and hold and moves the row to `recovery_required`. When the same
live fenced executor observes that no runtime exists after a pre-create cancel,
a definitive start failure, or a confirmed stop, it may witness its own
absence; the finalizer accepts that witness only while the process still owns
the row's executor claim, so a handoff or restart invalidates it.
Repeated terminal release is idempotent and never rewrites the recorded result.
An OOM kill is recorded as failed and a nonzero exit as `nonzero_exit`; deadline
expiry requires the daemon's actual finish timestamp plus a positively applied
stop, so a natural early exit with code 124/137 stays a nonzero result. Missing
exit evidence is `runtime_unverifiable`.

A created-but-unstarted object is resolved by exact identity and fence: the
runtime records the object, deletes it without force, re-proves absence, and
journals a zero-usage cancel or start failure. Absence is accepted only when a
recorded create claim is older than `BATCH_JOBS_STOP_TIMEOUT_SECONDS` and the
executor claim is resolved; otherwise recovery is retained.

Container cleanup is separate from the result. `cleanup_state` starts `pending`;
the finalizer attempts deletion, records attempts, and leaves a retained
container for a bounded retry. A cleanup failure never changes the execution
outcome. Cleanup also verifies job labels before deleting a name match.

`reconcile_batch_jobs` inspects stale starting/running/cancelling rows and
retries bounded cleanup. A stale heartbeat is an inspection trigger, not
termination proof; there is no TTL takeover. A retained pre-start job is
re-evaluated when the worker container is absent, stopped, restarted, or
replaced on the same incarnation; cancellation or an aged create claim then
settles zero usage. A job with an observed start remains retained. A persistent
`batch_jobs_recovery_scan_cursor` rotates
the stale page and state-anchored retry eligibility so unresolved rows cannot
occupy every tick. The scan also persists bounded, identifier-free freshness
state in `system_settings` (`batch_jobs_recovery_scan_state`). Worker startup
refuses journal work when `batch_jobs` lacks `executor_id`, `heartbeat_at`,
`state`, or `fencing_token`.

Celery Beat schedules `dispatch_batch_jobs`, `monitor_batch_jobs`,
`reconcile_batch_jobs`, and the bounded `purge_batch_job_logs` using the
`BATCH_JOBS_*_INTERVAL_SECONDS` settings. Metrics expose queued, active,
recovery-required, and cleanup-pending job gauges.

Executed or otherwise ambiguous `recovery_required` rows are settled through
the proof-only admin reconcile route; a retained pre-start row may first settle
automatically once worker-container replacement is proved. The route reruns a
read-only classifier and then invokes the same proof-bearing fenced finalizer. The classifier accepts an exited runtime
with its recorded identity and exit evidence, or an absent runtime behind a
recorded create/start checkpoint when the executor claim is resolved. Running,
unrecorded, mismatched, or otherwise ambiguous evidence returns 409
`proof_insufficient` and changes nothing. A non-`recovery_required` active row
returns 409 `job_not_reconcilable`; an already-terminal row is an idempotent
200. The route audits an `attempt` before mutation and the truthful
`applied`/`no_change`/`already_terminal` outcome after; audit availability is
required before an applied transition, while a post-mutation audit failure is
best-effort so a durable result is not reported as a server error.

## Interruption drill

`scripts/ci/jobs-drill.sh` is the opt-in disposable-stack gate for crash
behavior. Its default `--scenario running` keeps the worker/broker interruption
after the job reaches `running`. The other selectable checkpoints are:

- `reserved`: admission committed, no create checkpoint yet. The drill holds
  the production admission advisory lock only on the disposable stack while the
  worker is stopped, starts the worker, confirms a waiting runtime, and stops
  the worker at the recorded checkpoint. Cancellation then either settles a
  proved zero-usage terminal result or retains `recovery_required`; the drill
  records that state without calling a production release path.
- `prepared`: the create claim is recorded, preparation is complete, and no
  main container exists. It asserts zero create/start events and one job row.
- `created`: the main container exists but its start checkpoint has not
  committed. It asserts one create event, zero start events, and, when the
  monitor can prove the exact unstarted object, a zero-usage terminal result
  with exact-object cleanup. Otherwise it records retained recovery.
- `start_requested`: the start request and container start are observed before
  the worker is interrupted. It asserts one start and one proof-backed terminal
  result without a duplicate runtime.
- `post_execution`: a short job runs without the monitor, is observed to exit,
  and the worker is then interrupted before the terminal transaction. The
  natural result is preserved; a timeout is a failure.
- `before_admission`: the job is submitted with the worker stopped, Redis is
  restarted, and service is restored. The durable queued row must later run and
  finalize exactly once.

`--billing paid` runs the seeded paid plan through the running interruption and
asserts one settled `credit_holds` row, a charge between one and the authorized
amount, one `batch_job_usage` ledger entry, a refund equal to authorized minus
charged, and no negative balance or unexpected negative credit transaction. It
requires `BATCH_JOBS_ALLOW_PAID_PLANS=true` on the disposable stack.
`--scenario all` runs the checkpoint sequence in one invocation and writes one
JSON evidence file per scenario; `.github/workflows/jobs-drill.yml` uploads
that directory and enables paid plans. The gate uses only PostgreSQL, the API
and Docker (including container events); production code has no drill pause
hook. A retained `recovery_required` result is recorded as evidence and then
removed with only the drill's own disposable job row and volume; the drill
never calls a production force-release path.

## Logs and retention

The runtime captures at most the last 5,000 container log lines and then keeps at
most `BATCH_JOBS_LOG_TAIL_BYTES` (default 256 KiB) of the newest UTF-8 bytes.
Truncation, original byte size, encoding, capture time, and expiry are recorded.
The owner logs endpoint returns at most the configured tail and reports
`truncated` or `expired` rather than implying complete output.

The default retention is `BATCH_JOBS_LOG_RETENTION_SECONDS` (7 days). Expiry is
enforced at read time: after `log_expires_at`, the API returns `expired` with no
text. The scheduled `purge_batch_job_logs` task then deletes expired payload
rows in bounded batches (`BATCH_JOBS_LOG_PURGE_BATCH_SIZE`) every
`BATCH_JOBS_LOG_PURGE_INTERVAL_SECONDS`, sets `log_state="expired"`, and leaves
the terminal result, timestamps, billing, cleanup state, and reservation fields
untouched. Repeated runs are idempotent.

After a new terminal result commits, the owner receives one in-app notification
with the job reference, bounded name, terminal state, and a `/jobs/<id>` link.
Deduplication is per job and terminal event. Delivery is best effort: a
notification failure never changes the result, reopens the job, or releases a
reservation or volume guard.

## Admin visibility

`/admin/jobs` and `GET /api/admin/jobs` expose sanitized cross-owner state.
Rows include reason codes, bounded owner/environment/plan/volume display names,
timestamps, reservation and active volume-guard flags, heartbeat age, and
log/cleanup state. Command arguments, logs, environment values, image
references, runtime identity, volume paths, fencing tokens, and executors are
never returned. `can_reconcile` is true only for a `recovery_required` row with
manage authority. `can_cancel` is true only for a `queued`, `starting`, or
`running` row with manage authority.

Cancel is a control-plane action, not a force path. A queued job becomes
`cancelled` immediately and releases its full credit hold. A starting or
running job records `cancelling` plus a stop request; the runtime lane stops it
and the reservation, volume guard, and any remaining hold stay in place until
proof-backed termination. `recovery_required` returns 409 `job_not_cancellable`
and can only be settled through reconcile. Already-terminal and already-
cancelling rows return idempotent results. Every request requires a bounded
reason, audits `jobs.cancel`/`jobs.cancel_applied` atomically with the
transition, and sends one best-effort owner notification when the actor does
not own the job. Audit unavailability returns 500 with no state change.

Reconcile remains proof-only. The manage-gated row action opens a reason dialog
and posts to `POST /api/admin/jobs/{id}/reconcile`. It renders the server result
only after a confirmed response and never optimistically changes the row.
Proof-insufficient or non-reconcilable responses leave the row and its
protection unchanged. There is no retry, force, or manual reservation-release
endpoint.

## Access and security checks

- Owner authorization is enforced server-side on every route; foreign IDs are
  indistinguishable from missing IDs.
- Admin visibility requires admin access, a cross-owner job read grant, and a
  JWT session. Cancel and reconcile additionally require `jobs:write_all` (or
  the compatibility `operations:manage_all` grant) and a bounded audit reason;
  runtime proof remains authoritative over the reason for reconcile.
- The batch container cannot reach the network, the Docker socket, or platform
  credentials; it runs non-root with no capabilities and a read-only rootfs.
- Submission bounds argument count/bytes and runtime. The runtime bounds CPU,
  memory, pids, tmpfs, log bytes, and total execution time.
- The `job_writer` guard excludes file mutation, metadata/sharing changes,
  backup/restore, launch mount intent, and volume deletion until proved
  termination.
- Regression coverage lives in `backend/tests/security/test_job_ownership.py`,
  `test_admin_jobs_privacy.py`, `test_paid_job_holds.py`, the job
  API/service/runtime/monitor/recovery/billing/credit-hold suites,
  `tests/services/test_batch_job_volume_guard.py`, and
  `tests/container/test_batch_driver.py`. The security test mapping is in
  [PENETRATION-TEST-PLAN.md](../security/PENETRATION-TEST-PLAN.md#batch-job-controls).

## Verification status

Implemented and executed for the 2.4.0 batch-job change set (2026-11-29):

- Hosted GitHub Actions for the 2.4.0 candidate (2026-11-29): `Test Backend`
  (5,580 passed, 7 skipped, 0 failed; 95.31% coverage), `CI Gate`, frontend
  unit, mocked-browser, general browser, jobs browser, workspace browser,
  volume helper, security, and docs checks passed.
- Frontend: 258 unit tests passed; lint/format/type-check/build passed.
- Targeted mocked browser suites passed: `jobs-ui` (18),
  `guided-first-launch` (11), `admin-jobs-ui` (16), and the existing
  queue/admin-setup regressions (10).
- Real API→PostgreSQL/Redis/Celery/Docker `@jobs-runtime` scenario passed on a
  rebuilt disposable stack. Capacity queueing, exactly one hardened runtime
  (UID 65532, read-only rootfs, `CapDrop=ALL`, no network, no ports, no restart),
  `/work` output, bounded logs, nonzero exit, cancellation, owner isolation,
  post-cleanup results, and zero-cost billing were verified.
- Worker-death and Redis-broker-loss interruption drills passed: one job row,
  one create/start event, one terminal result, one released guard, zero negative
  credit transactions, and cleanup complete.
- A real paid job passed on the same stack: a 2-NUKE authorization hold was
  visible during execution, actual runtime settled at 1 NUKE, the unused 1 NUKE
  was refunded, and exactly one `batch_job_usage` ledger entry was written.
- Paid integration/concurrency/migration suites passed, including foreign-owner
  isolation, insufficient spendable balance, queued cancel/expiry, pre-start
  failure, terminal success/failure/timeout, `recovery_required` hold retention,
  and partial-balance unpaid settlement.
- Jobs-specific cross-owner authorization and safe-cancel coverage passed:
  read-all/access-others/manage grants, queued immediate cancel and hold
  release, running stop-request retention, recovery-only refusal, terminal
  idempotency, audit-failure rollback, owner notification, and sanitized
  response/audit payloads.
- Plan availability coverage passed: job-only plans are hidden from server
  deployment, server-only plans are hidden from jobs, server launch and job
  admission reject mismatched plans, and migration `a3b8c1d4e5f6` backfills
  existing CPU plans as job-enabled.
- Last-slot CPU/memory/disk and volume writer/mount/backup/restore/share/delete
  races passed, including retained `recovery_required` protection.
- Storage capability, fail-closed submission/admission, and a real XFS
  project-quota over-cap proof passed: a 64 MiB volume rejected a 128 MiB write
  with `ENOSPC` (project used 64M / hard 64M), while an 8 MiB control write on
  an identically provisioned 64 MiB volume succeeded (8M / 64M).
- The hosted checkpoint-selectable interruption drill passed every scenario:
  `running`, `reserved`, `prepared`, `created`, `start_requested`,
  `post_execution`, `before_admission`, and the paid `running` variant. The
  paid run settled 5 authorized credits, charged 1, refunded 4, wrote exactly
  one `batch_job_usage` entry, and recorded no unexpected negative transaction.
  Pre-start scenarios recorded zero starts and either a proof-backed zero-usage
  result or retained `recovery_required`; `created` recorded one create and
  zero starts; post-execution retained the natural successful result. A
  follow-up hardening drill settled `reserved` and `created` at zero usage with
  zero starts; `prepared` retained until its create claim aged past the settle
  window, then became eligible for the recovery scan.
- Local canonical gates from the same head: `./nukelabctl test all --coverage`
  (5,580 passed, 7 skipped, 0 failed; 95.24% coverage), `./nukelabctl lint all`,
  `./nukelabctl selftest`, and `docker compose config -q` passed.

Carried gaps:

- Mixed job/server load and scan timing on target storage have not been
  measured. The over-cap XFS quota gate itself passed.
- No staging pinned upgrade/rollback/off-host restore rehearsal, and no registry
  `preload_only` staging proof.
- Paid plans remain disabled by default and paid access still follows plan
  visibility. Scoped workload secrets are deferred; the pilot stays
  secrets-disabled.

## Related documents

- [OVERVIEW.md](OVERVIEW.md) for the platform request flow
- [DATA-MODEL.md](DATA-MODEL.md) for table and index detail
- [OPERATIONS.md](../operations/OPERATIONS.md#115-batch-job-rollout-and-drain) for rollout and drain
- [PRODUCTION-DEPLOYMENT.md](../operations/PRODUCTION-DEPLOYMENT.md#batch-job-rollout)
- [ENV-VARS.md](../reference/ENV-VARS.md#batch-jobs)
- [PENETRATION-TEST-PLAN.md](../security/PENETRATION-TEST-PLAN.md#batch-job-controls)
