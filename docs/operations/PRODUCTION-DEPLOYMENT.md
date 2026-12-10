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

2. Pin the version you want to deploy in `.env`:

   ```env
   NUKELAB_VERSION=2.3.0
   ```

   Or pin only the image tag:

   ```env
   NUKELAB_IMAGE_TAG=2.3.0
   ```

   See `.env.example` for the full description of both variables.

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

4. Roll back by changing the pin and running `./nukelabctl update` again.

When neither variable is pinned, deploys keep the source-build behavior.

---

## Upgrade runbook

1. Pin the new release and pull/build its images:

   ```bash
   ./nukelabctl update
   ```

   `update` verifies that the pinned candidate images are present locally and
   that the effective Compose configuration renders before it reports success.

2. While the old stack is still running, run the read-only preflight:

   ```bash
   ./nukelabctl doctor --pre-upgrade --expected-version <new-version>
   ```

   It verifies the requested release’s local image identity, rendered settings
   for the API, worker and Beat, the current schema against the candidate
   Alembic head, the effective proxy configuration from the rendered mounts,
   and the live-work guard. Identity requires pinned references, one backend
   image ID across backend/worker/Beat, the backend’s baked `APP_VERSION`
   matching `<new-version>`, and a frontend tied to the configured
   `NUKELAB_IMAGE_TAG` pin (or a verified digest resolving to that tag’s local
   image). The drain guard covers active servers, queued/active/uncertain
   launches, active or recovery-required batch jobs, pending/in-progress/
   recovery-required volume backups and restores, durable volume-operation
   guards, and live workload containers; unavailable observations fail closed.
   Drain the reported work and rerun. Do not start the maintenance window while
   the preflight reports a required failure.

