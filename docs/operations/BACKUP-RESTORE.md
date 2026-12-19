# Backup & Restore Guide

> **Scope:** PostgreSQL database backup, restore, and disaster recovery for NukeLab  
> **Tables:** Includes partitioned time-series tables (`activity_logs`, `server_metrics`, `request_metrics`)

---

## Quick Reference

```bash
# Full backup (schema + data + partitions)
./nukelabctl backup

# Restore from backup (drops and recreates the database — asks for
# confirmation; pass --yes to skip the prompt, e.g. in scripts)
./nukelabctl restore backups/nukelab_backup_YYYYMMDD_HHMMSS.sql

# Verify after restore
./nukelabctl exec backend python scripts/db_profiler.py table-sizes
./nukelabctl exec backend python scripts/db_profiler.py partitions --table activity_logs
```

---

## 1. Backup Strategies

### 1.1 Full Logical Backup (Recommended for < 100 GB)

Uses `pg_dump` — includes schema, partitions, extensions, and data.

```bash
# Full backup (postgres container must be running)
# Using nukelabctl:
./nukelabctl backup

# Or directly with your container engine:
docker exec -i nukelab-postgres pg_dump \
  -U nukelab -d nukelab --clean --if-exists --create \
  > nukelab-backup-$(date +%Y%m%d).sql
```

**What `--clean --if-exists` does:** Adds `DROP IF EXISTS` before `CREATE`, so restore is idempotent.

**Verification:**

```bash
# Check file size
ls -lh nukelab-backup-*.sql

# Count tables in backup
grep -c "^CREATE TABLE" nukelab-backup-*.sql

# Verify a dump written by ./nukelabctl backup against its sha256 sidecar
(cd backups && sha256sum -c nukelab_backup_YYYYMMDD_HHMMSS.sql.sha256)
```

### 1.2 Partial Backup (Recent Partitions Only)

For large datasets, back up only recent partitions + full schema.

```bash
BACKUP_FILE="nukelab-recent-$(date +%Y%m%d).sql"

# 1. Schema only (parent tables, extensions, indexes)
docker exec -i nukelab-postgres pg_dump \
  -U nukelab -d nukelab --schema-only > "$BACKUP_FILE"

# 2. Append recent partitions (last 3 months)
THIS_MONTH=$(date +%Y%m)
for m in 0 1 2; do
  ym=$(date -d "+$m month" +%Y%m)
  for table in activity_logs server_metrics request_metrics; do
    part="${table}_y${ym:0:4}m${ym:4:2}"
    echo "-- Backing up partition: $part" >> "$BACKUP_FILE"
    docker exec -i nukelab-postgres pg_dump \
      -U nukelab -d nukelab \
      --data-only --table="$part" >> "$BACKUP_FILE"
  done
done

# 3. Append non-partitioned tables
for tbl in users servers volumes shared_workspaces notifications; do
  docker exec -i nukelab-postgres pg_dump \
    -U nukelab -d nukelab \
    --data-only --table="$tbl" >> "$BACKUP_FILE"
done
```

### 1.3 Continuous Archive (WAL Archiving)

For point-in-time recovery (PITR), enable WAL archiving in `compose.yml`:

```yaml
# In compose.yml, postgres service command:
- -c
- archive_mode=on
- -c
- archive_command='cp %p /backups/wal/%f'
- -c
- wal_level=replica
```

**Storage requirement:** WAL files are ~16 MB each. A busy system generates ~1 GB/hour.

---

## 2. Restore Procedures

### 2.1 Full Restore (Existing Host)

`./nukelabctl restore` drops and recreates the database with `WITH (FORCE)`,
restores the dump, and stamps the current image's Alembic head.

Before replacing an existing database, choose a recovery point that accounts
for writes made after the backup. Close ingress, persist maintenance, and stop
Celery worker and Beat before restoring. Keep PostgreSQL and the backend
container available for the restore. `restore` uses the backend image for the
Alembic stamp, so it must recognize the revision being restored.

