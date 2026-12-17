# Batch Jobs

Single-run batch jobs execute one noninteractive command in an approved
environment using an existing plan, one owner-private read/write output volume plus up to
four optional read-only input mounts, and the same reservations as server
launches (including exclusive GPU devices for GPU plans). A job is not an
interactive server: no public route, no network, no shell parsing, and no
restart policy. An optional scoped workload secret may be injected when the
secrets pilot is enabled (flag + keys, off by default).

## Surfaces and permissions

| Surface | Route | Requirement |
|---|---|---|
| Owner capabilities | `GET /api/jobs/capabilities` | JWT or `jobs:read` API token + `jobs:read_own` |
| Eligible revisions | `GET /api/jobs/eligible-revisions` | JWT or `jobs:read` API token + `jobs:read_own` |
| Submit | `POST /api/jobs` | JWT or `jobs:submit` API token + `jobs:write_own`, submission enabled, cohort match, `Idempotency-Key` |
| Clone/resubmit | `POST /api/jobs/{id}/clone` | JWT or `jobs:submit` API token + `jobs:write_own`; optional overrides, revalidated as a fresh submit |
| List/detail/logs | `GET /api/jobs`, `GET /api/jobs/{id}`, `GET /api/jobs/{id}/logs` | JWT or `jobs:read` API token + `jobs:read_own` |
| Cancel | `POST /api/jobs/{id}/cancel` | JWT or `jobs:cancel` API token + `jobs:write_own` |
| Bulk cancel | `POST /api/jobs/bulk-cancel` | JWT or `jobs:cancel` API token + `jobs:write_own`; at most 50 deduped ids, per-item results |
| Admin visibility | `GET /api/admin/jobs`, `GET /api/admin/jobs/{id}` | JWT + `ADMIN_ACCESS` + any of `jobs:read_all`, `jobs:access_others`, `operations:read_all` |
| Safe admin cancel | `POST /api/admin/jobs/{id}/cancel` | JWT + `ADMIN_ACCESS` + (`jobs:write_all` or `operations:manage_all`) + bounded reason |
| Admin bulk cancel | `POST /api/admin/jobs/bulk-cancel` | JWT + manage grant + bounded reason; one audit row per job |
| Proof-only reconcile | `POST /api/admin/jobs/{id}/reconcile` | JWT + `ADMIN_ACCESS` + (`jobs:write_all` or `operations:manage_all`) + bounded reason |
| Templates | `GET/POST/PUT/DELETE /api/jobs/templates[/{id}]` | JWT or owner token scopes (`jobs:read` reads, `jobs:submit` mutations) + owner grants |
| Sweeps | `POST /api/jobs/sweep`, `POST /api/jobs/groups/{id}/cancel` | JWT or `jobs:submit`/`jobs:cancel` token + `jobs:write_own`; atomic group creation |
| Schedules | `GET/POST/PUT/DELETE /api/jobs/schedules` | JWT or owner token scopes + owner grants; recurring frozen payloads |
| Log download | `GET /api/jobs/{id}/logs/download` | JWT or `jobs:read` token + `jobs:read_own`; retained bounded payload |

Owner routes accept JWT or an owner-bound API token with the matching scope
(`jobs:read`, `jobs:submit`, or `jobs:cancel`); JWT bypasses scopes while RBAC
still applies, and a token only ever acts on its owner's jobs. Admin routes
remain JWT-only. Foreign and unknown job IDs both return `job_not_found` (404).
Disabling submission does not disable reads, logs, or cancellation. Clone
refuses `recovery_required` sources with 409 `recovery_required` so an
unproven run is never duplicated. Saved job templates (`/jobs/templates`) store logical revision/plan/volume/secret
ids, argv, outputs, input mounts and retry policy — never frozen snapshots or
`scheduled_for`; submission revalidates and re-pins the secret's current version.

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
Startup rejects malformed cohort values.
Admission re-reads the current permission grant and cohort; cancellation
requires current write permission but remains available to an owner outside the
cohort, so removing access does not erase existing history.

## Journal

`batch_jobs` stores the durable owner intent and execution journal. Key groups:

