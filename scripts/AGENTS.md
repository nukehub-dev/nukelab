# Scripts

## Purpose

`nukelabctl` dispatcher, shared shell library, build helpers, security scanners, and per-command modules that orchestrate the NukeLab stack.

## Ownership

All files under `scripts/`, plus the top-level `nukelabctl` dispatcher.

## Local Contracts

- Bash 4+; modules in `scripts/manage.d/*.sh` are sourced by the dispatcher, not executed directly.
- Tracked shell scripts (`nukelabctl`, `**/*.sh`) must be mode `100755` in the git index — prod pulls rely on it. Filesystems without Unix permissions (NTFS) record new files as `100644`; fix with `git update-index --chmod=+x <file>`. `selftest` enforces this. On such filesystems, invoke via `bash nukelabctl ...` when the on-disk exec bit cannot be set.
- `scripts/lib.sh` is the single source of truth for shared helpers (env loading, engine detection, state persistence, logging, venv provisioning).
- `init_env` exports `NUKELAB_VERSION` (from `_nukelab_version`, leading `v` stripped to match bare-semver image tags) when unset; `compose.yml` build args (`APP_VERSION`) consume it so locally built backend images report the checkout version. An explicit `NUKELAB_VERSION` in the environment or env file wins.
- `init_env` also exports `NUKELAB_IMAGE_TAG` (defaults to the pinned `NUKELAB_VERSION` in pull mode, or `latest` in source-build mode) and `NUKELAB_PULL_DEPLOY`. Setting `NUKELAB_VERSION` or `NUKELAB_IMAGE_TAG` explicitly switches `nukelabctl start` / `update` to pull pre-built images from `ghcr.io/nukehub-dev/nukelab-backend` and `-frontend` instead of building from source.
- `update` has a `--build` escape hatch that forces a source rebuild even when `NUKELAB_PULL_DEPLOY=true`. In source-build mode `update` and `pull` pull base images for the pullable infra services only, via `_pullable_infra_services`.
- `_pullable_infra_services` returns the pullable (non-buildable) infra services (`traefik postgres redis` + enabled overlay services) as a word-split list, mirroring `_backend_services`. App services (`backend`, `celery-worker`, `celery-beat`, `frontend`) are excluded so unpinned ghcr.io images are never pulled without registry auth; pull mode pulls them explicitly.
- `_pull_volume_helper_image` pulls a remotely qualified `VOLUME_BACKUP_HELPER_IMAGE` after `pull`/`update` and treats failure as non-fatal; local helper tags are built from this checkout. Published helper images use `ghcr.io/nukehub-dev/nukelab-volume-helper`.
- Each management command exposes `cmd_<name>`, `help_<name>`, and `parse_<name>_args` when it accepts flags.
- Environment-file helpers live in `scripts/lib.sh`:
  - `load_env_file` exports active KEY=VALUE lines from a file.
  - `_read_env_into_assoc` reads active KEY=VALUE lines into an associative array without exporting.
  - `_assoc_has_key` tests associative-array key membership.
  - `init_env` accepts an explicit `NUKELAB_ENV_FILE` path, used by disposable stacks and detached launchers; normal commands leave it unset.
- `scripts/tests/run.sh` runs every hermetic `scripts/tests/test_*.sh` regression. Tests must not need a container engine, network, running stack, or operator env file. `selftest` and the CI `Test Scripts` job run the suite.
- `detect_engine` honors a pre-set `COMPOSE` command for compatibility rehearsals. `nukelabctl` honors `NUKELAB_PROJECT_OVERRIDE`, `NUKELAB_STATE_FILE_OVERRIDE`, and their `NUKELAB_DEV_*` counterparts for isolated disposable stacks; production commands leave them unset.
- A missing `HOME` resolves through the account database (or a temp directory) so detached verifiers and service managers can still acquire the lock and let Docker read its client config.
- `check-env` and `sync-env` compare local env files against `.env.example`.
  `check-env` is read-only; `sync-env` appends missing keys without overwriting
  existing values and never removes stale keys without operator consent.
