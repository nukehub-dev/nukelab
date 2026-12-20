# NukeLab Operations Guide

> **Scope:** Day-to-day database operations, monitoring, and scaling decisions  
> **Audience:** Developers and operators running NukeLab in any environment

---

## 1. Database Health & Profiling

### 1.1 Quick Health Checks

```bash
# Table sizes and approximate row counts
./nukelabctl exec backend python scripts/db_profiler.py table-sizes

# List partitions for a table
./nukelabctl exec backend python scripts/db_profiler.py partitions --table activity_logs

# Partition health (via admin monitoring dashboard API)
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" http://localhost:8080/api/admin/health/monitoring | jq '.system.services.partitions'
```

### 1.2 Slow Query Analysis

```bash
# Top slow queries by total execution time
./nukelabctl exec backend python scripts/db_profiler.py slow-queries --limit 10 --min-calls 10

# Check current connections
./nukelabctl exec postgres psql -U nukelab -c "
SELECT count(*) AS active_connections
FROM pg_stat_activity
WHERE state = 'active';
"
```

### 1.3 Partition Management

Partitions are auto-created on startup and via Celery Beat daily, but you can manage them manually:

```bash
# Create partitions for current month + N months ahead
./nukelabctl exec backend python scripts/db_profiler.py ensure-partitions --months-ahead 3

# Drop partitions older than N months (detaches them — data is preserved)
./nukelabctl exec backend python scripts/db_profiler.py drop-old --months-to-keep 12
```

**Operational notes:**

- The baseline migration creates a `DEFAULT` partition + the current month's partition automatically.
- A `DEFAULT` partition acts as a safety net for rows outside explicit partitions.
- Run `ensure-partitions` monthly (via Celery Beat) to create upcoming partitions ahead of time.

---

## 2. Autovacuum Monitoring

### 2.1 When to Act

Run weekly. If `dead_pct` > 20% for any table, tune autovacuum.

```bash
./nukelabctl exec postgres psql -U nukelab -d nukelab -c "
SELECT
    relname AS table_name,
    n_live_tup AS live_rows,
    n_dead_tup AS dead_rows,
    ROUND(100.0 * n_dead_tup / NULLIF(n_live_tup + n_dead_tup, 0), 2) AS dead_pct
FROM pg_stat_user_tables
WHERE schemaname = 'public'
ORDER BY dead_pct DESC NULLS LAST;
"
```

### 2.2 Automated Tuning Script

```bash
# Run the metrics-gated tuning script (dry-run by default)
./nukelabctl exec backend python scripts/tune_autovacuum.py --dry-run

# Apply changes if metrics justify them
./nukelabctl exec backend python scripts/tune_autovacuum.py
```

The script only applies tuning when `dead_pct` > 10% for partitioned tables.

### 2.3 Manual Tuning (if needed)

```sql
-- More aggressive autovacuum for high-insert tables
ALTER TABLE server_metrics SET (
    autovacuum_vacuum_scale_factor = 0.05,
    autovacuum_vacuum_threshold = 1000,
    autovacuum_analyze_scale_factor = 0.02
);

ALTER TABLE activity_logs SET (
    autovacuum_vacuum_scale_factor = 0.05
);
```

**Rationale:** Default `autovacuum_vacuum_scale_factor = 0.2` means vacuum only runs after 20% of the table is dead tuples. On a 100M row table, that's 20M dead tuples — way too late.

---

## 3. Backup & Restore

See [`BACKUP-RESTORE.md`](./BACKUP-RESTORE.md) for full procedures.

Quick reference:

```bash
# Create backup
./nukelabctl backup

# Restore from backup (drops/recreates the DB; asks for confirmation,
# pass --yes to skip the prompt)
./nukelabctl restore backups/nukelab_backup_YYYYMMDD_HHMMSS.sql
```

---

## 4. Connection Scaling (PgBouncer)

### 4.1 When to Enable

**Only when metrics justify it.** Check connection usage:

```bash
./nukelabctl exec postgres psql -U nukelab -c "
SELECT count(*) FROM pg_stat_activity WHERE state = 'active';
"
```

**Enable PgBouncer when:**

- You consistently use >80% of `max_connections` (400+ out of 500)
- You're getting `FATAL: sorry, too many clients already`
- You need to scale beyond what direct Postgres connections allow

**Don't enable it until then.** It adds complexity for no benefit at small scale.

### 4.2 How to Enable

Set `PGBOUNCER_ENABLED=true` in your `.env`. `nukelabctl` auto-detects it and
injects the overlay — no need to set `COMPOSE_OVERLAYS`.

```bash
# 1. Keep database host/port on direct Postgres (used for migrations)
DATABASE_HOST=postgres
DATABASE_PORT=5432

# 2. Enable PgBouncer (DATABASE_PGBOUNCER_URL is optional; a default is used)
PGBOUNCER_ENABLED=true

# 3. Start — overlay is automatic
./nukelabctl start
```