- Request identity: owner, idempotency-key hash, canonical request fingerprint.
- Frozen selection: revision, plan, output volume, literal `argv`, maximum
  runtime, optional declared `outputs`, frozen read-only `input_volumes`
  (volume id, mount path, daemon volume name, guard token), and the pinned
  workload-secret use (separate `batch_job_secret_uses` row, audit-only).
- Public state: `queued`, `starting`, `running`, `cancelling`,
  `recovery_required`, `succeeded`, `failed`, `cancelled`, `timed_out`,
  `expired`; plus a sanitized `reason_code`.
- Checkpoints cover queue expiry, reservation, preparation request and resolution,
  create request, start request and observation, deadline, stop request and finish.
- Immutable submission snapshots for the approved revision, plan values, and
  volume display identity.
- Reservation and exclusion: `reservation_active`, reserved CPU/memory/disk,
  `reserved_gpu`/`reserved_gpu_devices` (exclusive GPU journal), one
  `job_writer` guard per mounted volume (output plus every input), fencing
  tokens.
- Retry lineage: `parent_id`, `root_id`, `attempt_number`, frozen
  `retry_policy`, `next_attempt_at`, and the finalization-stamped spawn intent;
  `group_id` links sweep members to their `batch_job_groups` row.
- Declared-output evidence: `declared_outputs` and terminal
  `output_evidence` (`[{path, exists, size_bytes}]`, null until a proven
  terminal result).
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
journal and `credit_holds`), `a3b8c1d4e5f6` (plan availability flags),
`d42cf30ea917` (preparation checkpoints), `b8c4a2f19d03` (account tokens),
`c7e5a9b2d814` (scheduled jobs and schedule history), `c3f9a8d2e517` (declared
outputs), `e7b4c9a2d301` (system webhooks), `d4e8f1a2b603` (workload secrets),
`9f4c2a7b8e31` (starter flags), `23fd1dfbcab5` (retry lineage and sweep
groups), `0a10151b165f` (GPU reservation journal), `b45d8e2f7a91` (frozen input
volumes), `d41f8a2c6e90` (saved templates), `a91d4c7e2f63` (shared-backup
source context), `7c9e2a4b6d81` (pause accounting and snapshots), and
`c21f9e8a7b42` (TOTP storage). See [DATA-MODEL.md](DATA-MODEL.md) for field-level
detail.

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
use, an active plan marked `allow_batch_jobs` that the actor can use (GPU plans
included), and an owned active private output volume plus up to four optional
read-only input volumes. A nonzero hourly cost is accepted only when
`BATCH_JOBS_ALLOW_PAID_PLANS=true`.

Admins create job plans in Admin → Plans with the **Batch jobs** availability
checkbox. The same hourly cost applies to servers and jobs; a job-only plan
unchecks **Servers** and is hidden from server deployment. The plan update guard
refuses to disable server availability while servers still use that plan.
Migration `a3b8c1d4e5f6` backfills existing CPU plans when it adds the batch
availability flag. Existing values are preserved when the flag is already
present. New API-created plans require explicit opt-in.

The owner dialog makes the frozen choices searchable. Environment revisions,
plans, and owned private volumes use a searchable picker; the volume picker
links to `/volumes` and can refresh its list. All active plans marked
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
no hold. An immediate paid plan creates one `credit_holds` row for
`ceil(rate × max_runtime_seconds / 3600)` credits (minimum 1) in the same
transaction as the job, after taking the shared admission lock and locking the
user row. Insufficient spendable balance returns 402 `insufficient_credits` and
creates neither row. Future-scheduled paid jobs create no hold at submission
(`billing_state=none`, amount frozen); the hold is created at activation.
Capabilities report `billing_mode=paid` only when the paid flag and credits are
on, and `secrets_enabled` from the pilot gate (`BATCH_JOBS_SECRETS_ENABLED` plus
a configured `WORKLOAD_SECRET_ENCRYPTION_KEYS` keyring on backend and
celery-worker; otherwise false).

## Delayed and recurring submission