- `storage` (`scripts/manage.d/storage.sh`) is a read-only report (optional
  `--json`, schema `nukelab.storage/v1`) for host/engine data-root usage,
  images, database volumes, toolchain caches, and NukeLab-labeled orphans. Its
  shared inventory/classification helpers in `scripts/lib.sh` protect running,
  current/rollback, environment-template, and approved-revision images,
  database user volumes, shared compose volumes, and toolchain caches; it
  never pulls, prunes, writes state, or prints secrets/owner identifiers.
- `clean` (`scripts/manage.d/clean.sh`) removes only explicitly scoped,
  unprotected, enumeration-based resources. Default scopes are
  `stopped-containers`, `build-cache`, and `dangling-images`; `old-tags` and
  `orphans` are opt-in. `--dry-run`/`--report` is mutation-free (and skips the
  dispatcher lock); database-dependent scopes fail closed when protection
  metadata is unavailable. Never use blanket volume/image prune commands or
  delete protected images/user volumes.
- Security scanning helpers live in `scripts/security/`; container image scans and SBOMs include the volume helper when it is built locally. `generate-release-sbom.sh` is the release path: it scans only a digest-qualified published image with a pinned Syft image, normalizes CycloneDX deterministically, and fails on empty/invalid/oversized output. `check-signed-commits.sh` supports `--strict` alone (branch history) or `--strict --range <base>..<head>` (exact bounded range; empty ranges pass). `nukelabctl security --signed-commits-range=<base>..<head>` supplies the range; CI computes it per event (PR base..head, push before..after, skipping gracefully on an empty/all-zero before SHA) and keeps the check advisory (`continue-on-error`) until PENT-NKL-007 signing adoption and GitHub branch protection are in place, so legacy unsigned history stays excluded by ranging.
- `scripts/security/check-base-image-drift.sh` is the scheduled base-image review helper. It parses the same tracked Dockerfiles and skip conventions as `check-base-image-pinning.sh`, resolves each `image:tag` with `docker buildx imagetools inspect --raw` (manifest only, no layers), deduplicates repeated tags, and compares the pinned digest against both the tag's index digest and the selected platform manifest digest. It writes deterministic `file:line image pinned current` rows and exits 0 (no drift), 1 (drift), or 2 (resolution/configuration failure). It never echoes registry stderr or credentials. The scheduled `Base Image Digest Review` workflow opens or updates one stable-title issue on drift, closes that issue when the same review is clean, and is not a pull-request gate.
- Doctor recovery/registry preflight helpers live in `scripts/doctor/preflight.sh` and are sourced by `scripts/manage.d/doctor.sh`. They are read-only: SELECT-only `psql` queries, local image inspection, and container path checks; they never pull images, start/stop containers, migrate, print executor IDs, or print credential contents. A stopped or unreachable database is reported as unavailable (a warning at most), not as a doctor failure.
- `doctor --post-upgrade` is the read-only deployment verifier implemented in `scripts/doctor/post_upgrade.sh`. It never writes, migrates, restarts, pulls, or prints credentials, payloads, mounts, owner identifiers, or raw errors. Required checks are bounded by `DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS` and cover required service containers, API health and release version, running service image identity (including digest-pinned references), Alembic head compatibility, Celery worker heartbeat and Beat presence, unresolved recovery rows, and optional batch-job tables. Worker readiness requires a fresh running single-process heartbeat whose `container_id` and exact `container_started_at` match the current `${prefix}-celery-worker`; the identity is re-inspected after the query, and historical rows never satisfy readiness. `DOCTOR_API_PROBE=local` verifies only the data/app services (postgres, redis, backend, Celery worker/Beat, PgBouncer when enabled) and skips Traefik, the frontend container and frontend image identity; it reads the release version from the running backend process because maintenance blocks the public status route. `--allow-maintenance` accepts the expected 503 maintenance state only for the local probe; public verification always requires a healthy 200 through ingress. `DOCTOR_API_BASE_URL` and `DOCTOR_CONTAINER_PREFIX` select an isolated stack. Initial ingress connection failures are retried with `DOCTOR_INGRESS_RETRIES` / `DOCTOR_INGRESS_RETRY_DELAY_SECONDS`. Missing optional batch tables are reported as not installed, not failure. Exit `0` means all required checks pass; `1` means one failed; warnings do not fail. Default `doctor` stays a stopped-stack-tolerant host preflight.
- `doctor --pre-upgrade` is the read-only pre-downtime preflight implemented in `scripts/doctor/pre_upgrade.sh`. It checks engine/Compose reachability, effective config rendering, the requested release’s local image identity, rendered production settings (including weak default secrets), current schema compatibility with the candidate Alembic head, maintenance state, the live-work drain guard, and effective proxy/config compatibility. It never writes, migrates, restarts, pulls, or changes the running stack. Release identity requires pinned references, one backend image ID across backend/worker/Beat, the backend’s baked `APP_VERSION`, and frontend evidence tied to `--expected-version`. A present OCI `org.opencontainers.image.version` label must match. For unlabeled images only, the local expected-version tag must resolve to the same image ID. Missing images cause zero pulls. Proxy validation derives the static/dynamic config from the rendered Traefik command and mounts, including site overlays, and runs the exact local proxy image read-only without ports, sockets, live certs, or network. It reports each app service’s effective image reference and the active Compose/overlay source that supplied it, includes expected/observed version, effective ref, and source overlay on mismatches, and emits an advisory for legacy worker-session overlays. The drain guard covers server rows, queued/active/uncertain launches, active/cancelling/recovery-required batch jobs, pending/in-progress/recovery-required volume backups and restores, durable volume-operation guards, and live server/launch/job/recovery containers; unavailable observations fail closed.
- `update` verifies that pinned candidate images are present locally and that the effective Compose configuration renders before reporting success; it must not use `compose run --pull`. `db-migrate` keeps its snapshot/restore contract and detaches stdin for non-interactive probes.
- `lint` aggregates failures across selected targets and exits nonzero if any tool fails, including failures inside backend/frontend subshells. A later successful formatter or target must not erase an earlier failure; `--fix` follows the same exit-status contract.