3. Enter maintenance mode and stop the old workers and Beat before running the
   schema migration. Use the compose command for your engine, keeping the
   `nukelab` project/env:

   ```bash
   docker compose --env-file .env stop celery-worker celery-beat
   # Podman: podman-compose --env-file .env stop celery-worker celery-beat
   ```

   Follow the lifecycle-journal drain requirements in
   [OPERATIONS.md](OPERATIONS.md#lifecycle-journal-upgrades-and-uncertain-operations).
   Old and new workers must not process the same durable queue/lifecycle schema
   concurrently.

4. Recreate only the backend from the new image so `db-migrate` uses the new
   Alembic scripts, then take the snapshot and migrate:

   ```bash
   docker compose --env-file .env up -d --no-deps backend
   ./nukelabctl db-migrate
   ```

   Include any enabled Compose overlays (`-f`/`COMPOSE_FILE`) so the recreated
   backend uses the same environment. Keep `AUTO_CREATE_TABLES=false`; schema
   changes are applied explicitly.

5. Restart the API, workers and Beat together so they run the same image and
   schema:

   ```bash
   ./nukelabctl restart
   ```

6. Verify the candidate before normal traffic resumes. While persisted
   maintenance is still enabled and ingress is closed, run:

   ```bash
   DOCTOR_API_PROBE=local ./nukelabctl doctor --post-upgrade \
     --allow-maintenance --expected-version <new-version>
   ```

   `--allow-maintenance` accepts the documented
   `503 {"status":"maintenance"}` response as the expected state for the local
   probe, and `DOCTOR_API_PROBE=local` runs the health and release-version
   checks inside the backend container without Traefik or the frontend. This
   verifies the exact service image identity, Alembic head, worker heartbeat,
   Beat presence and recovery rows without public traffic. With ingress still
   closed, clear maintenance through the tested private path. Each uvicorn
   worker keeps its own in-memory settings, so persist the flag, recreate only
   the backend, and gate on the internal health endpoint:

   ```bash
   docker compose --env-file .env exec -T backend python - <<'PY'
   import asyncio

   from app.db.session import AsyncSessionLocal
   from app.services.setting_service import SettingService


   async def main() -> None:
       async with AsyncSessionLocal() as db:
           await SettingService(db).save_maintenance(False)


   asyncio.run(main())
   PY

   timeout 180 docker compose --env-file .env up -d --no-deps --force-recreate backend

   for attempt in $(seq 1 60); do
       if docker compose --env-file .env exec -T backend python -c \
           'import json, sys, urllib.request; r = urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=3); sys.exit(0 if r.status == 200 and json.load(r).get("status") == "healthy" else 1)' \
           > /dev/null 2>&1; then
           break
       fi
       [ "$attempt" -eq 60 ] && {
           echo "backend did not report healthy within 120s" >&2
           exit 1
       }
       sleep 2
   done
   ```

   Include any enabled Compose overlays in every command. Do not clear
   maintenance only through the admin UI or `PUT /api/system/config`: those
   update the worker that handled the request, while the other uvicorn workers
   keep returning 503 until the backend is recreated.

   Then open ingress and rerun the public verifier:

   ```bash
   ./nukelabctl doctor --post-upgrade --expected-version <new-version>
   ```

   The output reports the expected and observed release version and schema
   revision. Exit status `0` means every required check passed; `1` means at
   least one failed. Warnings require review but do not fail. Fix failures before
   resuming normal traffic. In particular, unresolved `uncertain` /
   `recovery_required` rows must be reconciled first. A deployment without batch
   jobs reports its batch tables as not installed, not as a failure. Transient
   first-connection resets are retried; `DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS`
   (default `300`) bounds the whole run.

7. Review the admin setup checklist before resuming normal traffic.

If the deployment previously used a worker-only Compose overlay to supply
`SESSION_SECRET`, keep that overlay until this release is deployed and
verified. Release Compose now passes `SESSION_SECRET` to both `celery-worker`
and `celery-beat`; remove the overlay only after the worker heartbeat and Beat
presence checks pass.

### Upgrade rehearsal

`scripts/ci/upgrade-rehearsal.sh` runs the documented forward and fallback path
on an isolated Docker stack with the production Compose CLI version, PgBouncer,
the previous release images, the candidate images, and a seeded PostgreSQL and
volume fixture. It runs in strict mode by default: the shipped
`doctor --pre-upgrade`, `db-migrate` and `doctor --post-upgrade` paths are
mandatory, and a skip, fallback or failure fails the rehearsal. It checks that
the live-work guard blocks the busy fixture before drain, starts the candidate
cold with persisted maintenance and ingress closed, passes local verification,
clears maintenance through the private path, then verifies public recovery. It
covers a fresh install and an upgraded v2.4.0 fixture and preserves fixture
writes across the image fallback. It uses a dedicated project, network, named
volumes and high host ports, refuses to run against the production project, and
records the Compose executable/version, image identities, Alembic revisions,
checkpoint hashes, phase timings and check results in its work directory. The
opt-in `Upgrade Rehearsal` workflow runs the same script before a release and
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

Keep the `BATCH_JOBS_*` runtime, interval and limit values consistent across the
backend, worker and Beat; Beat schedules using the interval settings. An empty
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

The full rollout, verification and drain procedure is in
[OPERATIONS.md](OPERATIONS.md#115-batch-job-rollout-and-drain), and the lifecycle is
documented in [BATCH-JOBS.md](../architecture/BATCH-JOBS.md).

---

## Rollback runbook

Rolling back to a previous release is safe only when the database schema is
compatible with the older image. Because `./nukelabctl db-migrate` takes an
automatic pre-migration snapshot, you can restore the exact state from before
the failed upgrade.

1. Pin the previous release in `.env`:

   ```env
   NUKELAB_VERSION=<previous-version>
   ```

2. Pull or rebuild the previous images. `update` does not recreate the running
   containers:

   ```bash
   ./nukelabctl update
   ```

3. Stop workers/Beat and place the API in maintenance mode before restoring.
   Keep Postgres and the backend container running because `restore` uses the
   backend image for the Alembic stamp.

4. Restore the pre-migration snapshot and stamp the revision recorded in its
   filename. The snapshot name is
   `pre-migrate-<version>-<previous-revision>-<timestamp>.dump`:

   ```bash
   ./nukelabctl restore --yes --stamp <previous-revision> \
     backups/pre-migrate-<previous-version>-<previous-revision>-<timestamp>.dump
   ```

   `--stamp` matters for rollback: the default `head` would label the restored
   old schema with the newer image's head and make the old image fail the
   startup schema guard.

5. Restart the full stack so the API and workers boot from the pinned old image:

   ```bash
   ./nukelabctl restart
   ```

6. Re-run the read-only verifier against the rolled-back release:

   ```bash
   ./nukelabctl doctor --post-upgrade --expected-version <previous-version>
   ```

   The observed API version, service image tags and database schema revision
   must match the previous release. A schema revision that is newer than or
   unknown to the previous backend image is reported as a failure; restore the
   marked snapshot from step 4 and retry. The verifier does not change the
   stack, database, or jobs.

The backend startup guard refuses to boot an old image on a newer schema: if
you forget to restore the snapshot, the container logs an error naming the
unknown Alembic revision and exits. In that case, restore the snapshot and
restart again.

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