A future `scheduled_for` creates a dormant `queued` job instead of an
immediately dispatchable one: naive values are read as UTC, aware values are
converted to UTC, and a past instant is rejected with 422
`scheduled_for_in_past`. The request fingerprint includes the instant only for
scheduled submissions, so immediate fingerprints are unchanged. A dormant job
has no queue deadline and — for paid plans — no credit hold
(`billing_state=none` with the amount frozen in `authorized_credits`); dispatch
selection and admission skip it without expiring it. The first locked admission
attempt at or after `scheduled_for` activates it: `activated_at` and
`queue_expires_at` are stamped together, the paid hold is created there under
the admission → user → hold lock order, and every other current-policy recheck
below applies as usual. An unfunded balance or a paid flag turned off in the
meantime fails the job at activation with the corresponding billing reason.

`job_schedules` stores an owner-scoped recurring submission (cron, timezone,
frozen revision/plan/volume/argv/max-runtime/name) behind
`GET/POST /jobs/schedules`, `GET/PUT/DELETE /jobs/schedules/{id}`, and
`GET /jobs/schedules/{id}/runs`, using the same JWT/RBAC and
`jobs:read`/`jobs:submit` scope split as the rest of the jobs surface. The
`evaluate_schedules` beat fires due occurrences through the normal submit path
with a deterministic per-occurrence idempotency key (SHA-256 of schedule id
and occurrence instant), so a retried evaluation replays the created job
instead of double-firing. Shared schedule outcomes live in
`schedule_run_history` (newest 100 per schedule): timezone-aware occurrence
computation stored as naive UTC, misfires older than the 300-second grace
skipped with a missed count, and exponential failure backoff instead of
refiring on every scheduler tick.

## Retries with backoff

A submission may carry a frozen `retry_policy`
(`max_attempts` total attempts including the first, 1–5 and at most
`BATCH_JOBS_RETRY_MAX_ATTEMPTS`, default 1 = no retry, plus
`backoff_base_seconds`/`backoff_cap_seconds` bounded by
`BATCH_JOBS_RETRY_MAX_BACKOFF_SECONDS`). The normalized snapshot is stored on
the root and every attempt; the request fingerprint includes it only when
`max_attempts > 1`, so no-retry fingerprints are unchanged. Clone inherits the
source policy unless overridden.

Terminal rows are immutable: a retry is always a new child job. Lineage lives
on `batch_jobs` (`parent_id`, `root_id`, `attempt_number` starting at 1,
`retry_policy`, `next_attempt_at`, `retry_spawn_pending`,
`retry_spawned_child_id`, `retry_exhausted_reason`). Inside the finalization
transaction (and the admission terminal paths), a retryable outcome stamps
the spawn intent with `next_attempt_at = finished + min(cap, base ×
2^(attempt−1))`. Retryable means exactly: a proof-backed `timed_out`, or a
`failed` result with an observed nonzero exit code whose reason is not a
policy failure. Cancelled, expired, `recovery_required`, unobserved exits,
and every policy/control-plane reason (`billing_unavailable`,
`insufficient_credits`, `plan_unavailable`, `plan_changed`,
`revision_unavailable`, `artifact_missing`, `quota_exceeded`,
`volume_unavailable`, `runtime_unverifiable`, …) never respawn.

After the terminal commit the finalizer spawns immediately when the backoff
is due; the `spawn_due_batch_job_retries` beat (every
`BATCH_JOBS_RETRY_SPAWN_INTERVAL_SECONDS`, default 30s) re-drives stamped
intents, which is also the crash recovery for a worker that died between the
finalization commit and the spawn. The child goes through the normal submit
path (fresh revision/plan/volume/cohort/storage validation, queue caps,
per-attempt credit hold) with a server-derived idempotency key —
`sha256(parent_key_hash:next_attempt:fingerprint)` — and the parent's
fingerprint, so re-driving an intent whose child already committed replays
that child instead of duplicating it. The intent is cleared only after the
child exists; a spawn-time billing refusal exhausts the chain with
`retry_exhausted_reason=billing_unavailable`, other validation refusals
exhaust with their reason code, and queue-full/storage-unenforced/
volume-busy defer to the next scan. A queued child is invisible to dispatch and admission until
`next_attempt_at`, and its queue deadline is `next_attempt_at + TTL` (the
same re-basing dormant scheduled jobs get at activation).

Billing is per attempt: each attempt creates and settles its own hold like a
normal submission. At root submission the worst case
(per-attempt authorized credits × `max_attempts`) must fit
`BATCH_JOBS_RETRY_MAX_TOTAL_CREDITS_PER_ROOT` (default 100000) or submission
fails 422 `retry_cost_cap_exceeded`; the balance itself is still proven per
attempt, so a chain can exhaust at spawn time if funds ran out meanwhile.

