# NukeLab CLI Reference

`nukelabctl` is the top-level management script for the NukeLab platform. It auto-detects Docker vs Podman, manages compose overlays, and tracks per-stack state.

## Getting help

```bash
./nukelabctl --help
./nukelabctl <command> --help
```

The built-in help is the authoritative source for all available commands and flags.

## Common commands

### Lifecycle

```bash
./nukelabctl start          # Start the production stack
./nukelabctl stop           # Stop the production stack
./nukelabctl restart        # Restart the production stack
./nukelabctl status         # Show running containers
./nukelabctl logs [service] # Stream logs (backend, frontend, postgres, redis, celery-worker, celery-beat, ...)
```

`start` accepts `backend`, `frontend`, or `all`, plus `--no-build`,
`--no-wait`, and `--overlay <file>`.

### Development

```bash
./nukelabctl dev            # Start the development stack with hot reload
./nukelabctl dev start
./nukelabctl dev restart
./nukelabctl dev stop
./nukelabctl dev logs backend
```

The dev and production stacks use the same container names; only one may run at a time.

### Build, update and deploy

```bash
./nukelabctl build          # Rebuild all service images
./nukelabctl build backend
./nukelabctl build frontend
./nukelabctl build env base   # builds the auth sidecar, then base environment images
./nukelabctl update         # Pull images and rebuild/re-pull; run restart to apply
./nukelabctl update --cache # Reuse layer cache
./nukelabctl upgrade --target-version <target>  # Pinned upgrade controller (detached, resumable)
./nukelabctl upgrade --prepare --record-dir <dir> --target-version <target>  # Capture running previous release + overlays before target edits
./nukelabctl upgrade --dry-run --target-version <target>  # Preview phases + preflight, no mutation
./nukelabctl upgrade --record-dir <dir> --target-version <target>  # Explicit record directory (default under /var/backups/nukelab/upgrades/)
# (--expected-version belongs to `doctor`, not `upgrade`; run `./nukelabctl upgrade --help` for all options)
./nukelabctl upgrade --status                     # Show active/last upgrade phase + log tail
./nukelabctl upgrade --resume                     # Resume after agreement checks
./nukelabctl upgrade --rollback                   # Image-only rollback on a compatible schema
./nukelabctl pull           # Pull base images used by compose services
./nukelabctl cache-toolchain <image>
```

Pinning `NUKELAB_VERSION` or `NUKELAB_IMAGE_TAG` switches `start` and
`update` to pulling the tagged `ghcr.io/nukehub-dev/nukelab-backend` and
`-frontend` images. `update --build` forces a source rebuild in pull mode.