```bash
# Restore the selected dump after the recovery and service checks above.
./nukelabctl restore backups/nukelab_backup_YYYYMMDD_HHMMSS.sql
```

Use `--stamp <previous-revision>` when restoring an approved pre-migration
checkpoint, using the Alembic revision recorded with it. Verify local readiness
before reopening ingress. For a rollback on a compatible live schema, retain
live data and use the image-only
[production rollback procedure](PRODUCTION-DEPLOYMENT.md#rollback-runbook).

### 2.2 Restore to a New Host (Migration)

```bash
# 1. Install the stack and start it with the same pinned release
./nukelabctl start

# 2. Copy the dump to the new host, then restore it
./nukelabctl restore backups/nukelab_backup_YYYYMMDD_HHMMSS.sql

# 3. Ensure partitions exist for the current month
./nukelabctl exec backend python scripts/db_profiler.py ensure-partitions --months-ahead 3

# 4. Restart and verify
./nukelabctl restart
```

The restore command creates the database and applies the current image's
Alembic head, so do not pre-create the database/user with `POSTGRES_*` values.

### 2.3 Partial Restore (Single Table Recovery)

```bash
# Extract a single table from the backup
sed -n '/^CREATE TABLE activity_logs/,/^CREATE TABLE /p' nukelab-backup.sql > activity_logs_schema.sql

# Restore just that table
docker exec -i nukelab-postgres psql -U nukelab -d nukelab < activity_logs_schema.sql
```

---

## 3. Partition-Specific Considerations

### 3.1 Partition Restore Order

PostgreSQL requires the **parent table** to exist before any child partitions can be restored.

`pg_dump --clean --if-exists` handles this automatically — it creates parent tables first, then partitions. But if you're doing manual restores, follow this order:

```sql
-- 1. Parent table (with PARTITION BY)
CREATE TABLE activity_logs (
    id UUID NOT NULL,
    actor_id UUID,
    ...
    created_at TIMESTAMP NOT NULL,
    PRIMARY KEY (id, created_at)
) PARTITION BY RANGE (created_at);

-- 2. Extensions
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

-- 3. Indexes (inherited by partitions)
CREATE INDEX ix_activity_logs_created_at ON activity_logs (created_at);

-- 4. Partitions
CREATE TABLE activity_logs_y2026m06 PARTITION OF activity_logs
    FOR VALUES FROM ('2026-06-01') TO ('2026-07-01');

-- 5. Data
INSERT INTO activity_logs (...) VALUES (...);
```

### 3.2 Detached Partitions

If you previously ran `db_profiler.py drop-old` and detached partitions, those partition tables are **not** in `pg_dump` output unless you explicitly back them up.

```bash
# List detached partitions (orphaned tables)
# (Piping stdin to a container requires direct docker/podman exec)
docker exec -i nukelab-postgres psql -U nukelab -d nukelab -c "
SELECT relname FROM pg_class WHERE relkind = 'r'
AND relname LIKE 'activity_logs_y%';
"

# Back up detached partitions separately
for part in activity_logs_y2025m01 activity_logs_y2025m02; do
  docker exec -i nukelab-postgres pg_dump \
    -U nukelab -d nukelab --data-only --table="$part" >> detached_partitions.sql
done
```

---

## 4. Automated Backups

### 4.1 Host Cron or systemd Timer

The supported backup entry point is `./nukelabctl backup`, which writes to the
repository's `backups/` directory through the running Postgres container. Run it
from a host timer, not from a Celery task. Shipped units live in
`scripts/systemd/`; installing them is a one-time operator step on the host:

```bash
# systemd (preferred): edit the WorkingDirectory=/opt/nukelab placeholder in
# the unit to your checkout path, and uncomment
# Environment=NUKELAB_BACKUP_STATUS_DIR=<node-exporter textfile dir> in the
# service if you want the nukelab_backup_last_success gauge (without it the
# NukeLabBackupStale alert has no series and never fires). For the cron.d
# variant, prefix NUKELAB_BACKUP_STATUS_DIR=... on the command line likewise.
cp scripts/systemd/nukelab-backup.service \
   scripts/systemd/nukelab-backup.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now nukelab-backup.timer

# cron.d alternative:
cp scripts/systemd/nukelab-backup.cron /etc/cron.d/nukelab-backup
chmod 644 /etc/cron.d/nukelab-backup
```

Both variants run daily (`./nukelabctl backup --retention-days 30`; the timer
adds up to 1h of randomized delay). Each run verifies the dump before
recording success: the plain-SQL `pg_dump` header must be present, and a
`sha256sum` sidecar (`<dump>.sha256`, recorded by basename) must pass
`sha256sum -c`. A verified run always writes the success epoch to
`backups/.last-backup-success`; when `NUKELAB_BACKUP_STATUS_DIR` points at a
node-exporter textfile collector directory it also writes the
`nukelab_backup_last_success` gauge there, which drives the
`NukeLabBackupStale` alert (see [monitoring](../architecture/MONITORING.md#alertmanager-optional)).

Copy completed dumps off-host with your normal backup tooling. A database dump
inside the same host failure domain is not sufficient disaster recovery.

### 4.2 Retention

`./nukelabctl backup` writes `backups/nukelab_backup_*.sql` (plus its
`.sha256` sidecar); pre-migration snapshots are `backups/pre-migrate-*.dump`.
Pass `--retention-days N` to prune after a verified backup: routine and
pre-migration backups older than `N` days are deleted (a dump's `.sha256`
sidecar goes with it, and only file names are logged). The newest backup by
modification time is never deleted, and backups within retention — including
pre-migration snapshots — are kept. Retain both patterns and keep an off-host
copy:

```bash
# Example: keep the last 30 days of routine and pre-migration backups
./nukelabctl backup --retention-days 30
```

User-volume recovery retention is separate and controlled by
`VOLUME_BACKUP_RETENTION_DAYS` and `VOLUME_BACKUP_MAX_PER_VOLUME` in
`.env.example`.

---

## 5. Verification Checklist

After any restore, verify:

- [ ] `./nukelabctl exec backend python scripts/db_profiler.py table-sizes` shows expected tables
- [ ] `./nukelabctl exec backend python scripts/db_profiler.py partitions --table activity_logs` shows partitions
- [ ] Admin monitoring endpoint shows healthy partitions: `curl -s -H "Authorization: Bearer $ADMIN_TOKEN" http://localhost:8080/api/admin/health/monitoring | jq '.system.services.partitions.status'`
- [ ] `./nukelabctl exec backend alembic current` shows the current head
- [ ] Application starts without errors
- [ ] Login works (verifies users table)
- [ ] Server list loads (verifies servers + cache)

---

## 6. Disaster Recovery Scenarios

| Scenario | Recovery Time | Procedure |
|---|---|---|
| Accidental `DELETE` without `WHERE` | Minutes | Restore from last night's backup |
| Corrupted partition | Minutes | Drop partition, restore from backup |
| Full database loss | 10–30 min | Full restore from backup + restart services |
| Host failure | 30–60 min | Restore backup to new host, update DNS |
| Ransomware / encryption | 30–60 min | Restore from off-site backup |

---

## 7. Storage Requirements

| Data Size | Backup File Size | Storage (30 days retention) |
|---|---|---|
| 1 GB | ~200 MB | ~6 GB |
| 10 GB | ~2 GB | ~60 GB |
| 100 GB | ~20 GB | ~600 GB |
| 1 TB | ~200 GB | ~6 TB |

**Tip:** Use `pg_dump --format=custom` + `pg_restore` for large databases. Custom format is compressed and supports parallel restore.

```bash
# Custom format (compressed)
docker exec -i nukelab-postgres pg_dump -U nukelab -d nukelab -Fc > backup.dump

# Parallel restore (4 jobs)
docker exec -i nukelab-postgres pg_restore -U nukelab -d nukelab -j 4 < backup.dump
```

## Private user-volume recovery

The Volumes page provides owner backup history and restoration into a **new private
volume**. Sources must be private, unassociated with any workspace, and detached
from every runtime container, including stopped or unmanaged containers. Stop and
remove attachments explicitly before requesting a backup. Capture never changes
source permissions. Shared/live backups, archive upload/download and remote backup
storage are outside this workflow.

Recovery is disabled until both storage paths in [`.env.example`](../../.env.example)
are configured and the trusted helper image is available. Release images are
published as `ghcr.io/nukehub-dev/nukelab-volume-helper:<version>` and tagged
`latest`; a pull-based deployment can set `VOLUME_BACKUP_HELPER_IMAGE` to that
image and run `./nukelabctl pull` (or `update`). For a local source build, build
the helper using
[the helper instructions](../../services/volume-helper/README.md). Provision
an absolute artifact directory owned by UID/GID 65532 with mode `0700`; configure
`VOLUME_BACKUP_HOST_PATH` as its daemon-host path and
`VOLUME_BACKUP_STORAGE_PATH` as the path inside API and worker containers. These
must name the same bind mount. API, worker and scheduler receive the configuration
through Compose. The service resolves the helper to a local immutable image ID;
it never pulls an image during admission. Rootless runtimes must map the storage
ownership correctly for container UID 65532.

API and worker containers may bind the private backup storage root itself; those
trusted platform mounts are not treated as workload attachments. User runtime
containers that mount the volume, or a parent/child path aliasing it, still block
backup and deletion. Artifact cleanup also ignores the platform storage-root bind,
so retained and corrupted backups remain deletable through the owner API.

Storage admission reserves conservative archive and staging space against owner,
global and physical-free-space limits before work begins. The estimate includes
three copies of the bounded logical input plus per-member overhead; a source's
configured size limit can therefore require a larger owner budget even when its
current contents are small. Defaults and limits are documented in `.env.example`.
Incomplete artifacts cannot be restored. Completed copies expire under the
configured retention policy; active or uncertain restores pin the archive.

A restore reserves ordinary volume quota immediately. Its new volume remains
inaccessible until archive validation and runtime completion are verified. A
failed destination remains protected and can be explicitly deleted; it is never
published as a complete restore. Completed copies remain available after source
volume deletion. Account deletion requires cleanup of volumes, servers, backups
and outstanding recovery operations first.

Pending work survives broker delivery failure and is scanned for redelivery.
Backup and restore execution refreshes the fenced operation heartbeat. A worker
that dies after claiming a `delete:<uuid>` artifact cleanup leaves the row in
`deleting`; the durable dispatcher does not blindly retry it. A bounded
maintenance pass clears the claim only after the claimant is proven stopped, then
rechecks workload mounts and either removes the artifact or records
`delete_failed`. Proof-backed completion is applied by the recovery reconciler
only after completion metadata, archive checksum and helper termination are
verified. A `restoring` destination is
activated from the verified metadata; an already-active destination must match the
recorded size. The volume service still owns the completion primitive.

`recovery_required` means runtime termination or cleanup could not be proved.
Retain the artifact, destination and operation guard while investigating. Admin →
Recovery Operations can rerun the read-only inspector and reconcile only a
proof-backed outcome; volume success still completes through the recovery
service's artifact hooks, and the console never activates a destination itself. An
ambiguous result returns conflict and changes nothing. There is no force path,
admin cancel/retry, TTL takeover or automatic source stop. Do not clear guards,
delete operation rows, reuse helper names or treat elapsed time as proof of
termination. Stop and inspect the operation-labelled helper and verify
attachments/storage before any operator repair. Owners receive deduplicated
attention/completion notices after an applied transition, plus a bounded daily
reminder while work remains unresolved. See
[recovery operations](OPERATIONS.md#11-recovery-operations-and-upgrades).

These local recovery copies share the host's failure domain. Keep database
backups and an independently managed off-host storage backup policy as well.