## Work Guidance

- 4-space indent; `case` labels indented; redirects spaced (`> /dev/null`); binary operators (`&&` / `||`) may start a line. `shfmt` enforces this via `.editorconfig`.
- Every `scripts/manage.d/*.sh` module starts with `#!/bin/bash` for shellcheck.
- Add new shared helpers to `scripts/lib.sh`; do not duplicate them across modules.
- Unknown flags must be rejected with `die "Unknown option for <cmd>: $arg"`; never silently swallow them.
- `set -E` ERR trap is active; append `|| true` when invoking tools that legitimately return non-zero (e.g., `shfmt -l`, `git describe`).
- `_acquire_lock` uses `flock` on a persistent fd (noclobber pidfile fallback); modules must not replace the dispatcher's EXIT/INT/TERM traps — lock cleanup chains through `_release_lock` from the existing traps.
- Do not hardcode the version string or names of named volumes/services; use `_nukelab_version` and `_backend_services`. Discover compose-managed volumes via the `com.docker.compose.project` label rather than hardcoded name prefixes.
- Git tags (`vX.Y.Z`) are the release source of truth. `scripts/bump-version.sh X.Y.Z` syncs `VERSION`, the frontend package and lockfile, and `CHANGELOG.md`. The backend version comes from the CI `APP_VERSION` build arg and falls back to `0.0.0-dev`. Keep the script's printed next steps aligned with the [root release instructions](../AGENTS.md#releases), including the roadmap closeout after tagged verification. Its printed tag command is signed (`git tag -s vX.Y.Z`; format comes from maintainer git config — the v2.4.x tags are SSH-signed).
- `_backend_services` returns a space-separated string meant to word-split; do not quote it at the call site (`# shellcheck disable=SC2086`).
- `is_backend_container_running` resolves the `backend` service through the active Compose project first, with an engine fallback on `${NUKELAB_CONTAINER_PREFIX:-nukelab}-backend`. Keep it project-aware so isolated stacks and custom container names work.
- Environment build order matters: `manage.d/build.sh` builds `services/build-auth-sidecar.sh` before any `env base` build (base embeds the sidecar binary), then `conda-base`, then `workspace`/`dev`. `build-all.sh` mirrors that order. Keep the sidecar first when touching build orchestration.
- When adding or changing `nukelabctl` commands, targets, or flags, update
  `scripts/nukelabctl-completion.bash` so bash tab-completion stays in sync.