`upgrade --prepare` captures the running previous-release identity
(backend `APP_VERSION`, service image IDs/refs/digests), effective Compose
files, and redacted copies/hashes of active site overlays before any `.env` or
overlay edits. Preflight reports each app service's effective image and source
overlay, and `--rollback` restores recorded overlays/pins and refuses mismatched
effective images or redacted snapshots. See the
[upgrade runbook](../operations/PRODUCTION-DEPLOYMENT.md#upgrade-runbook).

### Maintenance

```bash
./nukelabctl storage        # Read-only host, Docker, image, and volume report
./nukelabctl storage --json # Machine-readable storage report
./nukelabctl clean --dry-run  # Preview safe cleanup plan without changes
./nukelabctl clean          # Safely remove stopped containers, builder cache, dangling images
./nukelabctl clean --scope build-cache --yes
./nukelabctl clean --scope dangling-images,old-tags --dry-run
./nukelabctl clean --scope orphans --dry-run
./nukelabctl remove         # Remove containers but keep volumes and data
./nukelabctl reset          # ⚠️ Delete all stack data, containers, and volumes
```

`clean` defaults to stopped NukeLab service containers, builder cache, and
unprotected dangling images; `--scope` can select `stopped-containers`,
`build-cache`, `dangling-images`, `old-tags`, or `orphans`. Protected running,
current/rollback, environment-template/approved-revision images, user volumes,
shared compose volumes, and toolchain caches are never removed. `clean` and
`reset` ask for confirmation unless `--yes` is supplied. Orphan detection is
report-only by default; `--scope orphans` requires explicit confirmation and
reachable database metadata. Never use `docker system prune -a --volumes`,
`docker volume prune`, or `docker image prune -a`; see
[storage visibility and safe cleanup](../operations/OPERATIONS.md#14-storage-visibility-cleanup-and-orphan-reporting).

### Environment files

```bash
./nukelabctl check-env              # Compare the active env file with .env.example
./nukelabctl check-env --all        # Check .env and .env.development
./nukelabctl check-env --changed    # Also report values that differ from defaults
./nukelabctl sync-env               # Non-destructively add missing keys
./nukelabctl sync-env --dry-run
```

`sync-env` never overwrites existing keys or secrets.

### Shell, install and overlays

```bash
./nukelabctl shell backend
./nukelabctl exec backend python -v
./nukelabctl install frontend
./nukelabctl start --overlay compose.monitoring.yml
./nukelabctl start --overlay compose.pgbouncer.yml
```

You can also set `COMPOSE_OVERLAYS` in `.env` to always include overlays.

### Database operations

```bash
./nukelabctl db-migrate     # Apply Alembic migrations with a pre-migration snapshot
./nukelabctl db-migrate --no-backup   # Skip the snapshot only when you already have one
./nukelabctl db-shell       # Open a PostgreSQL shell
./nukelabctl exec backend python scripts/db_profiler.py table-sizes
./nukelabctl exec backend python scripts/tune_autovacuum.py --dry-run
```

### Backup and restore

```bash
./nukelabctl backup --retention-days 30  # verified dump + prune older routine/pre-migration backups (newest never deleted)
./nukelabctl restore backups/nukelab_backup_YYYYMMDD_HHMMSS.sql   # asks for confirmation; --yes skips
./nukelabctl restore --yes --stamp <revision> backups/pre-migrate-<version>-<revision>-<timestamp>.dump
```

When restoring an approved pre-migration recovery point, set
`--stamp <revision>` to the checkpoint's recorded Alembic revision.
For a compatible live schema, follow the
[image-only rollback runbook](../operations/PRODUCTION-DEPLOYMENT.md#rollback-runbook).

### Testing and verification

```bash
./nukelabctl lint all              # ruff + eslint/prettier + shellcheck/shfmt + markdown
./nukelabctl lint all --fix        # Auto-fix where supported
./nukelabctl test all              # Frontend unit tests + backend pytest
./nukelabctl test backend tests/api/servers/test_servers.py -x -v
./nukelabctl e2e                   # Playwright against a running backend
./nukelabctl selftest              # nukelabctl sanity check
```

`e2e` forwards its arguments to `npx playwright test`, for example
`./nukelabctl e2e --grep login`. The disposable external stack is managed by
`scripts/ci/e2e-stack.sh` (`build [--workspace]`, `start`, `wait`, `stop`,
`fixtures`); set `E2E_EXTERNAL_SERVER=1` and `BASE_URL` when running against
it.

### Security

```bash
./nukelabctl security
./nukelabctl verify-hardening <container_name>
./nukelabctl security --check-base-images
./nukelabctl security --signed-commits
./nukelabctl security --sbom
./nukelabctl security --backend-only
./nukelabctl security --frontend-only
./nukelabctl security --no-trivy
./nukelabctl security --with-dev
./nukelabctl security --no-fail-on-high
./nukelabctl security --bandit-severity=medium
```

### User authentication keys

```bash
./nukelabctl init-user-auth-keys       # Generate the initial Ed25519 key pair
./nukelabctl rotate-user-auth-key      # Rotate while retaining retired keys
./nukelabctl cleanup-user-auth-keys    # Remove expired retired keys
```

Production requires `init-user-auth-keys` before the backend starts.

### Diagnostics

```bash
./nukelabctl storage         # Read-only host/Docker/volume storage report (--json supported)
./nukelabctl doctor          # Check host readiness (tolerates a stopped stack)
./nukelabctl doctor --pre-upgrade
./nukelabctl doctor --post-upgrade
./nukelabctl doctor --post-upgrade --allow-maintenance
./nukelabctl doctor --post-upgrade --expected-version 2.4.0
./nukelabctl version         # Show platform and engine versions
./nukelabctl install-completion
```

`doctor --pre-upgrade` is the read-only pre-downtime check. It verifies the
requested release’s image identity (pinned backend/worker/Beat with one image
ID and matching baked `APP_VERSION`, and a frontend with a matching OCI
version label or, for an unlabeled image, a matching expected-version local
tag), the effective Compose settings
render for every application service, the current schema revision is known to
the candidate image, the effective proxy configuration parses with the selected
proxy image, and no live or protected work (servers, launches, batch jobs,
volume backups/restores/guards, or workload containers) would make a cutover
unsafe. It exits `1` when an operator must drain or fix the candidate first.

`doctor --post-upgrade` verifies a running deployment without changing it:
required service containers, API health and release version, running service
image identity, database Alembic head compatibility, current Celery worker
incarnation heartbeat and Beat presence, unresolved recovery rows, and optional
batch-job tables. Worker readiness requires the current container ID and exact
start time; historical rows do not count. It reports expected and observed
values and exits `1` when a required check fails; warnings do not fail the run. `--expected-version` overrides the
version resolved from `NUKELAB_VERSION`, `VERSION`, or `git describe`.
`--allow-maintenance` treats the documented `503 {"status":"maintenance"}`
response as the expected state for the local probe so the remaining checks can
run before ingress reopens; public verification still requires a healthy `200`
through the proxy. Transient ingress connection failures are retried, every
probe is bounded, and `DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS` (default `300`)
caps the whole run. `DOCTOR_API_PROBE=local` runs the health and
release-version checks inside the backend container when ingress is closed and
does not require Traefik or the frontend; `DOCTOR_API_BASE_URL` and
`DOCTOR_CONTAINER_PREFIX` select an isolated stack. Run
`./nukelabctl doctor --help` for the complete check list.

### Load testing

```bash
./nukelabctl loadtest
```

## Command locations

- `nukelabctl` — top-level dispatcher
- `scripts/lib.sh` — shared helpers
- `scripts/manage.d/*.sh` — one file per command

## Related documents

- [development/LOCAL-DEV.md](../development/LOCAL-DEV.md) for development-specific usage
- [operations/OPERATIONS.md](../operations/OPERATIONS.md) for database and operational commands
- [operations/PRODUCTION-DEPLOYMENT.md](../operations/PRODUCTION-DEPLOYMENT.md) for production deployment commands
- [operations/BACKUP-RESTORE.md](../operations/BACKUP-RESTORE.md) for backup and restore details