Job detail exposes the lineage and the whole attempt chain for the root;
list rows carry `attempt_number`/`parent_id`/`root_id`/`group_id`. Admin job
rows expose the same ids/counter sanitized. There is no admin retry endpoint:
reconcile stays per-attempt and proof-only.

## Parameter sweeps

`POST /jobs/sweep` (owner, `jobs:submit` scope, mandatory `Idempotency-Key`)
submits an atomic group: one frozen revision/plan/volume/max-runtime/outputs
choice set plus `parameters`, a list of full argv vectors (at most
`BATCH_JOBS_SWEEP_MAX_CHILDREN`, default 20). The group row
(`batch_job_groups`, owner-scoped unique idempotency key, fingerprint over
the sorted parameter vectors) and every member job — ordinary `batch_jobs`
rows with `group_id` set, named `<name> (<i>/<n>)`, each with its own
per-member credit hold — commit in one transaction under the admission lock.
Any invalid member, cap breach, or refused hold rolls back the whole sweep:
no partial groups exist. A same-key replay returns the original group
(`replayed=true`, HTTP 200); a changed payload returns 409. There is no
scheduled-start option for sweeps in this iteration.

Every member counts against the per-owner queued/active caps up front: if
the queued count plus the member count would exceed
`BATCH_JOBS_MAX_QUEUED_PER_OWNER`, the whole sweep fails 409 `queue_full`
before any member is created. Members share one volume, so the exclusive
`job_writer` guard runs them sequentially; later members wait queued with
`volume_busy` instead of failing. A sweep-level `retry_policy` applies to
each member as its own chain root (per-root worst-case credit cap applies
per member; retry children do not join the group).

`GET /jobs/groups` and `GET /jobs/groups/{id}` return groups with member
summaries and counts/status derived from the member rows (no stored status).
`POST /jobs/groups/{id}/cancel` (`jobs:cancel` scope) cancels queued members
and stop-requests running ones through the per-job cancel transition, one
transaction per member with per-item ok/failed results. Admin group cancel
is deferred; admins cancel members individually.

## Read-only input volumes

A submission may also carry up to four `input_volumes` — `{volume_id,
mount_path}` entries whose `mount_path` is exactly `inputs/<slug>` (lowercase
letters, digits, `-`, `_`; unique paths and volumes, never the output
volume). Each input mounts read-only at `/inputs/<slug>` beside the single
read/write output volume at `/work`; job arguments reference the container
paths (for example `/inputs/dataset/train.csv`).

An input may be the submitter's own active private volume or a
workspace-shared volume the submitter can read under the workspace role
ceiling (a read-only member is enough — write access is never required, and
public visibility alone never qualifies). The output volume stays
owner-private only. The chosen mounts are frozen on the job row at submission
(ids, paths, display names, visibility) and included in the request
fingerprint only when non-empty. Admission revalidates every input under its
lock: revoked or deleted inputs fail the queued job `volume_unavailable`,
while a busy input only defers it with `volume_busy`.

Admission takes one exclusive `job_writer` guard per mounted volume —
output and inputs together, in sorted volume order, in the reservation
transaction — so a busy input leaves the job queued holding no guards, and
terminal finalization releases every guard together. Clone inherits the
frozen mounts (an explicit `input_volumes` list overrides), retry children
re-submit them, sweep members share them, and recurring job schedules freeze
and fire them. Job detail lists the frozen mounts with their live
availability.

## Admission

Dispatch selects queued jobs through a durable rotating cursor under the shared
admission lock. Selection is advisory; admission re-reads the row. Dormant
scheduled jobs whose instant has not arrived are excluded from selection.
Expired jobs release their holds before image or storage checks. If the deadline
passes during preflight, expiry takes precedence over its failure or deferral.

Before taking the admission lock, admission proves the exact approved artifact
from the frozen snapshot and immutable revision metadata. Registry-verified
revisions must resolve to the approved platform digest and matching local
identity; local-only revisions must match the recorded local image ID and
platform. The same proof applies to an approved toolchain image. A missing
artifact fails the queued job without reserving anything. A `preload_only`
registry policy never pulls during this step.

