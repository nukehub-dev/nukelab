# Production Deployment Guide

## Multi-user resource isolation with cgroup limits, lxcfs, and storage quotas

This guide covers configuring NukeLab for production environments where users must see and be constrained by their allocated resource plans (CPU, memory, disk).

---

## Table of Contents

1. [Overview](#overview)
2. [Prepare the production environment](#prepare-the-production-environment)
3. [Deploying from the GitHub Container Registry](#deploying-from-the-github-container-registry)
4. [Upgrade runbook](#upgrade-runbook)
5. [Private volume recovery](#private-volume-recovery)
6. [Batch job rollout](#batch-job-rollout)
7. [Rollback runbook](#rollback-runbook)
8. [Cgroup Controllers](#cgroup-controllers)
9. [lxcfs (Cgroup-Aware /proc)](#lxcfs)
10. [Storage Quotas](#storage-quotas)
11. [Docker vs Podman](#docker-vs-podman)
12. [Verification](#verification)
13. [Troubleshooting](#troubleshooting)
14. [Traefik Security Hardening](#traefik-security-hardening)
15. [Quick Production Checklist](#quick-production-checklist)

---

## Prepare the production environment

Start from `.env.example`, but do not deploy its development defaults. At
minimum set:

```env
APP_ENV=production
DEV_MODE=false
APP_URL=https://lab.example.com
CORS_ORIGINS=https://lab.example.com
SESSION_SECURE=true
AUTO_CREATE_TABLES=false
DB_SCHEMA_GUARD=auto
JWT_SECRET=<strong-random-secret>
SESSION_SECRET=<strong-random-secret>
DATABASE_PASSWORD=<strong-database-password>
```

Remove or rotate the development admin credentials and initialize the user-auth
signing keys with `./nukelabctl init-user-auth-keys` before opening the platform
to users. The dev admin (`DEV_ADMIN_USER` / `DEV_ADMIN_PASSWORD`) is only seeded
when `DEV_MODE=true`; do not enable it in production.

On a brand-new database, start the backend once and apply migrations before
exposing traffic:

```bash
./nukelabctl start backend
./nukelabctl db-migrate
./nukelabctl restart
```

A fresh `DEV_MODE=false` install has no administrator. After the backend is
running, create the first one with a one-off command and change its password
after the first login:

```bash
./nukelabctl shell backend
python - <<'PY'
import asyncio
import getpass

from sqlalchemy import select

from app.api.auth import get_password_hash
from app.db.session import AsyncSessionLocal
from app.models.user import User

async def main() -> None:
    username = input("Admin username: ").strip()
    email = input("Admin email: ").strip()
    password = getpass.getpass("Admin password: ")
    async with AsyncSessionLocal() as db:
        if await db.scalar(select(User).where(User.username == username)):
            raise SystemExit("User already exists")
        db.add(
            User(
                username=username,
                email=email,
                password_hash=get_password_hash(password),
                role="admin",
                is_active=True,
                is_verified=True,
                nuke_balance=10000,
                daily_allowance=1000,
            )
        )
        await db.commit()
        print("Administrator created")

asyncio.run(main())
PY
```

See [USER-AUTH-KEYS.md](../security/USER-AUTH-KEYS.md) for key provisioning and
[ENV-VARS.md](../reference/ENV-VARS.md) for the full environment reference.

## Overview

NukeLab server containers enforce resource limits via Linux cgroups:

| Resource | Enforcement | Visibility (without lxcfs) | Visibility (with lxcfs) |
|----------|-------------|---------------------------|------------------------|
| **CPU** | `NanoCpus` (throttling) + `CpusetCpus` (pinning) | Host CPUs | Allocated CPUs only |
| **Memory** | `Memory` + `MemorySwap` | Host RAM | Allocated RAM only |
| **Disk** | `StorageOpt` (XFS/ZFS/Btrfs) | Host disk | Host disk (use quotas) |

**Key insight:** Cgroups *enforce* limits but `free`/`top`/`nproc` read `/proc` which shows host values by default. **lxcfs** virtualizes `/proc` to show cgroup-aware values.

## Deploying from the GitHub Container Registry

By default, production deploys build the backend and frontend images from source
on the host. You can switch to pulling pre-built images from the GitHub
Container Registry instead:

1. Ensure the deploy host can read packages from `ghcr.io/nukehub-dev`.
   The packages are public on GitHub; if your host requires authentication,
   log in first:

   ```bash
   podman login ghcr.io   # or docker login ghcr.io
   ```

2. Pin the version you want to deploy using `NUKELAB_VERSION` in `.env`, or
   set `NUKELAB_IMAGE_TAG` to the desired registry tag. See `.env.example`
   for the full description of both variables.

3. Run the normal lifecycle commands. `nukelabctl` detects the pin and pulls
   the tagged `ghcr.io/nukehub-dev/nukelab-backend` and `-frontend` images
   instead of rebuilding:

   ```bash
   ./nukelabctl start
   ./nukelabctl update
   ```

   To force a source rebuild even in pull mode, use:

   ```bash
   ./nukelabctl update --build
   ```

4. Follow the [rollback runbook](#rollback-runbook) to return to a verified
   previous release.

For host and Docker storage visibility and safe cleanup, use
`./nukelabctl storage [--json]` and `./nukelabctl clean --dry-run`; see
[Storage visibility, cleanup, and orphan reporting](OPERATIONS.md#14-storage-visibility-cleanup-and-orphan-reporting).
Never use blanket `docker system prune -a --volumes`, `docker volume prune`,
or `docker image prune -a` on a NukeLab host: those commands bypass approved
environment revisions, template images, rollback references, and user-volume
protection.

When neither variable is pinned, deploys keep the source-build behavior.

---

## Upgrade runbook

**Preferred path:** `./nukelabctl upgrade --target-version <target>` runs
this procedure as a detached, resumable controller job (preflight → stage →
drain → barrier → checkpoint → migrate → readiness → open) with a durable
record under `/var/backups/nukelab/upgrades/`; `--dry-run` previews it
without mutation, `--prepare` captures the running previous-release identity
and site-overlay snapshot before target edits, `--status` shows progress,
`--resume` continues after agreement checks, and `--rollback` performs the
image-only rollback below. The record captures the running backend
`APP_VERSION`, service image IDs/refs/digests, effective config file hashes,
the active `COMPOSE_OVERLAYS` list, and private redacted copies/hashes of the
active overlays; disagreements between `.env` pins and the running stack are
recorded and the running identity wins. The manual procedure that follows
remains the reference for the exact guarantees, gates, and stop conditions
the controller implements, and the fallback if the controller cannot run.

Use this procedure for a pinned upgrade where the deployed and candidate
images use the same Alembic head. Keep ingress closed until local readiness
passes. For a release that changes the schema, use its reviewed migration
procedure and compatibility checks. Use the Compose version verified in the
release rehearsal. Run the whole cutover from one shell so the resolved Compose
command and recorded variables stay in scope.

**Stop conditions.** Do not open ingress when a stop, drain, checkpoint or local
verification step fails, or when a required observation is unavailable. A failed
checkpoint also prevents candidate creation. Never recreate PostgreSQL, Redis or
PgBouncer; their original container identities must survive the cutover. Do not
run `./nukelabctl restart` or `./nukelabctl start` during this window: both can
start Traefik and the frontend before the local gate passes.

### Resolve one Compose command

Every manual Compose command and every `nukelabctl` invocation in this window
must use the same project, env file and file list. Commands such as `status`,
`doctor` and `db-migrate` restore the file list from `.nukelab-state.sh` when
available. `update` resolves it from the current environment and overlay
settings, which must yield the same list. All honor a `COMPOSE` base command.

```bash
cd /srv/nukelab
set -euo pipefail
export CONTAINER_ENGINE=docker
export COMPOSE_PROJECT_NAME=nukelab
export NUKELAB_COMPOSE_BASE="docker compose --env-file .env --project-name nukelab"
COMPOSE=(--env-file .env --project-name nukelab)
if [ -f .nukelab-state.sh ]; then
    source ./.nukelab-state.sh
    COMPOSE+=("${NUKELAB_COMPOSE_ARGS[@]}")
fi
```

The exports keep `nukelabctl` on the Docker engine and on the same project as
the manual command. The blocks assume this dedicated shell with
`set -euo pipefail`, so an unhandled failure stops the cutover. If
`.nukelab-state.sh` is missing, build the array from the base and the files used
at the last start, for example:

```bash
COMPOSE=(--env-file .env --project-name nukelab \
  -f compose.yml -f compose.pgbouncer.yml -f site/production.yml)
```

`nukelabctl` must resolve the same list from `PGBOUNCER_ENABLED` and
`COMPOSE_OVERLAYS` when no state file exists. If the effective file list changed
since the last start, finish that change in a separate window before beginning;
do not change `.env`, the project name, or the file list during the cutover.

Confirm that the manual and `nukelabctl` paths target the same stack:

```bash
docker compose "${COMPOSE[@]}" config --quiet
docker compose "${COMPOSE[@]}" config --format json | jq -e '.name == "nukelab"' > /dev/null
[ "${NUKELAB_PROJECT_NAME:-nukelab}" = "nukelab" ]
printf 'docker compose '; printf '%q ' "${COMPOSE[@]}"; echo
docker inspect -f '{{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.project.config_files"}}' nukelab-postgres
```

`config` must render, its `name` must equal `nukelab`, and the recorded state
project (when present) and `-f` list must match the running PostgreSQL
container's Compose labels. `./nukelabctl status` must list the same containers.
If any of these do not agree, stop before downtime and repair the configuration.

`nukelabctl` does not accept the array. Prefix each command with the shared base
so it appends the same restored file list:

```bash
COMPOSE="$NUKELAB_COMPOSE_BASE" ./nukelabctl status
```

### Set the release inputs

Use the verified deployed version, the candidate release version, and the
shared Alembic revision confirmed by the release rehearsal. Enter versions
without a leading `v`:

```bash
read -r -p 'Deployed release version: ' PREVIOUS_RELEASE
read -r -p 'Candidate release version: ' TARGET_RELEASE
read -r -p 'Shared Alembic revision: ' SHARED_ALEMBIC_REVISION
[[ "$PREVIOUS_RELEASE" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
[[ "$TARGET_RELEASE" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
[ -n "$SHARED_ALEMBIC_REVISION" ]
```

### Stage the candidate and run live preflight

1. Capture the running previous release and overlay snapshot before editing
   `.env` or any site overlay. The controller records the effective running
   identities from the containers and rendered Compose, plus the active
   `COMPOSE_OVERLAYS` files, and records any disagreement with `.env` pins:

   ```bash
   RECORD_DIR="/var/backups/nukelab/upgrades/2.6.0-$(date -u +%Y%m%dT%H%M%SZ)"
   COMPOSE="$NUKELAB_COMPOSE_BASE" ./nukelabctl upgrade --prepare \
       --record-dir "$RECORD_DIR" \
       --target-version "$TARGET_RELEASE" \
       --previous-version "$PREVIOUS_RELEASE" \
       --expected-revision "$SHARED_ALEMBIC_REVISION"
   ```

   `--prepare` does not stop or restart anything. It writes a private record
   containing the previous release, image IDs/refs/digests, config/overlay
   hashes and redacted overlay copies; literal secret values are redacted and
   a redacted snapshot must be restored manually before an image-only rollback.
   If `.env` or an overlay was already pre-edited to the target, the running
   identity is still recorded as previous and the pin disagreement is logged.

2. Stage the candidate images without restarting anything and without writing
   target pins into `.env` before the previous capture. Use process environment
   overrides for tag pins:

   ```bash
   NUKELAB_VERSION="$TARGET_RELEASE" NUKELAB_IMAGE_TAG="$TARGET_RELEASE" \
     COMPOSE="$NUKELAB_COMPOSE_BASE" \
     ./nukelabctl --skip-port-check update
   ```

   For a digest-pinned deployment, update the site overlay to the verified
   candidate image digests (or append a candidate overlay via
   `COMPOSE_OVERLAYS`) after `--prepare` captured the previous overlay, then
   stage with the same `update` command. `--skip-port-check` is required because
   the old stack legitimately owns 8080/8443 during staging. `update` only
   pulls or builds and verifies that the pinned candidate images are present and
   the effective configuration renders; it never recreates containers. Use
   `update --build` when the site builds its own images. When it prints
   `Update complete! Run './nukelabctl restart' to apply changes.`, **do not
   run `restart`**: continue with preflight and either resume the prepared
   controller record (`./nukelabctl upgrade --resume --record-dir "$RECORD_DIR"`)
   or the targeted commands below. A manual fallback that writes target pins
   to `.env` before running must still preserve the old overlay snapshot; the
   controller records `.env` pins separately from running identities and
   refuses image-only rollback when the overlay still pins candidate digests.

3. Run the read-only preflight while the old stack is live:

   ```bash
   COMPOSE="$NUKELAB_COMPOSE_BASE" \
       ./nukelabctl doctor --pre-upgrade --expected-version "$TARGET_RELEASE"
   ```

   Preflight requires pinned effective references and locally present images for
   backend, frontend, celery-worker and celery-beat, one backend image ID across
   backend, worker and Beat, the backend's baked `APP_VERSION` matching
   `TARGET_RELEASE`, the current schema revision known to the candidate, the
   effective proxy configuration, and a clear live-work guard. It reports for
   each app service the effective image reference and the active Compose/overlay
   file that supplied it; on a version or digest mismatch it names the expected
   version, observed baked version/label, effective reference and source overlay
   so the operator updates the candidate overlay rather than only `.env`. It
   accepts the frontend when its `org.opencontainers.image.version` label
   matches the requested release. For an unlabeled image, the expected-version
   tag in the effective frontend repository must resolve locally to the same
   image ID. This applies to tagged and digest-pinned references. A conflicting
   label fails preflight even when the local tag matches. A legacy
   worker-session `SESSION_SECRET` overlay produces an advisory warning because
   the release Compose already supplies the key to backend, worker and Beat;
   remove that overlay manually only after worker heartbeat and Beat checks pass.

   Confirm the reported current revision and candidate Alembic head both
   equal `SHARED_ALEMBIC_REVISION` before continuing.

4. The controller's `--dry-run` is mutation-free and evaluates the same
   effective references and overlay provenance; use it to preview an upgraded
   configuration or to confirm an offending overlay is identified before
   downtime.

5. Drain the reported work. Stop user servers and new submissions through the
   normal product controls, let queued launches, batch jobs, backups and restores
   reach terminal state, and rerun the preflight until the live-work guard
   reports zeros. Do not delete rows, guards or containers to force a drain. A
   required observation that is unavailable fails the preflight; stop.

### Enter maintenance, close ingress, stop the old application services

1. Persist maintenance while the old backend is still running:

   ```bash
   docker compose "${COMPOSE[@]}" exec -T backend python - <<'PY'
   import asyncio

   from app.db.session import AsyncSessionLocal
   from app.services.setting_service import SettingService


   async def main() -> None:
       async with AsyncSessionLocal() as db:
           await SettingService(db).save_maintenance(
               True, "Deployment maintenance"
           )


   asyncio.run(main())
   PY
   ```

   Confirm the persisted value with the PostgreSQL container's own credentials:

   ```bash
   maintenance=$(docker compose "${COMPOSE[@]}" exec -T postgres sh -c \
     'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT value FROM system_settings WHERE key = \$\$maintenance_mode\$\$"')
   [ "$maintenance" = "true" ] || {
       echo "maintenance was not persisted: ${maintenance:-unavailable}" >&2
       exit 1
   }
   ```

2. Close ingress explicitly, then stop the old application services:

   ```bash
   docker compose "${COMPOSE[@]}" stop -t 30 traefik
   docker compose "${COMPOSE[@]}" stop -t 30 frontend
   docker compose "${COMPOSE[@]}" stop -t 60 celery-beat celery-worker
   docker compose "${COMPOSE[@]}" stop -t 60 backend
   ```

   Stopping the old frontend is required so local verification runs without it;
   do not start it again until the local gate passes.

3. Verify stopped and retained services. This is a required gate; if the
   observation is unavailable or a service is in an unexpected state, stop:

   ```bash
   running=$(docker compose "${COMPOSE[@]}" ps --status running --services)
   for service in backend celery-worker celery-beat frontend traefik; do
       if grep -qx "$service" <<< "$running"; then
           echo "required stop failed: $service is still running" >&2
           exit 1
       fi
   done
   retained=(postgres redis)
   if docker compose "${COMPOSE[@]}" config --services | grep -qx pgbouncer; then
       retained+=(pgbouncer)
   fi
   for service in "${retained[@]}"; do
       if ! grep -qx "$service" <<< "$running"; then
           echo "required service is not running: $service" >&2
           exit 1
       fi
   done
   ```

   PostgreSQL, Redis and PgBouncer must remain running in their original
   containers. Do not run `down`, `restart`, `up` without explicit service names,
   or any command that removes containers.

4. Recheck the drain after the admission barrier with the shipped guard:

   ```bash
   COMPOSE="$NUKELAB_COMPOSE_BASE" \
       ./nukelabctl doctor --pre-upgrade --expected-version "$TARGET_RELEASE"
   ```

   Maintenance enabled is expected and reported as a warning. Any required
   failure, or an unavailable observation, stops the procedure with ingress
   closed.

### Capture and verify the PostgreSQL checkpoint

Take this checkpoint before any candidate writer starts. The migration in the
next step uses `--no-backup`; this verified dump is its explicit prerequisite.

1. Record the baseline revision and refuse an unexpected schema:

   ```bash
   REVISION=$(docker compose "${COMPOSE[@]}" exec -T postgres sh -c \
     'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT version_num FROM alembic_version"' \
     | tr -d '[:space:]')
   [ "$REVISION" = "$SHARED_ALEMBIC_REVISION" ] || {
       echo "schema revision is ${REVISION:-unavailable}, expected $SHARED_ALEMBIC_REVISION" >&2
       exit 1
   }
   ```

2. Dump with the shipped PostgreSQL path (the same
   `docker compose exec postgres pg_dump` path used by `./nukelabctl backup` and
   the automatic `db-migrate` snapshot) and protect the file:

   ```bash
   umask 077
   install -d -m 700 backups
   CHECKPOINT="backups/pre-migrate-${PREVIOUS_RELEASE}-${REVISION}-$(date -u +%Y%m%dT%H%M%SZ).dump"
   if ! docker compose "${COMPOSE[@]}" exec -T postgres \
       sh -c 'pg_dump -U "$POSTGRES_USER" "$POSTGRES_DB"' > "$CHECKPOINT"; then
       rm -f "$CHECKPOINT"
       echo "checkpoint dump failed; do not create the candidate" >&2
       exit 1
   fi
   [ -s "$CHECKPOINT" ] || {
       rm -f "$CHECKPOINT"
       echo "checkpoint dump is empty; do not create the candidate" >&2
       exit 1
   }
   CHECKPOINT_SHA256=$(sha256sum "$CHECKPOINT" | awk '{print $1}')
   ```

   The shipped `nukelabctl backup` path writes plain SQL into a `.dump` file.
   `pg_restore --list` is only valid for custom-format archives, so verify this
   archive by loading it into a throwaway database with the matching PostgreSQL
   container. This proves the dump is readable without changing the production
   database:

   ```bash
   VERIFY_DB="nukelab_checkpoint_verify_$(date +%s)_$$"
   docker compose "${COMPOSE[@]}" exec -T postgres \
       sh -c 'createdb -U "$POSTGRES_USER" "$1"' sh "$VERIFY_DB"
   if ! docker compose "${COMPOSE[@]}" exec -T postgres \
       sh -c 'psql -U "$POSTGRES_USER" -d "$1" -v ON_ERROR_STOP=1 -q -f -' sh "$VERIFY_DB" \
       < "$CHECKPOINT" > /dev/null; then
       docker compose "${COMPOSE[@]}" exec -T postgres \
           sh -c 'dropdb --if-exists -U "$POSTGRES_USER" "$1"' sh "$VERIFY_DB" || true
       echo "checkpoint verification failed; do not create the candidate" >&2
       exit 1
   fi
   docker compose "${COMPOSE[@]}" exec -T postgres \
       sh -c 'dropdb --if-exists -U "$POSTGRES_USER" "$1"' sh "$VERIFY_DB"
   ```

   If the site deliberately keeps custom-format archives instead,
   `pg_restore --list < "$CHECKPOINT"` is the equivalent readability check;
   restore those with `pg_restore` rather than `nukelabctl restore`.

3. Record the rollback inputs in a private directory (mode 700, files mode 600):

   ```bash
   umask 077
   RECORD_DIR="$HOME/.local/state/nukelab/upgrades/${TARGET_RELEASE}-$(date -u +%Y%m%dT%H%M%SZ)"
   install -d -m 700 "$RECORD_DIR"
   {
       printf 'release=%s\n' "$TARGET_RELEASE"
       printf 'previous_release=%s\n' "$PREVIOUS_RELEASE"
       printf 'previous_nukelab_version=%s\n' "${PREVIOUS_NUKELAB_VERSION:-unset}"
       printf 'previous_image_tag=%s\n' "${PREVIOUS_NUKELAB_IMAGE_TAG:-unset}"
       printf 'alembic_revision=%s\n' "$REVISION"
       printf 'checkpoint=%s\n' "$CHECKPOINT"
       printf 'checkpoint_sha256=%s\n' "$CHECKPOINT_SHA256"
       printf 'ingress_closed_utc=%s\n' "$(date -u +%FT%TZ)"
       printf 'previous_images:\n'
       docker compose "${COMPOSE[@]}" ps -a -q backend frontend celery-worker celery-beat \
           | xargs -r docker inspect --format '  name={{.Name}} image={{.Image}} ref={{.Config.Image}} container={{.Id}}'
       printf 'data_containers:\n'
       docker compose "${COMPOSE[@]}" ps -a -q postgres redis \
           | xargs -r docker inspect --format '  name={{.Name}} id={{.Id}}'
   } > "$RECORD_DIR/cutover.txt"
   chmod 600 "$RECORD_DIR/cutover.txt"
   cat "$RECORD_DIR/cutover.txt"
   ```

   Add PgBouncer to the data-container capture when it is enabled. The record
   must include the previous `NUKELAB_VERSION`/`NUKELAB_IMAGE_TAG` values and the
   previous image IDs; if the previous release has no surviving tag, those IDs
   are what you retag for rollback. Do not copy `.env` or any secret into the
   record.

   If any part of this step fails, stop. A failed checkpoint prevents candidate
   creation; leave ingress closed and maintenance enabled while you restore the
   old release or decide to roll back.

### Recreate the candidate backend, migrate, start worker and Beat

1. Recheck the checkpoint and the effective schema settings:

   ```bash
   [ -s "$CHECKPOINT" ] || { echo "checkpoint missing" >&2; exit 1; }
   printf '%s  %s\n' "$CHECKPOINT_SHA256" "$CHECKPOINT" | sha256sum -c -
   docker compose "${COMPOSE[@]}" config --format json \
       | jq -e '.services.backend.environment.AUTO_CREATE_TABLES == "false"' > /dev/null
   ```

2. Recreate only the candidate backend from its pinned local image. Do not pull,
   build, start dependencies or recreate data services:

   ```bash
   docker compose "${COMPOSE[@]}" up -d --wait --wait-timeout 180 --no-deps \
       --no-build --pull never --force-recreate backend
   ```

   Confirm the running container uses the candidate image, maintenance is still
   persisted, and schema creation is off:

   ```bash
   docker inspect nukelab-backend --format \
       '{{range .Config.Env}}{{println .}}{{end}}' | grep -qx 'AUTO_CREATE_TABLES=false'
   maintenance=$(docker compose "${COMPOSE[@]}" exec -T postgres sh -c \
       'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT value FROM system_settings WHERE key = \$\$maintenance_mode\$\$"')
   [ "$maintenance" = "true" ] || {
       echo "maintenance is not persisted for the candidate: ${maintenance:-unavailable}" >&2
       exit 1
   }
   ```

3. Run the shipped migration command with the earlier checkpoint as its
   prerequisite. The schema is already at the candidate head for this procedure:

   ```bash
   COMPOSE="$NUKELAB_COMPOSE_BASE" ./nukelabctl db-migrate --no-backup
   ```

   `db-migrate --no-backup` never takes its own dump. It is allowed only after
   the verified checkpoint above. If the command fails, or if you cannot prove
   the checkpoint exists and verifies, stop: do not start worker or Beat and do
   not open ingress.

4. Confirm the schema revision, then start only the candidate worker and Beat:

   ```bash
   revision=$(docker compose "${COMPOSE[@]}" exec -T postgres sh -c \
     'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT version_num FROM alembic_version"' \
     | tr -d '[:space:]')
   [ "$revision" = "$SHARED_ALEMBIC_REVISION" ] || {
       echo "schema revision is ${revision:-unavailable}, expected $SHARED_ALEMBIC_REVISION" >&2
       exit 1
   }
   docker compose "${COMPOSE[@]}" up -d --no-deps --no-build --pull never \
       --force-recreate celery-worker celery-beat
   ```

   Confirm the frontend and Traefik are still stopped, backend, worker and Beat
   share one image ID, and the data services still have their recorded container
   identities:

   ```bash
   running=$(docker compose "${COMPOSE[@]}" ps --status running --services)
   for service in frontend traefik; do
       if grep -qx "$service" <<< "$running"; then
           echo "ingress/frontend must stay stopped: $service is running" >&2
           exit 1
       fi
   done
   backend_image=$(docker inspect -f '{{.Image}}' nukelab-backend)
   for container in nukelab-celery-worker nukelab-celery-beat; do
       [ "$(docker inspect -f '{{.Image}}' "$container")" = "$backend_image" ] || {
           echo "image mismatch: $container" >&2
           exit 1
       }
   done
   docker compose "${COMPOSE[@]}" ps -a -q postgres redis \
       | xargs -r docker inspect --format '  name={{.Name}} id={{.Id}}'
   ```

   Compare the last output with the `data_containers` section of
   `$RECORD_DIR/cutover.txt`; the IDs must be identical. If a data service was
   recreated, stop with ingress closed and investigate before continuing.

### Pass the local readiness gate, then clear maintenance privately

1. Run local post-upgrade verification with the edge and frontend unavailable:

   ```bash
   DOCTOR_API_PROBE=local COMPOSE="$NUKELAB_COMPOSE_BASE" \
       ./nukelabctl doctor --post-upgrade --allow-maintenance --expected-version "$TARGET_RELEASE"
   ```

   Required services are PostgreSQL, Redis, backend, worker and Beat (plus
   PgBouncer when enabled). `--allow-maintenance` accepts the documented local
   `503 {"status":"maintenance"}` state. Worker readiness uses the current
   container, not a historical row:

   > A fresh running single-process `worker_heartbeats` row in the supported
   > journal schema must match the full container ID and `.State.StartedAt` of
   > the currently running `nukelab-celery-worker` container. A fresh row from
   > another container, an earlier start of the same container, a missing
   > identity, or an unregistered current worker fails the gate. Historical
   > fresh-looking rows are advisory only. The verifier applies the same rule
   > in local and public modes.

   If this gate fails, stop. Keep ingress closed, keep maintenance enabled, and
   fix or roll back before going further. If the only failure is that a
   just-started worker has not registered yet, wait within the verifier's
   freshness window and rerun the same command; never accept a row that does not
   match the current container and start time.

2. While ingress is still closed, clear maintenance through the same private
   setting path used to set it:

   ```bash
   docker compose "${COMPOSE[@]}" exec -T backend python - <<'PY'
   import asyncio

   from app.db.session import AsyncSessionLocal
   from app.services.setting_service import SettingService


   async def main() -> None:
       async with AsyncSessionLocal() as db:
           await SettingService(db).save_maintenance(False)


   asyncio.run(main())
   PY
   ```

   Each uvicorn worker has its own in-memory settings, so force-recreate only the
   backend and require an internal HTTP 200 `healthy` response within a bounded
   deadline:

   ```bash
   timeout 180 docker compose "${COMPOSE[@]}" up -d --no-deps --no-build \
       --pull never --force-recreate backend
   deadline=$(( $(date +%s) + 180 ))
   while :; do
       if timeout 10 docker compose "${COMPOSE[@]}" exec -T backend python -c \
           'import json, sys, urllib.request; r = urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=3); sys.exit(0 if r.status == 200 and json.load(r).get("status") == "healthy" else 1)' \
           > /dev/null 2>&1; then
           break
       fi
       [ "$(date +%s)" -lt "$deadline" ] || {
           echo "backend did not report healthy within 180s" >&2
           exit 1
       }
       sleep 2
   done
   ```

   Do not clear maintenance only through the admin UI or
   `PUT /api/system/config`: those update the worker that handled the request
   while the other uvicorn workers keep returning 503 until they are recreated.

3. Re-run local verification without `--allow-maintenance`, so lingering
   maintenance fails the gate:

   ```bash
   DOCTOR_API_PROBE=local COMPOSE="$NUKELAB_COMPOSE_BASE" \
       ./nukelabctl doctor --post-upgrade --expected-version "$TARGET_RELEASE"
   ```

   Ingress and the frontend stay stopped until this passes. If it fails, stop
   with ingress closed and choose rollback.

### Start the frontend and Traefik, then verify publicly

Only continue when both local verification commands in the previous section
exited `0` with ingress closed. Then:

1. Start the frontend explicitly from its pinned local image and wait for its own
   health check:

   ```bash
   docker compose "${COMPOSE[@]}" up -d --no-deps --no-build --pull never \
       --force-recreate frontend
   deadline=$(( $(date +%s) + 120 ))
   while :; do
       status=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' nukelab-frontend)
       [ "$status" = "healthy" ] && break
       [ "$(date +%s)" -lt "$deadline" ] || {
           echo "frontend is not healthy: ${status:-unavailable}" >&2
           exit 1
       }
       sleep 2
   done
   ```

   The frontend must still satisfy the release-evidence rule from the preflight.
   A running container alone is not release proof; if preflight was bypassed or
   the image was retagged, stop here with ingress still closed.

2. Start Traefik and verify the public path in the same guarded command. Keep
   this function available in the cutover shell for rollback.

   ```bash
   close_ingress() {
       local running
       if ! timeout 45 docker compose "${COMPOSE[@]}" stop -t 30 traefik \
           || ! running=$(timeout 15 docker compose "${COMPOSE[@]}" ps --status running --services traefik) \
           || [ -n "$running" ]; then
           echo "Could not confirm ingress is closed. Check Traefik and close ingress before continuing." >&2
           return 1
       fi
   }

   open_and_verify_ingress() {
       local expected_version="$1"
       if timeout 90 docker compose "${COMPOSE[@]}" up -d --no-deps --no-build --pull never \
           --force-recreate traefik \
           && COMPOSE="$NUKELAB_COMPOSE_BASE" \
               ./nukelabctl doctor --post-upgrade --expected-version "$expected_version"; then
           return 0
       fi

       if close_ingress; then
           echo "Public cutover failed. Traefik is stopped. Follow the rollback runbook." >&2
       fi
       return 1
   }

   open_and_verify_ingress "$TARGET_RELEASE"
   ```

   Public mode requires Traefik and the frontend, checks the API version over
   ingress, keeps the same worker identity rule, and verifies recovery rows and
   optional batch tables. The function returns zero only when startup and
   verification both pass. If either fails, it attempts to stop and confirm
   Traefik is stopped before returning nonzero.

   If the deployment previously used a worker-only Compose overlay to supply
   `SESSION_SECRET`, keep that overlay until this release is deployed and
   verified. Release Compose passes `SESSION_SECRET` to backend,
   `celery-worker` and `celery-beat`; preflight emits a legacy overlay
   advisory, and the overlay is removed manually only after the worker
   heartbeat and Beat presence checks pass. Transient first-connection resets are
   retried, and `DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS` (default `300`) bounds the
   whole run. A deployment without batch jobs reports its batch tables as not
   installed, not as a failure.

**Failure handling.** If frontend health fails, leave Traefik stopped. If the
guard reports that it could not confirm closure, verify ingress at the host
before continuing. Persist maintenance again through the private path if it
was cleared, then follow the [rollback runbook](#rollback-runbook) with the
previous image IDs and checkpoint recorded in `$RECORD_DIR/cutover.txt`.
Unresolved `uncertain` or `recovery_required` rows remain a hard failure.

On success, append the public verifier result and final backend, frontend,
worker and Beat image IDs to `$RECORD_DIR/cutover.txt`.

### Upgrade rehearsal

`scripts/ci/upgrade-rehearsal.sh` runs the documented forward and fallback path
on an isolated Docker stack with the production Compose CLI version, PgBouncer,
the previous release images, the candidate images, a digest-pinned site overlay
fixture (previous digests on the previous stack, candidate digests for the
target) and a pre-edited `.env` target pin case, plus a seeded PostgreSQL and
volume fixture. It proves that `upgrade --dry-run` names the offending overlay,
`upgrade --prepare` captures the running previous identity instead of the
pre-edited pins, forward and rollback restore previous pins/overlays, and the
upgrade record contains no secret values. It runs in strict mode by default:
after preparing and verifying the previous stack, the forward phase drives the
shipped `./nukelabctl upgrade` controller (foreground, private record
directory under the rehearsal work directory) through its preflight, stage,
drain, barrier,
checkpoint, migrate, readiness and open phases, and a skip, fallback to the
hand-stepped path, or failure fails the rehearsal. The harness pre-stages the
pinned local images, so the controller's stage pull/build is skipped while
its local candidate verification still runs. Optional controller fault
injections (`REHEARSAL_INJECT=session-loss,migration-kill,writer-failure`,
strict mode only) run as bounded attempts inside the forward phase before
the one successful completion: `writer-failure` recreates the candidate
backend with a missing user-auth private-key path (so production startup
validation fails after recreate) and requires the migrate gate to
fail closed with ingress still closed and the checkpoint hash intact (the
fallback later boots the previous release as the recovery proof);
`migration-kill` SIGKILLs the in-container Alembic upgrade mid-migration
and requires the record to terminate failed at the previous or candidate
revision with no candidate writers started, then an agreement-checked
resume to reach the candidate head exactly once with fixture counts
unchanged; `session-loss` launches the controller detached (as production
does), SIGHUPs the launcher session to simulate SSH disconnect, and
requires the job to survive, keep advancing its record, answer `--status`,
and complete (or finish via `--resume`). It checks that the live-work
guard blocks the busy fixture before drain, that the checkpoint is verified
before a candidate writer starts, and that the candidate starts cold with
persisted maintenance and ingress closed, passes local verification, clears
maintenance through the private path, then verifies public recovery; the
harness independently re-verifies the fixture write, schema head, worker
heartbeat and public result. Prepare seeds the fixture at the previous
release's Alembic head (`REHEARSAL_PREVIOUS_HEAD`) and the candidate must
reach `REHEARSAL_EXPECTED_HEAD`. When those heads differ, fallback stops the
application services, restores the controller checkpoint with
`./nukelabctl restore --yes --stamp <checkpoint-revision>`, and boots the
previous images; fixture rows seeded and drained before the checkpoint and
the fixture volume file survive, while database writes made after the
checkpoint are discarded and recorded in the summary. When the heads match,
fallback keeps the image-only path on the live database and volumes. It uses
a dedicated project, network, named volumes and high host ports, refuses to
run against the production project, and records the Compose
executable/version, image identities, Alembic revisions, checkpoint hashes,
phase timings and check results in its work directory. The opt-in
`Upgrade Rehearsal` workflow runs the same script before a release and
uploads that evidence. Run it with `./scripts/ci/upgrade-rehearsal.sh --help`
for the available subcommands and environment inputs.

---

## Private volume recovery

Owner-scoped offline volume backup/restore is optional. It stays disabled until
an operator configures a private host path and a trusted helper image:

```env
VOLUME_BACKUP_HOST_PATH=/srv/nukelab/volume-backups
VOLUME_BACKUP_STORAGE_PATH=/var/lib/nukelab/volume-backups
VOLUME_BACKUP_HELPER_IMAGE=ghcr.io/nukehub-dev/nukelab-volume-helper:<version>
```

`VOLUME_BACKUP_HOST_PATH` is the daemon-host path; `VOLUME_BACKUP_STORAGE_PATH`
is the path inside the API and worker containers. Both must refer to the same
bind mount. The helper image is built and published with the release images; a
pull-based deployment can pin a specific tag.

Recovery history remains readable when the configuration is missing, but
backup and restore mutations are disabled. Storage budgets, retention and
restore procedures are documented in
[BACKUP-RESTORE.md](BACKUP-RESTORE.md#private-user-volume-recovery).

---

## Batch job rollout

Batch jobs are optional and disabled for new submissions by default. The normal
pinned upgrade applies the additive `batch_jobs`/`batch_job_logs` migrations;
`doctor --post-upgrade` reports whether those tables are installed without
failing a deployment that does not use them. See the
[upgrade runbook](#upgrade-runbook).

Enable a pilot only after the migration, backend, `celery-worker` and
`celery-beat` run the same release:

```env
BATCH_JOBS_SUBMISSION_ENABLED=true
BATCH_JOBS_ALLOWED_USER_IDS=<owner-uuid>[,<owner-uuid>]
```

Keep submission/admission caps, retry-policy bounds (`BATCH_JOBS_RETRY_*`), sweep
bounds (`BATCH_JOBS_SWEEP_*`), and the secrets pilot settings identical on backend
and celery-worker; on Beat only the dispatch/monitor/recovery/log-purge and
retry-spawn intervals (`*_INTERVAL_SECONDS`) have effect — a value set only on
Beat outside those intervals does nothing. An empty
cohort falls back to `jobs:write_own`. Paid plans require
`BATCH_JOBS_ALLOW_PAID_PLANS=true` and `CREDITS_ENABLED=true`; restrict the paid
plan through its visibility/role rules. Mark the plan **Batch jobs** in Admin →
Plans and uncheck **Servers** if it should be job-only. A paid job holds its
maximum runtime cost, settles actual runtime at terminal proof, and refunds the
unused hold.
For a writable production pilot, enable
`BATCH_JOBS_REQUIRE_STORAGE_ENFORCEMENT=true` only after the volume storage path
is XFS with `prjquota`/`pquota` and the backend has effective `CAP_SYS_ADMIN`.
The capability probe is read-only; with enforcement required and unavailable,
submission fails with `storage_limits_unenforced` instead of advertising an
unenforced limit. Disabling submission later blocks only new submissions;
existing jobs, history, logs and cancellation continue. Keep the worker and Beat
running until no job is queued or active, and do not delete job rows,
`job_writer` guards, or containers to drain the pilot. `recovery_required` jobs
need operator inspection; proof-backed reconcile is available in `/admin/jobs`
for operators with `jobs:write_all` (or legacy `operations:manage_all`), and
ambiguous evidence releases nothing. Safe cancellation is also available there
for queued/starting/running jobs and keeps a started job's protection until
verified termination.

2.5.0 surfaces ride the same gates: automatic retries spawn child jobs from
celery-worker with per-attempt holds (cancelled, expired, `recovery_required`,
and policy failures never respawn); parameter sweeps are atomic groups whose
members count against per-owner caps and run sequentially per volume;
future-scheduled jobs stay dormant with no deadline or hold until activation
revalidates them; GPU plans reserve exclusive devices at admission
(`GPU_ENABLED`/`GPU_DEVICES` on backend+worker, `gpu_wait` when exhausted);
multi-volume jobs hold a `job_writer` guard on every mounted volume; and the
scoped-secrets pilot stays off until `BATCH_JOBS_SECRETS_ENABLED` and
`WORKLOAD_SECRET_ENCRYPTION_KEYS` are set on backend+celery-worker.

The full rollout, verification and drain procedure is in
[OPERATIONS.md](OPERATIONS.md#115-batch-job-rollout-and-drain), and the lifecycle is
documented in [BATCH-JOBS.md](../architecture/BATCH-JOBS.md).

---

## Rollback runbook

**Decide by Alembic heads first.** If the live schema matches the previous
release's verified head (the previous release can run on the live schema),
use image-only rollback below — `./nukelabctl upgrade --rollback` performs
exactly this path and never migrates or restores. If the heads differ, or the
previous release cannot use the live schema, do **not** use `--rollback`:
close ingress and restore the controller checkpoint instead
(`./nukelabctl restore --yes --stamp <checkpoint-revision> <checkpoint>`),
discarding writes after the checkpoint, then run the previous release's local
and public readiness gates. The controller checkpoint lives in the upgrade
record directory (`/var/backups/nukelab/upgrades/<ts>-<target>/checkpoint-*.dump`),
distinct from manual `backups/pre-migrate-*.dump` snapshots.

### Image-only rollback on a compatible schema

When the live schema matches the previous release's verified Alembic head,
switch back to the recorded previous images and keep the live database and
volumes, including writes accepted after the checkpoint. Keep the verified
checkpoint and checksum available for recovery. `./nukelabctl upgrade --rollback`
verifies that the effective backend, frontend, worker and Beat image
refs/digests resolve to the recorded previous images before stopping anything,
restores previous overlay files and env pins from the record, and refuses with
an explicit error when an overlay still pins candidate digests, a snapshot was
redacted, or the schema changed and requires checkpoint restore.

1. Resolve [the Compose command](#resolve-one-compose-command) and load the
   `close_ingress` and `open_and_verify_ingress` function definitions
   from [the public verification step](#start-the-frontend-and-traefik-then-verify-publicly).
   Call `close_ingress` and require success before continuing.
2. Set `PREVIOUS_RELEASE` and `SHARED_ALEMBIC_REVISION` from the recorded
   previous release and Alembic revision. Verify the live Alembic revision
   using the query in
   [the checkpoint step](#capture-and-verify-the-postgresql-checkpoint).
   If the live revision differs or the database needs repair, stop and use the
   [database recovery decision](#when-database-recovery-is-required).
3. If the candidate backend is still running, persist maintenance with
   `SettingService.save_maintenance(True, ...)` as in the
   [upgrade runbook](#enter-maintenance-close-ingress-stop-the-old-application-services).
   Stop frontend, worker, Beat and backend, then verify all four are stopped
   and PostgreSQL, Redis and PgBouncer (when enabled) remain running.
4. Restore **both** previous `NUKELAB_VERSION` and `NUKELAB_IMAGE_TAG` values
   from the cutover record, including unsetting a value if it was previously
   absent. Restore any previous digest pins in the site overlay from the
   controller record (the `./nukelabctl upgrade --rollback` path restores the
   recorded previous overlay files and pins automatically and refuses when an
   active overlay still pins candidate digests, when a snapshot was redacted,
   or when the schema changed and requires checkpoint restore). Render
   Compose and compare the effective backend, worker, Beat and frontend
   image refs/digests and image IDs with the previous values in the record.
   If an image reference is missing locally, load or pull the verified
   previous artifact and check its ID before proceeding. Rerun the previous
   release's preflight with the application services stopped:

   ```bash
   COMPOSE="$NUKELAB_COMPOSE_BASE" \
       ./nukelabctl doctor --pre-upgrade --expected-version "$PREVIOUS_RELEASE"
   ```

5. Recreate only the previous backend, keeping ingress and frontend stopped:

   ```bash
   docker compose "${COMPOSE[@]}" up -d --wait --wait-timeout 180 --no-deps \
       --no-build --pull never --force-recreate backend
   ```

   Confirm maintenance is persisted. If it was cleared when the candidate
   backend stopped, set it privately on the previous backend and repeat the
   backend recreate so every API worker reloads the setting. Then start worker
   and Beat:

   ```bash
   docker compose "${COMPOSE[@]}" up -d --no-deps --no-build --pull never \
       --force-recreate celery-worker celery-beat
   ```

   Use the
   [local readiness sequence](#pass-the-local-readiness-gate-then-clear-maintenance-privately)
   with `--expected-version "$PREVIOUS_RELEASE"`, including both local checks
   and the private clear. The image-only rollback skips database migration,
   restore and stamp.
6. Recreate and health-check the previous frontend, then run
   `open_and_verify_ingress "$PREVIOUS_RELEASE"`. Record the recovered version
   and image identities with the cutover evidence.

### When database recovery is required

If the previous backend cannot use the live schema or recovery requires
restoring data, keep ingress closed. Review the verified checkpoint, its
timestamp and revision, and any writes made since it was taken. Choose and
approve a recovery point before replacing the database. A snapshot restore
replaces the live database contents with that recovery point.

For an authorized restore from the shipped plain-SQL dump, use
[`nukelabctl restore`](../reference/CLI-COMMANDS.md#backup-and-restore) with
`--stamp` set to the checkpoint's recorded revision. Then verify schema
compatibility and run the previous release's local and public readiness gates.

**Avoiding rollback hazards:** split destructive migrations (column drops,
renames, table deletions) across two releases using expand-contract:

- Release N: add the new column/table and dual-write, but keep the old one.
- Release N+1: remove the old column/table once no deployed image references it.

This lets the previous release's code continue running on the newer schema.

---

## Cgroup Controllers

### What You Need

For full resource isolation, enable these cgroup v2 controllers:

- `cpu` — CPU throttling (NanoCpus)
- `cpuset` — CPU pinning and visibility (shows only allocated CPUs)
- `memory` — Memory limits
- `io` — I/O throttling (optional)

### Check Current Controllers

```bash
# Available controllers
cat /sys/fs/cgroup/cgroup.controllers

# Enabled for your user session
cat /sys/fs/cgroup/cgroup.subtree_control
```

**Expected output (all enabled):**

```
cpuset cpu io memory hugetlb pids rdma misc dmem
```

### Enable Controllers (systemd Systems)

**For rootful Docker (recommended for production):**

Already available by default. No action needed.

**For rootless Podman (development):**

```bash
sudo mkdir -p /etc/systemd/system/user@.service.d/
sudo tee /etc/systemd/system/user@.service.d/delegate.conf << 'EOF'
[Service]
Delegate=cpu cpuset io memory pids
EOF
sudo systemctl daemon-reload
```

**Log out and log back in** for changes to take effect.

**Verify:**

```bash
cat /sys/fs/cgroup/cgroup.controllers
# Should show: cpuset cpu io memory ...
```

---

## lxcfs

lxcfs is a FUSE filesystem that makes `/proc` files inside containers return cgroup-aware values. Without it, `free -h` shows host RAM; with it, users see their plan limits.

### Installation

**Ubuntu/Debian:**

```bash
sudo apt update
sudo apt install lxcfs
sudo systemctl enable --now lxcfs
```

**RHEL/CentOS/Fedora:**

```bash
sudo dnf install lxcfs
sudo systemctl enable --now lxcfs
```

**Arch Linux:**

```bash
sudo pacman -S lxcfs
sudo systemctl enable --now lxcfs
```

### Verification

```bash
systemctl is-active lxcfs
# → active

ls /var/lib/lxcfs/proc/
# → cpuinfo  diskstats  loadavg  meminfo  slabinfo  stat  swaps  uptime
```

### Docker Compose Configuration

Mount lxcfs into the **backend** container so it can detect and propagate lxcfs to user containers:

```yaml
# compose.yml (backend service)
services:
  backend:
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
      - /var/lib/lxcfs:/var/lib/lxcfs:ro  # <-- Add this
```

Do not bind `./backend:/app` in production; that source mount belongs only to the
development overlay and would shadow the built image.

**NukeLab backend automatically detects lxcfs** and mounts these files into each user server container:

- `/var/lib/lxcfs/proc/meminfo` → `/proc/meminfo`
- `/var/lib/lxcfs/proc/cpuinfo` → `/proc/cpuinfo`
- `/var/lib/lxcfs/proc/loadavg` → `/proc/loadavg`
- `/var/lib/lxcfs/proc/stat` → `/proc/stat`
- `/var/lib/lxcfs/proc/swaps` → `/proc/swaps`
- `/var/lib/lxcfs/proc/uptime` → `/proc/uptime`
- `/var/lib/lxcfs/proc/diskstats` → `/proc/diskstats`

### Backend Logs

When lxcfs is active, backend logs show:

```
INFO:lxcfs detected. Cgroup-aware /proc will be mounted into containers.
INFO:Mounted lxcfs /proc files: 7 files
```

---

## Storage Quotas

### Supported Filesystems

| Filesystem | Quota Support | Configuration |
|------------|--------------|---------------|
| **XFS** | ✅ Yes (with `pquota` mount option) | `mount -o prjquota` or fstab |
| **ZFS** | ✅ Yes (refquota) | `zfs set quota=50G pool/dataset` |
| **Btrfs** | ✅ Yes (qgroups) | `btrfs quota enable /path` |
| **overlayfs** (rootless) | ❌ No | Use for dev only |
| **ext4** | ❌ No | Not supported for container quotas |

### XFS with Project Quotas (pquota)

The examples below use `/data/docker` as the Docker `data-root`. Replace it with your actual path (e.g., `/var/lib/docker`, `/var/lib/containers/storage`, or wherever `VOLUME_STORAGE_PATH` points).

**1. Check current mount:**

```bash
findmnt /data/docker
# or
findmnt /var/lib/docker
```

**2. Remount with pquota (temporary):**

```bash
sudo mount -o remount,prjquota /data/docker
```

**3. Make permanent in `/etc/fstab`:**

```
/dev/mapper/your-vg-data /data/docker xfs defaults,prjquota 0 0
```

**4. Restart Docker:**

```bash
sudo systemctl restart docker
```

Modern Docker's `overlay2` driver automatically uses XFS project quotas for per-container writable-layer size limits when the backing filesystem is mounted with `pquota`.

**5. Expose the XFS block device to the backend container:**

`xfs_quota` needs the underlying block device node visible inside the container, even though it only performs filesystem-level quota ioctls. Find the device for your volume storage path:

```bash
sudo df -P "$VOLUME_STORAGE_PATH" | tail -1 | awk '{print $1}'
# → /dev/mapper/your-vg-data
```

Set it in `.env`:

```env
XFS_QUOTA_DEVICE_PATH=/dev/mapper/your-vg-data
```

The device is mounted read-only into the backend and celery-worker containers via `compose.yml`.

**6. Rebuild and restart:**

NukeLab's XFS project quota service needs `xfsprogs` (`xfs_quota`, `xfs_io`) inside the backend container. The backend `Dockerfile` installs it; rebuild the image after pulling the change:

```bash
./nukelabctl stop
./nukelabctl build backend
./nukelabctl start
```

Keep the existing XFS projects file across upgrades. During volume deletion,
the backend verifies a legacy assignment while the volume still exists. After
the daemon confirms removal and XFS reports no remaining usage, it clears the
verified project's limit and mapping.

### ZFS

**1. Set quota on dataset:**

```bash
sudo zfs create -o mountpoint=/var/lib/docker tank/docker
sudo zfs set quota=500G tank/docker
sudo zfs set refquota=500G tank/docker
```

**2. Configure Docker for ZFS** (`/etc/docker/daemon.json`):

```json
{
  "storage-driver": "zfs"
}
```

**3. Restart Docker:**

```bash
sudo systemctl restart docker
```

### Verify Storage Quotas Work

NukeLab tests storage support by creating a test container. Check backend logs:

```bash
# Successful:
INFO:Storage limits are supported by the current driver.

# Unsupported (rootless/overlayfs):
WARNING:Storage limits not supported: DockerError(...)
Common in rootless dev environments (overlayfs).
Expected in production with XFS(pquota)/ZFS/Btrfs.
```

### Hide host storage size from containers

By default, Docker bind-mounts per-container metadata files (`/etc/hosts`, `/etc/hostname`, `/etc/resolv.conf`) from `/data/docker/containers/<id>/`. Because that directory lives on the host's XFS data partition, `df` inside a server container leaks the full host storage size:

```text
/dev/mapper/your-vg-data  500G   50G  450G  10% /etc/hosts
```

To hide this, move Docker's container metadata onto a small dedicated loopback filesystem and enable Docker log rotation so the metadata volume does not fill up.

**1. Stop Docker:**

```bash
sudo systemctl stop docker
```

**2. Create a loopback filesystem for container metadata:**

```bash
# Move existing metadata aside
sudo mv /data/docker/containers /data/docker/containers-under

# Create a 10 GiB loopback file (adjust size to your needs)
sudo mkdir -p /data/docker-meta
sudo dd if=/dev/zero of=/data/docker-meta/containers.img bs=1M count=10240
sudo mkfs.ext4 -L docker-containers /data/docker-meta/containers.img

# Mount it at the original path
sudo mkdir -p /data/docker/containers
sudo mount -o loop /data/docker-meta/containers.img /data/docker/containers
```

**3. Copy the original metadata back:**

```bash
sudo rsync -a --delete /data/docker/containers-under/ /data/docker/containers/
sudo rm -rf /data/docker/containers-under
```

**4. Make it permanent in `/etc/fstab`:**

```fstab
/data/docker-meta/containers.img /data/docker/containers ext4 loop 0 0
```

**5. Enable Docker log rotation in `/etc/docker/daemon.json`:**

```json
{
  "data-root": "/data/docker",
  "storage-driver": "overlay2",
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  }
}
```

**6. Restart Docker:**

```bash
sudo systemctl daemon-reload
sudo systemctl start docker
```

**7. Verify:**

Start a new server and run inside it:

```bash
df -h /etc/hosts
```

Expected output shows the loop device size (10G), not the host's data partition:

```text
/dev/loop0                  10G   24K   10G   1% /etc/hosts
```

### Hide host storage size on shared named volumes

The loopback fix above covers Docker's per-container metadata files, but spawned containers also mount one shared read-only named volume whose backing directory lives on the same XFS data partition:

| Container path | Named volume | Content | Mounted by |
|---|---|---|---|
| `/etc/nukelab/auth` | `nukelab-server-secrets` | Server-auth public key | `backend/app/container/spawner.py` |

`libnukelab_cpu.so` is baked into the `nukelab-environment-base` image at `/usr/local/lib/nukelab/libnukelab_cpu.so`, so it is no longer mounted from a shared volume.

This directory has no XFS project quota, so the kernel reports filesystem-wide totals for it and `df` inside any user container leaks the host data partition's size and usage:

```text
/dev/mapper/your-vg-data  500G   50G  450G  10% /etc/nukelab/auth
```

When auditing, use `df -ha` (or `findmnt`) instead of plain `df -h`: for bind mounts, `df` prints each device only once and keeps the entry with the shortest mount point, so individual leaks are hidden from the default output.

Attaching a small XFS project quota to the volume's `_data` directory makes `statfs` report the quota size instead of the filesystem totals, and enforces a real limit on the directory as a side benefit. The change takes effect immediately; running containers do not need a restart. Run on the host as root:

**1. Resolve the volume path and the XFS mountpoint:**

```bash
docker volume inspect nukelab-server-secrets --format '{{ .Mountpoint }}'
# typically /data/docker/volumes/nukelab-server-secrets/_data

findmnt -T /data/docker/volumes/nukelab-server-secrets/_data
# TARGET is the mountpoint xfs_quota needs; FSTYPE must be xfs and
# OPTIONS must contain prjquota.
```

`xfs_quota` requires the real mountpoint as its final argument. Passing a subdirectory such as `/data/docker` fails with `cannot setup path for mount ...: No such device or address` when the volume is mounted higher up (for example at `/data`).

**2. Register a project ID outside the backend's dynamic range:**

The backend allocates volume project IDs from `XFS_PROJECT_ID_START` (default
`10000`) and checks the registry and kernel before taking a free ID. With the
default allocation range, reserve an unused project ID below `10000` for the
operator-managed secrets volume, for example `9001`:

```bash
echo "9001:/data/docker/volumes/nukelab-server-secrets/_data" >> /etc/projects
```

**3. Set the project-inherit flag so future writes stay in the project:**

```bash
xfs_io -c 'chattr +P' /data/docker/volumes/nukelab-server-secrets/_data
```

**4. Initialize the project and set a small hard limit:**

```bash
xfs_quota -x -c 'project -s -p /data/docker/volumes/nukelab-server-secrets/_data 9001' /data
xfs_quota -x -c 'limit -p bhard=100m 9001' /data
```

Use the mountpoint reported by `findmnt -T` in step 1 (here `/data`). Keep the limit generous: the backend rewrites keys in `nukelab-server-secrets` on startup and key rotation, and writes that exceed the hard limit fail with `EDQUOT`.

**5. Verify:**

```bash
# On the host:
xfs_quota -x -c 'report -p' /data | grep 9001

# Inside any running user container (effective immediately):
df -h /etc/nukelab/auth
# Expected: ~100M, not the host partition size.
```

Quota limits persist in the filesystem's quota metadata across reboots as long as the partition mounts with `prjquota`. Repeat these steps for any future shared named volume or host bind mounted into user containers — any such mount without a project quota leaks the host totals.

The container root (`overlay` on `/`) also reveals the host root partition size. To mask it, set a per-container writable-layer size limit (`storage_opt: {"size": "..."}`) at creation time; with overlay2 on XFS + `prjquota`, `df /` then reports the configured size instead.

---

## Docker vs Podman

| Feature | Docker (rootful) | Podman (rootless) |
|---------|------------------|-------------------|
| **CPU/Memory limits** | ✅ Full support | ✅ With cgroup controllers |
| **Cpuset** | ✅ Works out of box | ✅ After enabling delegate |
| **Storage quotas** | ✅ XFS/ZFS/Btrfs | ✅ XFS/ZFS/Btrfs (rootful) |
| **lxcfs** | ✅ Works | ✅ Works |
| **Setup complexity** | Low | Medium |
| **Security** | Root daemon | Rootless (better) |

**Production recommendation:** Use **rootful Docker** or **rootful Podman** for full storage quota support. Rootless Podman works for CPU/memory but storage quotas are limited.

### Docker Socket Path

| Engine | Socket Path | `.env` Setting |
|--------|-------------|----------------|
| Docker | `/var/run/docker.sock` | `DOCKER_SOCKET=/var/run/docker.sock` |
| Podman (rootless) | `$XDG_RUNTIME_DIR/podman/podman.sock` | `DOCKER_SOCKET=/run/user/1000/podman/podman.sock` |
| Podman (rootful) | `/run/podman/podman.sock` | `DOCKER_SOCKET=/run/podman/podman.sock` |

---

## Verification

After setting up everything, verify from inside a user server container:

```bash
# Get a shell inside a running server
podman exec -it nukelab-server-<username>-<servername> bash

# Check memory shows plan limit, not host
free -h
# Expected: Mem: 4.0Gi (for 4GB plan)

# Check CPU count shows allocated, not host
nproc
# Expected: 2 (for 2-core plan)

# Check /proc files
cat /proc/meminfo | grep MemTotal
# Expected: MemTotal: 4194304 kB (4GB)

cat /proc/cpuinfo | grep processor | wc -l
# Expected: 2 (for 2-core plan)
```

**Check container config:**

```bash
podman inspect nukelab-server-<username>-<servername> --format '{{json .HostConfig}}' | \
  python3 -m json.tool | grep -E "(NanoCpus|CpusetCpus|Memory|StorageOpt)"
```

**Expected output:**

```json
"CpusetCpus": "0,1",
"Memory": 4294967296,
"MemorySwap": 4294967296,
"NanoCpus": 2000000000,
```

---

## Troubleshooting

### Issue: `free -h` shows host memory

**Cause:** lxcfs not installed or not mounted into backend.

**Fix:**

```bash
# Install lxcfs
sudo apt install lxcfs && sudo systemctl enable --now lxcfs

# Add to compose.yml backend volumes:
# - /var/lib/lxcfs:/var/lib/lxcfs:ro

# Restart backend
./nukelabctl restart backend
```

### Issue: `nproc` shows all host CPUs

**Cause:** `cpuset` cgroup controller not enabled.

**Fix:**

```bash
# Enable cgroup controllers (see section above)
sudo mkdir -p /etc/systemd/system/user@.service.d/
echo -e "[Service]\nDelegate=cpu cpuset io memory pids" | \
  sudo tee /etc/systemd/system/user@.service.d/delegate.conf
sudo systemctl daemon-reload
# Log out and back in
```

### Issue: Storage limits not applied

**Cause:** Filesystem doesn't support quotas (e.g., overlayfs, ext4).

**Fix:** Use XFS with pquota, ZFS, or Btrfs.

```bash
# Check filesystem
findmnt /var/lib/docker

# For XFS - check pquota
xfs_quota -x -c 'report -p' /var/lib/docker
```

### Issue: `DockerError(500, 'crun: controller cpuset is not available')`

**Cause:** Podman rootless without cgroup delegation.

**Fix:** Enable cgroup controllers (see section above).

### Issue: Backend can't detect lxcfs

**Cause:** `/var/lib/lxcfs` not mounted into backend container.

**Fix:** Add volume mount to `compose.yml`:

```yaml
backend:
  volumes:
    - /var/lib/lxcfs:/var/lib/lxcfs:ro
```

---

## Traefik Security Hardening

NukeLab uses a **two-layer rate limiting architecture** designed for platforms serving 100M+ users across institutions, labs, and companies:

### Why Two Layers?

**The NAT problem:** Universities and companies put thousands of users behind a single public IP. IP-based rate limiting would block entire institutions.

| Layer | Technology | Scope | Purpose |
|-------|-----------|-------|---------|
| **Layer 1** | Traefik | Per-IP | DDoS / bot protection only (very high thresholds) |
| **Layer 2** | FastAPI + Redis | Per-user (JWT identity) | Fair throttling, role-based tiers |

### Layer 1: Traefik DDoS Protection

Traefik middlewares in `infrastructure/traefik/dynamic/middlewares.yml`:

| Middleware | Rate | Burst | Purpose |
|-----------|------|-------|---------|
| `ddos-protect` | 10,000/min | 5,000 | Catch bot floods, DDoS attacks |
| `ddos-protect-ws` | 5,000/min | 2,000 | WebSocket connection floods |

These thresholds are intentionally **extremely high** — a single university with 10,000 active users will never hit them. They only catch malicious traffic.

### Layer 2: FastAPI Per-User Rate Limiting

The `RateLimitMiddleware` (`backend/app/middleware/rate_limit.py`) enforces limits by **JWT user identity**, not IP. It uses Redis fixed-window counters keyed by `username` (from JWT `sub` claim) + role.

**Role-based tiers (requests per minute):**

| Role | General API | Strict* | WebSocket |
|------|------------|---------|-----------|
| `guest` | 30 | 15 | 30 |
| `user` | 120 | 60 | 30 |
| `support` | 300 | 150 | 30 |
| `moderator` | 300 | 150 | 30 |
| `admin` | 600 | 300 | 30 |
| `super_admin` | Unlimited | Unlimited | Unlimited |

\* Strict = admin mutations, bulk actions, password reset endpoints (0.5× multiplier)

**Algorithm:** Redis `INCR` with TTL on a fixed-window bucket (`rate_limit:{user}:{bucket}:{suffix}`). Redis failures **fail open** — legitimate traffic is never blocked by infrastructure issues.

**Exempt paths:** Health checks, auth endpoints (handled by slowapi IP limits), docs, system config.

### Security Headers

NukeLab sets security headers at **two layers** for defense in depth:

**Layer 1 — Traefik (all traffic):**

The `security-headers@file` middleware adds:

- `Strict-Transport-Security` (HSTS, 1 year, includeSubDomains, preload)
- `X-Frame-Options: SAMEORIGIN`
- `X-Content-Type-Options: nosniff`
- `Referrer-Policy: strict-origin-when-cross-origin`
- `Permissions-Policy` (disables unused browser features)
- `Server: NukeLab` (replaces fingerprinting header)

The `csp-header@file` middleware adds a Content Security Policy baseline:

```
default-src 'self';
script-src 'self' 'unsafe-inline' 'unsafe-eval';
style-src 'self' 'unsafe-inline';
img-src 'self' data: blob:;
font-src 'self';
connect-src 'self' ws: wss:;
frame-ancestors 'self';
base-uri 'self';
form-action 'self';
```

These middlewares are applied via chains:

| Router | Chain | Middlewares |
|--------|-------|-------------|
| `/api/*` | `api-chain@file` | ddos-protect + security-headers + csp-header |
| `/api/auth/*` | `auth-chain@file` | ddos-protect + security-headers + csp-header |
| `/ws` | `ws-chain@file` | ddos-protect-ws + security-headers + csp-header |
| `/` (frontend) | `frontend-chain@file` | security-headers + csp-header + permissions-policy |
| `/user/{username}` | `frontend-chain@file` | security-headers + csp-header + permissions-policy |

**Layer 2 — FastAPI (defense in depth):**

`SecurityHeadersMiddleware` (`backend/app/core/security_headers_asgi.py`) is a **pure ASGI middleware** that injects headers at the `http.response.start` message level. This guarantees headers are present even on 500 Internal Server Error responses generated by Starlette's exception handler — something `BaseHTTPMiddleware` cannot do.

Additional protections added by the FastAPI layer:

- `Cross-Origin-Resource-Policy: same-origin` — prevents cross-origin inclusion of API responses in `<img>` / `<script>` tags (Spectre mitigation)
- `Cache-Control: no-store` — automatically applied to `/api/auth/*` and `/api/admin/*` endpoints to prevent browsers from caching tokens or personal data
- `Clear-Site-Data` — logout endpoint instructs the browser to wipe cache, cookies, and storage

The middleware is skipped when `security_headers_enabled=false`.

#### Customizing CSP

If you add external integrations (e.g., Sentry, Google Analytics, Stripe), update the CSP in `infrastructure/traefik/dynamic/middlewares.yml`:

```yaml
csp-header:
  headers:
    contentSecurityPolicy: "default-src 'self'; script-src 'self' 'unsafe-inline' https://js.sentry-cdn.com; connect-src 'self' ws: wss: https://*.sentry.io;"
```

Traefik auto-reloads dynamic config within ~2 seconds.

#### Strict CSP for Production

For production builds that do not require `eval()` (e.g., React production builds without dynamic code execution), switch to the stricter CSP:

```yaml
# In compose.yml — change chain references
- "traefik.http.routers.frontend.middlewares=security-headers@file,csp-header-strict@file,permissions-policy@file"
```

The `csp-header-strict@file` middleware removes `'unsafe-eval'` from `script-src`. If your build is clean of inline scripts, you can also remove `'unsafe-inline'` and use nonce-based CSP (requires build-pipeline integration).

#### Disabling HSTS During Initial HTTPS Setup

To avoid HSTS lock-in while testing HTTPS:

1. Set `forceSTSHeader: false` in `infrastructure/traefik/dynamic/middlewares.yml`
2. Traefik's file provider reloads dynamic middleware changes automatically; no
   restart is required.

Once your TLS certificate is working, re-enable it.

#### Traefik Dashboard in Production

The static Traefik configuration does not enable the dashboard or
`api.insecure`. If you enable it for an environment, protect or disable it before
production; do not expose the dashboard publicly.

### Admin Panel IP Allowlist

The `admin-allowlist@file` middleware is defined but not attached to a router by
default. To restrict `/api/admin/*`, opt in by editing
`infrastructure/traefik/dynamic/middlewares.yml` and adding the router labels:

```yaml
admin-allowlist:
  ipAllowList:
    sourceRange:
      - "203.0.113.0/24"   # Your office IP
      - "198.51.100.0/24"  # Your VPN range
```

To apply the allowlist, add the middleware label to the backend service in `compose.yml`:

```yaml
labels:
  - "traefik.http.routers.backend-admin.rule=PathPrefix(`/api/admin`)"
  - "traefik.http.routers.backend-admin.priority=90"
  - "traefik.http.routers.backend-admin.middlewares=admin-allowlist@file,api-chain@file"
  - "traefik.http.routers.backend-admin.service=backend"
```

### Customizing Rate Limits

**Traefik (DDoS thresholds):**

Edit `infrastructure/traefik/dynamic/middlewares.yml` — Traefik auto-reloads within ~2 seconds (no restart needed).

**FastAPI (User tiers):**

Set environment variables in `.env`:

```env
RATE_LIMIT_GUEST_RPM=30
RATE_LIMIT_USER_RPM=120
RATE_LIMIT_ADMIN_RPM=600
RATE_LIMIT_SUPER_ADMIN_RPM=3000
```

Restart the backend:

```bash
./nukelabctl restart backend
```

### Verify Rate Limiting

**Test DDoS layer (Traefik):**

```bash
# Should succeed
curl -s -o /dev/null -w "%{http_code}" http://localhost:8080/api/health

# Flood from one IP — should trigger Traefik 429 only at 10K+/min
ab -n 20000 -c 100 http://localhost:8080/api/health
```

**Test user layer (FastAPI):**

```bash
# Authenticated request — should succeed
curl -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/servers

# Flood as authenticated user — should trigger FastAPI 429 at tier limit
for i in {1..150}; do
  curl -s -o /dev/null -w "%{http_code}\n" \
    -H "Authorization: Bearer $TOKEN" http://localhost:8080/api/servers
done
# Expected: mostly 200, then 429 with Retry-After header
```

## Quick Production Checklist

- [ ] Release version pinned (`NUKELAB_VERSION` / `NUKELAB_IMAGE_TAG`) or a source tag available
- [ ] User-auth signing keys initialized (`./nukelabctl init-user-auth-keys`)
- [ ] Database migration snapshot and schema guard understood before upgrading
- [ ] Admin setup checklist complete (`/admin/setup`)
- [ ] Frontend unit/browser CI gates passed (see [CONTRIBUTING.md](../development/CONTRIBUTING.md))
- [ ] Private volume recovery storage and helper configured, if used
- [ ] Resource pools sized for the host (`RESOURCE_POOL_*`, `GPU_DEVICES`)
- [ ] `celery-worker` and `celery-beat` healthy; queue/Beat intervals reviewed
- [ ] Cgroup controllers enabled (`cpuset cpu memory`)
- [ ] lxcfs installed and running
- [ ] lxcfs mounted into backend container
- [ ] Storage filesystem supports quotas (XFS/ZFS/Btrfs)
- [ ] Docker socket path correct in `.env`
- [ ] Backend logs show `Applied CPU limit`, `Applied memory limit`
- [ ] User containers show correct CPU count (`nproc`)
- [ ] User containers show correct memory (`free -h`)
- [ ] Storage quotas enforced (check with `podman inspect`)
- [ ] Traefik DDoS protection active (very high thresholds — test with `ab -n 20000`)
- [ ] FastAPI per-user rate limiting active (test authenticated user at tier limit)
- [ ] Admin IP allowlist middleware attached, if used
- [ ] HSTS headers present (`curl -I https://your-domain`)

---

## References

- [Linux cgroup v2 documentation](https://docs.kernel.org/admin-guide/cgroup-v2.html)
- [lxcfs GitHub](https://github.com/lxc/lxcfs)
- [Docker storage drivers](https://docs.docker.com/storage/storagedriver/)
- [Podman documentation](https://podman.io/docs)