Or one-off:

```bash
./nukelabctl start --overlay compose.pgbouncer.yml
```

### 4.3 What PgBouncer Does

PgBouncer sits between your app and PostgreSQL:

```
App → PgBouncer → PostgreSQL
```

Your app opens thousands of "fake" connections to PgBouncer. PgBouncer keeps a bounded pool of **real** connections open to Postgres and reuses them. Postgres never sees more than `MAX_DB_CONNECTIONS` (default 400) connections, even with 100k users.

When `PGBOUNCER_ENABLED=true`:

- SQLAlchemy client-side pooling is disabled (`NullPool`)
- asyncpg prepared statement caching is disabled
- PgBouncer becomes the single source of truth for connection pooling

This avoids **double-pooling**, which causes connection storms and starvation at scale.

### 4.4 Operational Notes

**Migrations use direct Postgres.** Because `DATABASE_HOST`/`DATABASE_PORT` stay pointed at Postgres, Alembic migrations automatically bypass PgBouncer — no manual URL swapping needed. DDL and long-running migrations should never go through PgBouncer because transaction pooling interferes with session-level features required by schema changes.

**Monitoring PgBouncer.** Connect to the admin console:

```bash
./nukelabctl exec pgbouncer psql -p 6432 pgbouncer -U nukelab -c "SHOW POOLS;"
./nukelabctl exec pgbouncer psql -p 6432 pgbouncer -U nukelab -c "SHOW STATS;"
```

**Sizing for 100k users.** Defaults in `.env.example` are tuned for `max_connections=500`:

- `DEFAULT_POOL_SIZE=100` + `RESERVE_POOL_SIZE=25` = 125 active backend connections
- `MAX_DB_CONNECTIONS=400` hard ceiling per database
- `MAX_CLIENT_CONN=20000` accepts 20k app-side connections
- `QUERY_WAIT_TIMEOUT=15` fails fast when Postgres is saturated

See `.env.example` for all PgBouncer environment variables (`PGBOUNCER_*`).

---

## 5. Read Replicas (Future)

**Not yet implemented.** See [`READ-REPLICAS.md`](./READ-REPLICAS.md) for the architecture reference.

**Trigger:** `pg_stat_statements` shows read queries (SELECT, COUNT) consuming >70% of total execution time.

Only implement when query profiling proves reads are the bottleneck. For most workloads, the optimizations already in place (indexing, partitioning, query batching) will handle scale without replicas.

---

## 6. Configuration Reference

### 6.1 Key Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_POOL_SIZE` | 20 | SQLAlchemy connection pool size |
| `DATABASE_QUERY_TIMEOUT_SECONDS` | 30 | Abort queries running longer than this |
| `OBSERVABILITY_SLOW_QUERY_THRESHOLD_MS` | 100 | Log queries slower than this |
| `OBSERVABILITY_PG_STAT_STATEMENTS_ENABLED` | true | Track query performance in Postgres |
| `COMPOSE_OVERLAYS` | (empty) | Additional compose files (e.g., `compose.pgbouncer.yml`) |
| `PGBOUNCER_MAX_CLIENT_CONN` | 20000 | Max app connections PgBouncer accepts |
| `PGBOUNCER_DEFAULT_POOL_SIZE` | 100 | Real Postgres connections PgBouncer maintains |
| `PGBOUNCER_MIN_POOL_SIZE` | 25 | Warm Postgres connections PgBouncer maintains |

### 6.2 Postgres Settings

| Setting | Value | Location |
|---|---|---|
| `max_connections` | 500 | `compose.yml` |
| `pg_stat_statements` | preloaded | `compose.yml` |

---

## 7. Scaling Decision Tree

```
Slow queries?
  +---> Yes ---> Add indexes? (check EXPLAIN ANALYZE)
      +---> Already indexed? ---> Check dead tuples (autovacuum)
          +---> Still slow? ---> Check if reads dominate (>70%)
              +---> Yes ---> Consider read replicas

Too many connections?
  +---> Yes ---> Enable PgBouncer overlay

Disk filling up?
  +---> Yes ---> Run db_profiler.py drop-old
```

---

## 8. Error Tracking

NukeLab ships with the Sentry SDK integrated on both backend and frontend. By default it is a **no-op** (zero overhead) until you set a DSN.

### 8.1 Self-Hosted GlitchTip (Recommended)