Admission snapshots the selected volume and plan disk limit, closes the database
transaction, and checks the snapshot before taking the admission lock. When
`BATCH_JOBS_REQUIRE_STORAGE_ENFORCEMENT=true`, the daemon's named volume must
resolve to the verified local XFS directory. The directory must inherit its
owned project ID and have a positive hard limit matching the declared capacity.
Native checks run off the event loop with bounded concurrency. Optional mode
uses capacity accounting without a native quota probe. A capacity overflow
fails `quota_exceeded`. Missing or unprovable required enforcement leaves the
job queued.

Under the admission lock, admission rechecks:

- job state, queue expiry, owner activity, current `jobs:write_own`, and cohort;
- current revision approval, revocation, template activity, and identity match;
- plan activity, actor access, plan shape (including GPU count), unchanged plan snapshot, and the
  paid flag when the frozen cost is nonzero;
- for a paid plan, one `held` authorization whose amount matches
  `authorized_credits` and a freshly locked user balance that still covers it;
- owned private active output volume and every input volume's current
  authorization (owner-private, or workspace-readable under the Model-A
  ceiling for inputs), availability, and guard state;
- selected-volume identity, change timestamp, declared cap, known usage and policy
  still match the pre-lock proof; otherwise the job remains queued;
- per-owner active cap and the optional fleet cap (submission separately bounds
  the queued count under the same admission lock);
- shared allocatable CPU, memory, and disk pools;
- user quota, including the plan's per-user slot count.

Capacity or a busy volume leaves the job queued with a wait reason. Policy,
quota, billing, or artifact failures finish the queued job without creating a
runtime and release any hold. Successful admission acquires one exclusive `job_writer` guard per mounted
volume (the read/write output plus every read-only input, all-or-nothing in
sorted volume order) and any exclusive GPU reservation, writes the reservation
and runtime identity, and commits `starting` exactly once before any runtime
I/O. Active jobs count in `QuotaService` and
`ResourcePoolService` accounting.

## Billing and credits

Zero-cost plans never create a hold and keep `billing_state="none"`. Paid plans
freeze `billing_rate_per_hour` and `authorized_credits` on the job and create one
`held` row in `credit_holds` at submission. Every debit path — interactive
launch, restart/resume, periodic server billing, stop reconciliation, and admin
deductions — uses spendable balance (total balance minus active held amounts),
so an interactive action cannot consume credits reserved for a queued or running
job. Stop reconciliation calculates the charge with the user row locked and
commits the ledger debit and server cost together. It bills only the available
amount when outstanding holds limit spendable credits.

Queued cancellation, queue expiry, admission rejection, and pre-start failure
release the hold at zero charge. A proof-backed terminal result settles one
bounded observed interval:

- A proved pre-start outcome charges zero. A positively observed start charges
  at least one credit even when the run lasted under one second.
- Duration uses exact timestamps, not truncated whole seconds, and is clamped to
  `[0, max_runtime_seconds]`; reconciliation lag cannot inflate the bill.
- `charge = min(authorized, max(1, ceil(rate × seconds / 3600)))` for a started
  paid job. The unused authorization is refunded.
- A missing runtime after a possible start leaves execution unknown. Unknown,
  unavailable or contradictory execution evidence moves a paid job to
  `recovery_required` with `settlement_evidence_untrusted`. Settlement waits
  for the exact runtime to establish that it never started or to supply a
  trustworthy start-to-finish interval. The reservation, guard, hold, balance
  and ledger remain protected during recovery.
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
  toolchain mounts and up to four read-only input volumes at `/inputs/<slug>`;
- deterministic name `nukelab-job-<job uuid>` and managed job/fence/workload
  labels.

Observed identity is validated against the job label, fence, workload, expected
image, and name before any stop, start adoption, or finalization.

## Monitoring and finalization

`monitor_batch_jobs` scans bounded active rows, oldest heartbeat first. For an
already observed running job it checks the immutable container ID with one Docker
inspect. Adoption, uncertainty and release also check the deterministic name and
preparation helper. Heartbeats refresh their own fenced claim. Execution changes
claims at a separately checked transition.