- `db-migrate` takes an automatic `pg_dump` snapshot before running
  `alembic upgrade head`. The snapshot is written to `backups/` with the name
  `pre-migrate-<NUKELAB_VERSION>-<current-revision>-<timestamp>.dump`. If the
  backup fails, the migration aborts. If the migration then fails, the exact
  `./nukelabctl restore <file>` command is printed. Use `--no-backup` to skip
  the snapshot when you have already arranged your own protection. `restore`
  stamps `head` by default; `--stamp <revision>` (a dispatcher value option,
  so the revision is never mistaken for the backup target) stamps the
  pre-migration revision recorded in a rollback snapshot filename. It
  resolves PostgreSQL through the active Compose project and stamps via a
  one-off backend container when no backend is running.
- `backup` (in `scripts/manage.d/backup.sh`) verifies the plain-SQL dump
  (pg_dump header marker plus a `<dump>.sha256` sidecar that passes
  `sha256sum -c`), records the success epoch in `backups/.last-backup-success`
  and, when `NUKELAB_BACKUP_STATUS_DIR` is set, the Prometheus textfile gauge
  `nukelab_backup_last_success` there. `--retention-days N` prunes routine and
  pre-migration backups older than N days after a verified dump: the newest
  backup is never deleted, in-retention pre-migration snapshots are kept,
  sidecars are removed with their dump, and only file names are logged.
  Scheduled backups are host units in `scripts/systemd/` (systemd
  service/timer plus a cron.d variant, operator-installed); they are never
  Celery tasks.
- `upgrade` (in `scripts/manage.d/upgrade.sh`) is the shipped controller for
  the pinned-upgrade runbook: phases preflight → stage → drain → barrier →
  checkpoint → migrate → readiness → open, plus image-only `--rollback`, a
  mutation-free `--dry-run`, `--prepare` (capture running previous-release
  identity and overlay snapshots before target edits), `--status`, and
  agreement-checked `--resume`.
  It captures previous identity from running containers and rendered Compose
  as well as env pins, records disagreements with the running identity taking
  precedence, snapshots active overlay files/config hashes with literal
  secrets redacted, and refuses to auto-restore a redacted snapshot.
  Image-only `--rollback` verifies effective refs/digests resolve to the
  recorded previous images and restores recorded overlays/pins; it refuses
  candidate-pinning overlays, redacted snapshots, or schema mismatches.
  It runs detached (SSH-independent), holds a cross-phase flock, and keeps a
  durable record (`state.env`, `job.log`, checkpoint + sha256; never secret
  values) under `/var/backups/nukelab/upgrades/` by default
  (`NUKELAB_UPGRADE_RECORD_DIR` overrides). Readiness (and image-only
  rollback) waits a bounded interval (`NUKELAB_UPGRADE_WORKER_WAIT_SECONDS`,
  default 120) for the just-started worker's first heartbeat for its exact
  container incarnation before invoking the single-shot local doctor. It
  composes the existing
  primitives (`update`, both doctors, `db-migrate --no-backup`) and the
  canonical maintenance helpers in `scripts/lib.sh`
  (`_nukelab_maintenance_persist`/`_clear`: `SettingService.save_maintenance`
  via the private backend path, DB-verified, bounded recreate on clear);
  it must not fork doctor logic. Resume refuses on any disagreement in
  revision, checkpoint hash, or data-container IDs.
  `NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true` skips only the stage pull/build
  (for disposable rehearsals that pre-stage pinned local images) while the
  local candidate verification still runs; production upgrades leave it
  unset. Detached launches pass that seam, `NUKELAB_UPGRADE_SKIP_ENV_EDIT`,
  `NUKELAB_UPGRADE_RECORD_ROOT`, and `NUKELAB_CONTAINER_PREFIX` through the
  sanitized environment. The manual runbook in
  `docs/operations/PRODUCTION-DEPLOYMENT.md` remains the fallback/reference
  procedure and the source of the stop conditions.

## Verification

```bash
./scripts/tests/run.sh
./nukelabctl selftest
./nukelabctl lint shell
```

## Child NAD Index

- `ci/AGENTS.md` — Reproducible CI helpers for the disposable browser-e2e stack.
- `tests/AGENTS.md` — Hermetic shell regression tests and the test runner.