Run [GlitchTip](https://glitchtip.com) on a separate server or VM:

```bash
docker run -d -p 9000:8000 \
  -e DATABASE_URL=postgresql://user:pass@db/glitchtip \
  -e REDIS_URL=redis://redis:6379/0 \
  -e SECRET_KEY=$(openssl rand -hex 32) \
  -e PORT=8000 \
  docker.io/glitchtip/glitchtip:latest
```

Then point NukeLab to it:

```bash
# .env
SENTRY_DSN=http://public@glitchtip-host:9000/1
VITE_SENTRY_DSN=http://public@glitchtip-host:9000/1
```

### 8.2 Sentry SaaS

If you prefer Sentry's hosted service, just paste your project DSN:

```bash
SENTRY_DSN=https://xxx@yyy.ingest.sentry.io/zzz
VITE_SENTRY_DSN=https://xxx@yyy.ingest.sentry.io/zzz
```

### 8.3 Disable Error Tracking

Leave both DSNs empty (default). The SDKs initialize as no-ops with zero runtime cost.

## 9. First-run catalog setup

Fresh installs seed the Small/Medium/Large plans as visible to the `user` role;
XLarge remains admin-only and can be published later if desired. Environments
are intentionally not seeded, so an administrator must publish at least one
active public environment before users can deploy.

Use **Administration → Setup** (`/admin/setup`) for the first-run checklist:

1. Publish or activate a public deployment environment.
2. Make at least one active plan available to the `user` role.
3. Create or invite users.
4. Test the launch flow.

The setup page remains available for later catalog reviews. Plan administration
protects the last active plan and the last active plan available to users:
deactivation, deletion or visibility changes that would leave zero usable plans
are rejected with HTTP 409. Other plan fields remain editable at any time.

## 10. Capacity and queue operations

NukeLab admits new servers against configured allocatable budgets, not live
host telemetry. Set `RESOURCE_POOL_CPU`, `RESOURCE_POOL_MEMORY_MIB` and
`RESOURCE_POOL_DISK_MIB` to the capacity actually reserved for user servers.
`GPU_DEVICES` defines the exclusive GPU pool when used.

- Waiting requests consume no CPU, memory, disk or credits.
- Requests expire after `QUEUE_TIMEOUT_SECONDS`.
- `QUEUE_MAX_PENDING_PER_OWNER` and `QUEUE_MAX_PENDING_TOTAL` return 429 when
  reached.
- `celery-worker` dispatches bounded batches (`QUEUE_DISPATCH_BATCH_SIZE`) on
  the Celery Beat interval (`QUEUE_TICK_SECONDS`). Keep Beat and the worker
  running together; queue position is ordering, not a promised start time.
  Owner entries carry a fit-simulation estimate (shown only when the request
  fits the currently available pool, otherwise unknown with its blocking
  reason). Optional aging promotion (`QUEUE_AGING_*`, default off) can promote
  long-waiting entries; set it identically on backend+celery-worker.
- `SERVER_LAUNCH_TIMEOUT_SECONDS` is the deadline for reserved launches and
  long-running lifecycle/recovery work.
- Owners may cancel only `pending` requests. `starting` rows are resolved from
  the linked launch operation, not by an admin action. An orphaned `starting` row
  is cancelled only after runtime absence is proved from its recorded container
  ID, managed server label, or deterministic launch name; otherwise it remains
  `starting` with `recovery_required`.
- **Administration → Queue** (`/admin/queue`) is a read-only cross-owner view. It
  requires `servers:read_all` plus `ADMIN_ACCESS` and a JWT session. There is no
  admin cancel, retry, or requeue action. Rows show bounded owner/environment/plan
  display names and requested CPU, memory, disk and GPU; the summary counts each
  status while ignoring the status chip but honoring owner/age/recovery filters.
  The owner picker is available only with `users:read`; otherwise the exact-UUID
  filter remains.

Monitor queue depth, expired requests and worker/Beat health. See
[SERVER-LIFECYCLE.md](../architecture/SERVER-LIFECYCLE.md) for admission and
fencing behavior.

## 11. Recovery operations and upgrades

### 11.1 Release upgrades (controller-first)

2.3.0 adds the `worker_heartbeats` registry, nullable `executor_id` and
`heartbeat_at` columns on launch/backup/restore journal rows, and
`environment_revisions.portable_fingerprint` with active-only uniqueness. The
migration chain must have exactly one Alembic head; branched or mixed heads are
unsupported.

The preferred path is the shipped controller
(`./nukelabctl upgrade --target-version <target>`, resumable phases with a
durable record); the [production upgrade runbook](PRODUCTION-DEPLOYMENT.md#upgrade-runbook)
documents the phases it automates, its stop conditions, and the heads-match vs
checkpoint-restore rollback decision. Use the release-specific migration
procedure and deployment gates there for schema-changing releases.
Drain external traffic and stop the old API, Celery worker and Beat before
running the migration. An old worker does not honor the new heartbeat, claim,
mount-guard or cancellation contract. Keep launch, backup and restore work
drained until the candidate schema and application services pass verification.

`./nukelabctl db-migrate` automatically writes
`backups/pre-migrate-<version>-<current-revision>-<timestamp>.dump` before
`alembic upgrade head`. If the snapshot fails, the migration aborts. If the
migration fails, the command prints the exact restore command. Do not use
`--no-backup` unless you have already taken an equivalent snapshot.

On a first start against an empty database, Compose starts `celery-worker` and
`celery-beat` only after the backend health check (`GET /api/health`) passes.
The backend has then finished its startup table creation, seeding and
schema-compatibility check, so the worker no longer races schema creation and
does not log a transient `Worker journal schema is incompatible` critical. If
the backend never becomes healthy, worker and Beat do not start at all; diagnose
the backend or database startup instead of restarting the workers.

A worker that reports `Worker journal schema is incompatible` after the backend
is healthy is reading a schema that does not match its image: check that
`alembic heads` shows one current head and that the deployed image matches the
database revision before admitting launch, backup, or restore work.

Check the revision graph before deploying:

```bash
./nukelabctl exec backend alembic heads
```

Exactly one head must be returned. Migration preflight also refuses duplicate
owner/server names, conflicting active queue names and unidentified legacy
in-flight queue entries; resolve those with runtime evidence instead of deleting
user servers. Pending legacy requests without a normalized payload are cancelled
with a resubmit reason. Incomplete historic launches become protected uncertain
operations; only matching owner/server/revision/generation evidence permits a
completed journal backfill.

The 2.3.0 portable-fingerprint migration has a downgrade preflight. A downgrade
refuses duplicate `(template_id, fingerprint)` groups, which can exist after a
revoke and re-verification, before any DDL and without deleting or merging rows.
Use the pre-migration snapshot instead of an in-place downgrade.

### 11.2 Rollback

With a compatible live schema, switch to verified previous images and keep the
live database. Keep ingress closed until local verification passes. If the
older release cannot use the live schema, choose a recovery point that accounts
for writes since the snapshot before authorizing a database restore. Follow the
[production rollback runbook](PRODUCTION-DEPLOYMENT.md#rollback-runbook).

The startup schema guard (`DB_SCHEMA_GUARD=auto`) refuses an old backend image
against a newer database in production and warns in other environments.
`enforce` always refuses and `off` disables the guard.

### 11.3 Investigating uncertain work

For `recovery_required` volume work or an `uncertain` launch, first establish
that the original executor terminated. Heartbeat age, an HTTP deadline, Celery
inspection and Redis are not termination proof.

1. Open **Administration → Recovery Operations** (`/admin/operations`) and filter
   by kind or recovery state. For an active row, the detail view reruns the
   read-only inspector and shows bounded liveness, runtime and proof diagnostics.
2. Run `./nukelabctl doctor`. Its recovery preflight is read-only and reports
   journal schema, heartbeat configuration, registry verification and credential
   state without pulling images or mutating the stack. This default host
   preflight tolerates a stopped stack. When the upgraded deployment should be
   running, use `./nukelabctl doctor --post-upgrade` instead: it strictly verifies
   the started deployment read-only, comparing expected vs observed release
   version, service image identity and Alembic schema, and checking Celery
   worker/Beat presence and unresolved recovery rows. See the
   [upgrade runbook](PRODUCTION-DEPLOYMENT.md#upgrade-runbook).
3. Inspect the UUID-based runtime name, managed owner/server labels, actual image
   identity and platform, mount attachments and GPU assignments. A database row
   with no container ID does not prove that no container exists. For volume work,
   inspect the operation-labelled helper and artifact completion/termination.
4. Keep reservations, guards and artifacts until the outcome is proved. Do not
   clear an uncertain journal row, delete operation rows, reuse helper names,
   manually expire reservations on a timer, or blindly retry runtime mutations.
5. Use the reconcile action only when the inspector can support a terminal
   outcome. A 409 response means proof is ambiguous and nothing changed. Record
   the evidence and use a reviewed repair procedure or restore the verified
   pre-migration snapshot with its matching image version.

Reconciliation requires `operations:manage_all` plus `ADMIN_ACCESS`, a JWT
session and a bounded reason. It reruns the same evidence inspection and lets the
fenced finalizer apply only a proof-backed success or failure. There is no force
or override path. Volume completion still requires the recovery service's
artifact and helper-termination checks, which the background reconciler supplies;
the console never activates a destination or marks a backup complete on its own.
Every call is audited.

Applied transitions notify the owner. Attention notices are deduplicated per
operation and terminal state; one completion notice per operation is sent only
after an attention event. A bounded reminder runs daily at 08:00 UTC while work
remains unresolved, with at most one reminder per operation per 24 hours.
Notification failure never changes recovery state or releases reservations.

The operations console requires `operations:read_all` plus `ADMIN_ACCESS` and a
JWT session. The read-only queue console separately requires `servers:read_all`
plus `ADMIN_ACCESS` and a JWT session. Owner queue cancellation remains
pending-only; there is no admin cancel, retry or requeue action.

### 11.4 Recovery monitoring

When `PROMETHEUS_ENABLED=true`, the backend scrape at `/api/metrics` republishes
recovery gauges from durable rows. The reconciler runs in the Celery process, so
it also persists scan freshness in the `system_settings` key
`recovery_scan_state`; the backend scrape loads that bounded state and publishes
it in the API process. The row contains timestamps, duration and counters only.

| Metric | Meaning |
|---|---|
| `nukelab_workers_registered` | Process-lifetime executor rows in the heartbeat registry |
| `nukelab_worker_heartbeats{state}` | Heartbeat rows classified `fresh`, `stale`, or `stopped` |
| `nukelab_worker_heartbeat_age_seconds` | Age of the most recent worker heartbeat |
| `nukelab_worker_last_heartbeat_timestamp_seconds` | Unix timestamp of the most recent worker heartbeat |
| `nukelab_operations_active{kind}` | Active `launch`, `backup`, or `restore` journal rows |
| `nukelab_operations_recovery_required{kind}` | Active rows needing operator recovery |
| `nukelab_operations_stalled{kind}` | Active rows whose operation heartbeat exceeded the stale threshold |
| `nukelab_recovery_scan_last_success_timestamp_seconds` | Last error-free scan pass |
| `nukelab_recovery_scan_duration_seconds` | Duration of the most recent scan |
| `nukelab_recovery_scan_last_report{result}` | `scanned`, `finalized`, `deferred`, or `errors` counters |
| `nukelab_registry_verification_policy{policy}` | `1` for the active `off`, `prefer`, or `require` policy |
| `nukelab_registry_local_only_revisions` | Non-revoked revisions without a portable registry identity |
| `nukelab_registry_templates_without_verified_revision` | Active templates with no non-revoked verified revision |

Labels are fixed to worker state, operation kind, registry policy and scan result.
User, server, operation, image and executor identifiers are never metric labels.
The reconciler removes worker heartbeat rows whose last beat is older than 24
hours as bounded maintenance; the gauges count retained rows.

The `nukelab-recovery` alert group covers the operational failures:

| Alert | Condition |
|---|---|
| `NukeLabRecoveryNoFreshWorkers` | Registered executors exist but none are fresh for 2 minutes |
| `NukeLabRecoveryWorkerHeartbeatsStale` | At least one stale heartbeat for 5 minutes |
| `NukeLabRecoveryScanStale` | After a successful scan, none for more than 60 seconds (two default intervals) |
| `NukeLabOperationsRecoveryRequired` | Recovery-required rows remain for 15 minutes |
| `NukeLabOperationsStalled` | An active operation heartbeat is stale for 10 minutes |
| `NukeLabRegistryVerificationGaps` | Local-only revisions under `require`, or unverified active templates under `off` |

Heartbeat and stalled-operation alerts are inspection triggers, not automatic
cleanup. Follow the investigation flow above and do not release protection from
the alert alone.

### 11.5 Batch job rollout and drain

Batch jobs are disabled for new submissions by default. Enable a pilot only
after the normal pinned upgrade and schema migration complete:

1. Confirm the database is at the current Alembic head and contains
   `batch_jobs` and `batch_job_logs` (plus `batch_job_groups`, `job_schedules`,
   and `batch_job_templates` on 2.5.0), and that `celery-worker` plus
   `celery-beat` run the same image and schema as the backend.
2. Set the pilot cohort and enable submission together:

   ```env
   BATCH_JOBS_SUBMISSION_ENABLED=true
   BATCH_JOBS_ALLOWED_USER_IDS=<owner-uuid>[,<owner-uuid>]
   ```

   An empty cohort falls back to the `jobs:write_own` grant. Grant
   `jobs:read_own` to anyone who should keep history access. Cross-owner
   operators need `ADMIN_ACCESS` plus `jobs:read_all`; add `jobs:write_all`
   for safe cancel and proof-backed reconcile. In Admin → Plans, enable
   **Batch jobs** on each plan that should accept jobs (GPU plans included —
   configure `GPU_ENABLED`/`GPU_DEVICES` on backend+celery-worker and confirm
   `gpu_wait`/`gpu_unavailable` behavior) and uncheck **Servers** for job-only
   plans. A zero hourly cost creates a free job plan; a nonzero cost requires
   the paid gate below. Keep submission/admission caps, retry bounds
   (`BATCH_JOBS_RETRY_*`), sweep bounds, and secrets settings identical on
   `backend`+`celery-worker`; on `celery-beat` only the interval settings
   (including `BATCH_JOBS_RETRY_SPAWN_INTERVAL_SECONDS`) have effect.
   Paid plans additionally require `BATCH_JOBS_ALLOW_PAID_PLANS=true` and
   `CREDITS_ENABLED=true`. Access follows the plan’s visibility/role rules;
   restrict the paid plan to the intended pilot cohort. A paid submission holds
   `ceil(rate × max_runtime / 3600)` credits (minimum 1), charges actual runtime
   rounded up to whole NUKE (minimum 1 if started), and refunds the unused
   authorization. Check `/jobs` billing state and the `batch_job_usage` ledger
   entry after the first run.
3. Verify the deployment with the read-only post-upgrade verifier described in
   the [upgrade runbook](PRODUCTION-DEPLOYMENT.md#upgrade-runbook), and confirm
   the worker can reach the configured container engine. On a deployment that
   does not enable jobs, missing optional batch tables are reported as not
   installed, not as failure.
4. Run one pilot job from the owner Jobs page. Confirm it uses an approved
   zero-cost plan and an owned private volume, runs as UID 65532 with no
   network, writes output under `/work`, and records a terminal result and
   bounded log. Scheduled submissions stay dormant (no deadline or hold) until
   activation revalidates them; sweep members count against per-owner caps
   atomically and run sequentially per volume; multi-volume jobs hold a
   `job_writer` guard on every mounted volume; and the scoped-secrets pilot
   stays off until its flag and keyring are set on backend+celery-worker.

To drain or disable the pilot, set `BATCH_JOBS_SUBMISSION_ENABLED=false` and
restart the backend. This blocks new submissions only: queued and admitted jobs
continue through dispatch, monitoring, cancellation and cleanup, and history
remains readable. Keep `celery-worker` and `celery-beat` running until no job is
`queued`, `starting`, `running`, or `cancelling`; otherwise deadlines, exit
observation and log capture wait for the next worker tick. Queued jobs can be
cancelled by their owners (or by an operator with `jobs:write_all` and a
recorded reason) or left to expire.

Do not delete `batch_jobs`, `batch_job_logs`, `job_writer` volume-operation rows,
or job containers to "clean up". A `recovery_required` job retains its
reservation and volume guard; inspect it in `/jobs` or `/admin/jobs` and follow
the [uncertain-work procedure](#113-investigating-uncertain-work). An operator
with `jobs:write_all` (or the legacy `operations:manage_all`) and `ADMIN_ACCESS`
can open the job in `/admin/jobs` and choose **Reconcile**. The action requires a
bounded reason and rechecks the runtime journal and daemon. A 409
`proof_insufficient` means protection remains in place. An absent runtime with
an unresolved create or start request needs stronger daemon evidence, even when
the worker has stopped. `settlement_evidence_untrusted` also requires an exact
runtime that proves it never started or supplies a trustworthy execution
interval. A queued, starting, or running job
can instead be cancelled with a recorded reason: queued work becomes terminal
and releases its full hold, while started work keeps its reservation, volume
guard, and hold until verified termination. `recovery_required` is
reconcile-only. There is no force or manual release path; never clear
`reservation_active` or the guard by hand.

Expired job logs are hidden at read time and then removed by the bounded
`purge_batch_job_logs` Beat task; the terminal result, timestamps, billing, and
cleanup state stay intact. A terminal job sends one deduplicated owner
notification. Notification delivery failure does not change the result, reopen
the job, or release protection.

#### XFS project ownership

Use one shared directory for `XFS_PROJECTS_FILE` on the backend and worker.
Back up the projects map and its `.owners` registry together with the platform
data. Reserve the platform project ID range from other quota allocators and
quiesce quota writers before rollback.

For a detached volume with a quota conflict, inventory the projects map and
ownership registry read-only. Compare each affected `_data` root's project ID
and inheritance with `xfs_io -c stat` and its hard cap with
`xfs_quota -x -c 'report -p -b -n' <mountpoint>`. Restore affected data into
distinct new private volumes and verify each independent limit. Once the old
roots are detached and accounted for, retire them and their stale entries.
Leave a shared project limit in place until every root using it is accounted
for.

## 12. Registry verification and environment revisions

Registry verification proves that an approved artifact is the exact platform
artifact expected, independently of mutable tags. Resolution alone never creates
approval.

| Policy | Behavior |
|---|---|
| `off` | No registry I/O; launches use local identities |
| `prefer` | Verify when possible; record a truthful local-only fallback when resolution is unavailable |
| `require` | Fail closed when the approved reference cannot be verified |

A verified revision stores the canonical repository, platform manifest digest,
OS/architecture/variant and index digest. Local proof requires the same canonical
repository and platform digest in the local image's repository digests plus a
matching platform; a tag-pulled multi-architecture index digest is not proof.
`REGISTRY_PULL_POLICY=on_demand` allows pulling exactly
`<repository>@sha256:<platform-digest>` when the approved artifact is absent,
serialized by a PostgreSQL advisory lock on a direct connection and re-proved
after the pull. `preload_only` never pulls during launch or verification and fails
closed when the artifact is missing or platform-mismatched.

Tag movement requires an explicit admin verify. Ordinary launch and recreation
reuse the captured revision and never re-resolve a moved tag into a new approval.
**Administration → Environments** → **Revisions** lists immutable history,
including revoked rows. Verify requires `environment:update` plus `ADMIN_ACCESS`
and a reason; it rejects local image IDs, resolves the current runtime and
toolchain references under `require`, checks the exact local platform digest
(pulling by digest under `on_demand`), captures or reuses the active revision, and
audits the result. Revoke is idempotent, has no un-revoke, and requires explicit
confirmation before removing the last selectable revision. Reads require
`environment:read` plus `ADMIN_ACCESS`. The panel filters the loaded page by
All/Registry verified/Local only/Revoked and searches IDs, fingerprints, images
and verified references; copy controls copy full identifiers and digests without
truncation. Server pagination is unchanged by these loaded-page filters.

Portable fingerprints are computed only for registry-verified configurations. A
cross-install portable manifest matches active revisions by that fingerprint
alone; template labels, slugs and origin revision/local IDs are display metadata.
Multiple matching templates return `revision_ambiguous`. Local-only manifests keep
strict local revision matching. Revoked revisions never satisfy either match.

Registry credentials are optional and used only for verification. Set
`REGISTRY_CREDENTIALS_FILE_HOST` to a Docker `config.json`-compatible file; Compose
mounts it read-only into `backend` and `celery-worker` and points
`REGISTRY_CREDENTIALS_FILE` at the container path. The file must be readable by
UID 65532. Replace the host file atomically to rotate credentials; it is re-read
within 60 seconds. Runtime image pulls still use the container engine's own
registry login, and `credsStore`/`credHelpers` are not supported. Private or
loopback registry hosts, including a separate token-service host, must be listed
in `REGISTRY_ALLOWED_HOSTS`.

## 13. Supply-chain checks

**Base-image pinning.** External Dockerfile `FROM` references must be pinned by
digest. The required `Base Image Pinning` job runs
`./nukelabctl security --check-base-images` and is part of the blocking Security
Gate. Local source builds and pull-based deploys share the same pinned images.

**Drift review.** A weekly scheduled `Base Image Digest Review` runs
`scripts/security/check-base-image-drift.sh` against the tracked Dockerfiles. It
resolves each `image:tag` manifest without pulling layers and compares the pinned
digest with both the current index digest and the selected platform manifest
digest. Drift opens or updates one `[supply-chain] Base image digest drift` issue;
a clean review closes it. The workflow never opens a pull request and is not a
pull-request gate; updating a digest remains a reviewed change.

**Release SBOMs and attestations.** Tagged `v*.*.*` releases run the release-only
path. CI generates a deterministic CycloneDX JSON SBOM for each published image
using a pinned Syft image, based on the exact digest-qualified reference. The
generator excludes file catalogers, derives the serial number from the image
digest, removes the run timestamp and sorts serialization so the same image digest
and generator produce the same bytes. It fails on empty, non-CycloneDX, oversized
or component-free output. CI then attests build provenance and the SBOM, and the
Release workflow resolves each published tag to its manifest digest and verifies
both attestations with `gh attestation verify` for backend, frontend,
auth-sidecar, volume-helper and the environment base image. Normal branch CI does
not run the release-only SBOM or attestation steps.

This is build provenance and artifact inventory, not a claim of SLSA compliance.
For an ad-hoc local inventory, `./nukelabctl security --sbom` writes CycloneDX
SBOMs under `backend/reports/security/sbom/`; that path is separate from the
deterministic release artifacts.

## 14. Storage visibility, cleanup, and orphan reporting

`./nukelabctl storage` is a read-only report of where host and container-engine
storage goes. It never pulls, prunes, starts/stops containers, or writes state,
and it never prints environment values, credentials, owner identifiers, or
container mounts. `./nukelabctl storage --json` emits the same report as JSON
for monitoring.

The report covers:

- Filesystem usage for the project directory, `/data` when present,
  `VOLUME_STORAGE_PATH` when set, and the active engine data-root.
- Engine system breakdown (`Images`, `Containers`, `Local Volumes`, and
  `Build Cache`) including the builder cache size. Docker's `reclaimable`
  value is shown as advisory only; it is not permission to delete anything.
- Image classes: running service images, current-release images, previous
  release rollback images, environment template images, approved environment
  revision images, old tags, dangling images, and other images.
- Database-backed NukeLab volume totals (recorded usage and quota, including
  volumes without a quota), the largest volumes, last-mounted age, and whether
  a volume is dormant (`NUKELAB_STORAGE_DORMANT_DAYS`, default 30).
- NukeLab-labeled containers and volumes whose server, job, launch, or volume
  IDs have no database record. Orphan detection requires database metadata and
  is report-only here.

### 14.1 Storage matrix and protection rules

Treat Docker's "unused" and "reclaimable" labels as advisory only. NukeLab
classifies and protects resources before any cleanup:

| Resource | Examples | Cleanup policy |
|---|---|---|
| NukeLab user volume data | Named volumes in the `volumes` table with `nukelab.volume.id`/`nukelab.managed` labels; shared/workspace user volumes | Protected; never automatically deleted. Owners/admins decide deletions in the application after reviewing usage and recovery state. |
| Shared compose/monitoring volumes | `com.docker.compose.project`-labeled volumes such as Postgres, uploads, secrets, Let's Encrypt, and monitoring data | Protected; never removed by `clean`. |
| Environment template and approved revision images | Local `nukelab-environment-*`/`nukelab-workspace*`/site environment images and images recorded by `environment_templates`/`environment_revisions` | Protected; retain local-only artifacts needed to recreate servers. |
| Running service and current-release images | Images used by running containers and the active NukeLab release/orchestration tags | Protected. |
| Previous-release rollback images | NukeLab application images with release version tags other than the active version | Protected; keep verified rollback references available. |
| Toolchain caches | `nukelab.toolchain.*` / `nukelab-toolchain-*` cache volumes and their source images | Protected; immutable/shared caches are not garbage-collected automatically. |
| Builder cache and disposable dangling images | Engine build cache and untagged images not referenced by containers or database revision records | Reclaimable only through explicit `clean` scopes after protected-resource checks. |
| Old tags and orphans | Unprotected old NukeLab tags; NukeLab-labeled containers/volumes with no DB record and no live/recovery reference | Opt-in scopes only, with database metadata available and explicit confirmation. |
| Logs, overlay layers, and sparse files | `/var/log`, engine container logs, overlay2, and sparse image/container metadata files | Operator-managed; logical `du` sizes may be much larger than allocated disk space. |

### 14.2 Safe cleanup

Preview first; `--dry-run` prints the exact removal plan and changes nothing.
Protected images and volumes are never listed for removal.

```bash
# Safe default: stopped NukeLab service containers, engine builder cache, and
# unprotected/unused dangling images. No volumes are touched.
./nukelabctl clean --dry-run
./nukelabctl clean              # applies the default plan after confirmation

# Apply only the builder-cache scope without a prompt
./nukelabctl clean --scope build-cache --yes

# Individual opt-in scopes (repeatable or comma-separated)
./nukelabctl clean --scope dangling-images --dry-run
./nukelabctl clean --scope old-tags --dry-run
./nukelabctl clean --scope orphans --dry-run
```

Every destructive run prints the plan and requires typing `yes` unless `--yes`
is supplied. `dangling-images`, `old-tags`, and `orphans` require reachable
database metadata so approved revisions and user volumes can be verified; they
fail closed when the database is unavailable. Never use
`docker system prune -a --volumes`, `docker volume prune`, or
`docker image prune -a`: those commands ignore NukeLab labels, database
records, environment templates, and rollback/recovery references and can
destroy user data or images required to recreate servers. Do not delete
volumes by hand to reclaim space; review dormant volumes in
`./nukelabctl storage` (and the owner's volume view), confirm no server, job,
backup, or recovery operation needs the data, and remove them through the
supported volume workflow.

For logs, review usage before removing anything; optional journal cleanup is
operator-approved and separate from NukeLab data:

```bash
journalctl --disk-usage
sudo journalctl --vacuum-time=14d   # or: --vacuum-size=500M
```

Sparse files and overlay layers can make apparent sizes differ substantially
from allocated disk usage; trust filesystem `used`/`available` values from the
storage report before deciding what to reclaim. Default `./nukelabctl doctor`
warns when the project filesystem has less than 5 GB free, and
`./nukelabctl doctor --post-upgrade` verifies the deployed stack read-only; run
it after production cleanup to confirm the deployment remains green.

### 14.3 Orphan detection and remediation

`storage` and `clean --scope orphans --dry-run` report NukeLab-labeled
containers and volumes whose server, job, launch, or volume IDs are absent
from the database. The default is report-only. Explicit cleanup requires
`--scope orphans` plus confirmation (or `--yes` for scripts), and only removes
stopped orphan containers and orphan volumes not in use by a non-orphan
container; running orphans, in-use orphan volumes, and recovery-referenced
resources remain report-only. Before confirming, inspect
`Administration → Recovery Operations` (`/admin/operations`) to verify no
recovery row needs the resource; never delete containers, volumes, or journal
rows that protect `recovery_required` work. If the database is stopped or
unreachable, orphan detection reports unavailable and cleanup refuses to run.

## Retaining captured environment artifacts

Environment exports describe approved artifacts and logical data mounts; they do
not contain image bytes, variable values or user-volume data. Local-only
recreation requires the exact images to remain on the original engine and a
matching approved revision on this installation. Pruning those images can make a
recorded launch unavailable for recreation even though its history/export remains
readable.

Registry-verified revisions can use the exact approved platform digest and, under
`on_demand`, pull that digest if it is absent locally. `preload_only` deliberately
refuses that pull. Retain required local-only images and immutable toolchain
caches; inspect overall storage usage before cleanup. Automatic cache garbage
collection is not implemented.

Recreation fails explicitly for unavailable artifacts rather than substituting a
newer tag. Revoking a revision or disabling its approved environment prevents new
recreation while preserving recorded history. An earlier preview is advisory;
current approval, access, quota, credits, capacity and explicit volume selections
are checked again when work is submitted. A manifest does not restore data: use
only supported verified recovery procedures, and never treat an export as a data
backup.