`BatchJobFinalizer` writes the terminal state, daemon evidence, bounded logs,
credit settlement and guard release in one fenced transaction. Monitor and
admin reconciliation use the same release rules. The finalizer compares the
observation's original job state, fence, executor, volume and runtime identity,
and operation checkpoints under admission. A material change requires a fresh
observation. A live executor can witness its own resolved operation only while
it owns the recorded claim. Repeated finalization returns the recorded result.

Preparation and main create have separate durable checkpoints. When the
original executor is proved stopped, recovery can clean up an exact prep helper
identified by its image, job and fence labels, name and writable `/work` mount.
After cleanup, it re-inspects the daemon before releasing protection. An
unacknowledged request can still complete after executor death. A missing
container or helper during that window keeps the reservation, guard and hold.
An exact never-started job container can be removed safely by ID and verified
absent before a zero-usage result. Removal conflicts retain recovery.

OOM is reported from daemon evidence. A confirmed deadline stop uses the
daemon's finish timestamp. An early natural exit with code 124 or 137 stays
`nonzero_exit`. If the independent watchdog and the workload could account for
the same exit at the deadline, the cause is reported as `runtime_unverifiable`.

Container cleanup is separate from the result. `cleanup_state` starts `pending`;
the finalizer attempts deletion, records attempts, and leaves a retained
container for a bounded retry. A cleanup failure never changes the execution
outcome. Cleanup also verifies job labels before deleting a name match.

`reconcile_batch_jobs` inspects stale starting/running/cancelling rows and
retries bounded cleanup. A stale heartbeat schedules inspection. A dead worker
or a known successor can establish executor liveness, while a separately
resolved daemon operation is required for release. A persistent
`batch_jobs_recovery_scan_cursor` rotates
the stale page and state-anchored retry eligibility so unresolved rows cannot
occupy every tick. The scan also persists bounded, identifier-free freshness
state in `system_settings` (`batch_jobs_recovery_scan_state`). Worker startup
refuses journal work when required fencing, liveness or preparation columns
are missing.

Celery Beat schedules `dispatch_batch_jobs`, `monitor_batch_jobs`,
`reconcile_batch_jobs`, `spawn_due_batch_job_retries`, `evaluate_schedules`
(recurring job schedules fire through it), and the bounded
`purge_batch_job_logs` using the `BATCH_JOBS_*_INTERVAL_SECONDS` settings. Metrics expose queued, active,
recovery-required, and cleanup-pending job gauges.

The proof-only admin reconcile route reruns the shared evidence checks and
invokes the fenced finalizer. Running, unrecorded, mismatched or unresolved
runtime operations return 409 `proof_insufficient`. A non-`recovery_required` active row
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
- `helper_present`: the worker stops while the exact preparation helper runs.
  The drill checks helper removal and a zero-start terminal result.
- `prepared`: preparation completed and the main create has yet to be requested.
  It asserts zero create/start events and a proof-backed terminal result.
- `created`: the main container exists but its start checkpoint has not
  committed. It asserts one create event, zero start events, and, when the
  monitor can prove the exact unstarted object, a zero-usage terminal result
  with exact-object cleanup. Otherwise it records retained recovery.
- `start_requested`: the start request and container start are observed before
  the worker is interrupted. It asserts one start and one proof-backed terminal
  result without a duplicate runtime.
- `missing_start`: missing runtime after a paid start request preserves the
  hold, ledger, balance and volume guard.
- `post_execution`: a short job runs without the monitor, is observed to exit,
  and the worker is then interrupted before the terminal transaction. The
  natural result is preserved; a timeout is a failure.
- `watchdog`: the worker, scheduler and broker are stopped through the workload's
  deadline. Daemon timestamps verify the independent cutoff, and recovery
  reports the bounded unknown cause when deadline attribution is unavailable.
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

After a new terminal result commits, the owner receives one deduplicated,
preference-gated notification (`batch_job_completed`/`batch_job_cancelled`
through the notification catalogue: in-app, email, webhook, push) with the job
reference, bounded name, terminal state, and a `/jobs/<id>` link; a suppressed
in-app preference creates no row and has no fallback. Delivery is best effort: a
notification failure never changes the result, reopens the job, or releases a
reservation or volume guard. `GET /jobs/{id}/logs/download` serves the same
retained bounded payload as an attachment.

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
protection unchanged. There is no manual/admin retry endpoint — automatic child-job retries only (see Retries) — and no force or manual reservation-release endpoint.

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

## GPU batch jobs

Plans with `gpu_limit > 0` and `allow_batch_jobs` are eligible like CPU plans.
Admission reserves exclusive devices from the shared GPU pool inside the
admission transaction (`batch_jobs.reserved_gpu`/`reserved_gpu_devices`
journaled before any create checkpoint); an exhausted pool leaves the job
queued as `gpu_wait`, and `gpu_enabled=false` fails it as `gpu_unavailable`.
Reserved job GPUs count toward per-user GPU quota, and devices release only in
the fenced terminal path after termination proof — `recovery_required`
retains them exactly like the volume guard and credit hold. The driver copies
the interactive CDI (Podman) / NVIDIA (Docker) `DeviceRequests` behavior under
the unchanged hardened profile. Real-GPU passthrough verification remains a
carried evidence gate.

## Scoped workload secrets (pilot, flag-off)

`BATCH_JOBS_SECRETS_ENABLED` plus a configured `WORKLOAD_SECRET_ENCRYPTION_KEYS`
keyring on backend and celery-worker gates the pilot; otherwise capabilities
report `secrets_enabled=false` and secret-bearing submission is unavailable.
Owners manage secrets at JWT-only `/workload-secrets` (create/rotate/revoke;
values are write-only, responses are metadata-only and `no-store`). Ciphertext
is AES-256-GCM under dedicated keys (never JWT-derived) with associated data
binding owner, secret, and version. Submission may name one logical
`secret_id`; only the id enters the fingerprint, and the resolved version is
pinned under the admission lock. Admission and the runtime start-authorization
checkpoint revalidate owner, scope, version, and status — rotation or
revocation after submission fails the job before start. Delivery writes one
0400 file at `/tmp/.nukelab-secret/secret` via `put_archive` just before start
(plaintext never in argv, env, labels, inspect output, logs, or the output
volume) and is never re-staged on adoption after a crash. The use row records
authorized/staged/delivered/cleaned states; cleanup to `cleaned` requires the
existing container-removal proof.

## Declared outputs and volume transfers

Submission may declare up to 50 volume-relative `outputs` paths. They freeze
with the submission; at a proven terminal result the finalizer records
`output_evidence` (`exists`/`size_bytes`, regular files resolving inside the
volume only — contents are never read into the database). Proof-rejected and
`recovery_required` rows keep evidence null. Owners upload files into volumes
(`POST /volumes/{id}/files`, streamed to a temp file then renamed, under the
`volume_writer` guard) and download folders as bounded tar.gz snapshots
(`GET /volumes/{id}/files/download`); both block with `volume_busy` while a
`job_writer` guard is held.

## Saved templates

`/jobs/templates` stores logical revision/plan/volume/secret ids, `argv`,
declared outputs, input mounts, and retry policy under a per-owner unique
name — never frozen plan snapshots or a start time. Submission from a template
uses the normal dialog/submit path, so every choice is revalidated and the
secret's current version is re-pinned. Saved templates are not implemented as
server-side clones; clone remains the resubmit path.

## Verification

CI runs the backend coverage gate and the required real-stack browser suite
for zero-cost and paid jobs. The hosted interruption drill exercises daemon
checkpoints, continued operation after controller loss, and paid settlement.
The opt-in XFS kernel test verifies independent limits on a disposable
project-quota mount. See the [CI workflow](../../.github/workflows/ci.yml),
[interruption drill](../../.github/workflows/jobs-drill.yml), and
[roadmap](../plan/ROADMAP.md) for deployment readiness.

## Related documents

- [OVERVIEW.md](OVERVIEW.md) for the platform request flow
- [DATA-MODEL.md](DATA-MODEL.md) for table and index detail
- [OPERATIONS.md](../operations/OPERATIONS.md#115-batch-job-rollout-and-drain) for rollout and drain
- [PRODUCTION-DEPLOYMENT.md](../operations/PRODUCTION-DEPLOYMENT.md#batch-job-rollout)
- [ENV-VARS.md](../reference/ENV-VARS.md#batch-jobs)
- [PENETRATION-TEST-PLAN.md](../security/PENETRATION-TEST-PLAN.md#batch-job-controls)
