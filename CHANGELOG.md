# Changelog

All notable changes to the NukeLab platform are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

Releases are cut with `scripts/bump-version.sh X.Y.Z`, which stamps the
`[Unreleased]` section below and syncs the version across `VERSION`,
`frontend/package.json`, and `frontend/package-lock.json`. Git tags (`vX.Y.Z`)
are the release source of truth; CI builds container images tagged with the
release version and drafts a GitHub Release from the matching changelog
section.

## [Unreleased]

## [2.6.1] - 2026-12-21

### Changed

- The workspace environment image now includes `bubblewrap` for NukeCAD
  sandboxed script authoring (the runtime container must also allow
  unprivileged user namespaces).

### Fixed

- Server creation now accepts existing OAuth usernames containing email
  characters (`@`, `.`, `+`) or Unicode letters instead of failing with
  `400 invalid_username`; unsafe path/label characters remain rejected.

## [2.6.0] - 2026-12-21

### Added

- Digest-pinned upgrade hardening: `./nukelabctl upgrade --prepare` captures
  the running previous release, effective Compose files, and secret-redacted
  site-overlay snapshots before target edits; preflight reports each app
  service's effective image and supplying overlay and flags legacy
  worker-session overlays; rollback verifies effective image agreement and
  restores recorded overlays and pins. The strict upgrade rehearsal now covers
  digest-pinned overlays and pre-edited env pins, including secret-free records.
- Read-only storage visibility: `./nukelabctl storage [--json]` reports host
  and engine data-root usage, build cache, classified image sets, database
  volume usage/dormancy, and NukeLab-labeled orphan containers/volumes without
  mutations or secrets.
- Safe scoped cleanup: `./nukelabctl clean` now supports `--dry-run`/`--report`
  and explicit `--scope` selection (`stopped-containers`, `build-cache`,
  `dangling-images`, `old-tags`, `orphans`) while protecting running,
  current/rollback, template, and approved-revision images plus user/shared
  volumes and toolchain caches; database-dependent scopes fail closed.
- Missing-environment-image recovery UX: starts, restarts, and pinned recreation
  of servers whose local runtime/toolchain artifact is gone now fail closed with
  `artifact_missing` plus bounded recovery metadata instead of silently
  substituting a newer image; server views offer a prefilled **Deploy new
  server from current environment** path that preserves eligible data volumes,
  and admin revision views expose per-image artifact availability before
  cleanup.

### Changed

- Existing servers remain pinned to their approved launch revision; a changed
  environment template applies only to new deployments. Admin revision
  availability probes are read-only and expose no local image IDs or host
  paths.

## [2.5.1] - 2026-12-19

### Fixed

- Runtime-composed toolchains now export `NUKE_DIR` pointing at the mounted
  toolchain root, so NukeIDE auto-configures the toolchain Python environment
  and toolchain discovery finds `/opt/nuke`; batch jobs receive the same value.
- The base environment image creates `/usr/local/lib/nukelab` with traversable
  permissions so `libnukelab_cpu.so` loads under the non-root runtime instead of
  being ignored by the dynamic loader.
- Failed template image pulls and local image resolution errors now return the
  typed `artifact_unavailable`/`artifact_missing` error instead of the
  misleading operator-recovery message; the UI reports the unavailable image
  clearly.

## [2.5.0] - 2026-12-17

### Added

- First-run onboarding: durable per-user checklist state (plan/environment/
  volume/launch/open checked from real signals, dismissible/reopenable),
  starter plan/environment defaults resolved server-side (exactly one eligible
  starter wins, stale saved defaults fall back), a `/getting-started`
  quick-start page, a best-effort welcome email on account creation, and an
  admin activation report (`GET /admin/analytics/activation`: started/opened
  percentages and median time-to-first-start by registration cohort).
- Environment image assurance: the workspace browser lane now live-smoke-tests
  the `dev` image and a workspace server composed with a fixture toolchain
  (manifest values asserted in-runtime), `toolchain-manifest-smoke.sh` asserts
  the conda-base manifest generator output, and a scheduled Environment Image
  Scan Trivy-scans all four environment images and reports findings in one
  tracked issue.

- Saved job templates: owners can save a reusable batch-job payload (revision,
  plan, volumes, command, declared outputs, retry policy, and logical workload
  secret) from the new-job dialog via “Save as template”, list/use/delete them
  from the Jobs page, and prefill a new submission from one. Templates store
  current logical ids only — no frozen snapshots and no start time — name
  conflicts return 409, and every choice is revalidated at submission.
- GPU batch jobs: plans with `gpu_limit > 0` and `allow_batch_jobs` can now
  run batch jobs. Admission reserves exclusive devices from the shared GPU
  pool inside the admission transaction (journaled as
  `batch_jobs.reserved_gpu`/`reserved_gpu_devices` before any runtime
  create), waits as `gpu_wait` when the pool is exhausted, fails as
  `gpu_unavailable` when GPU support is disabled, and counts reserved GPUs
  toward the owner's GPU quota. Devices release only in the fenced terminal
  path after executor-termination proof (recovery-required rows retain
  them); the batch container profile carries the same CDI (Podman) /
  NVIDIA (Docker) device requests as interactive servers. A real-GPU smoke
  test remains an open hardware gate.
- Multi-volume batch jobs: a submission can mount up to four additional volumes
  read-only at `/inputs/<name>` beside the single read/write `/work` output
  volume. Inputs may be the owner's private volumes or workspace-shared
  volumes the submitter can read (write access is not required); the output
  volume stays owner-private only. Admission revalidates every input and
  holds an exclusive writer guard on all mounted volumes, so revoking access
  while queued fails the job before it starts. Clone, retry children,
  parameter sweeps, and recurring schedules carry the same frozen inputs,
  and job detail lists each input mount.

- Server pause/resume: running servers can be paused in place and resumed
  without losing their container, mounts or GPU devices. Paused servers are
  not billed hourly compute credits (and paused time is excluded from final
  billing reconciliation and from idle/max-runtime clocks), but their quota,
  host-pool and GPU reservations are retained until they are resumed and
  stopped or stopped directly. Schedules treat start as resume, stop as
  stop-and-release and restart as unpause-then-restart on paused servers.
  Externally paused containers are reported with the first-class `paused`
  status.
- Composed server snapshots: plans with snapshots enabled can capture a
  stopped or paused server as verified launch provenance plus one offline
  backup per mounted volume (`POST /servers/{id}/snapshots`), and restore a
  ready snapshot to a new server from freshly restored volumes through the
  approved recreation flow. Deleting a snapshot does not delete its volume
  backups, which follow normal backup retention.
- Shared-but-offline volume backups: a workspace-shared volume can now be
  backed up while detached/offline by its owner or any member with effective
  read-write access (read-only members are rejected). Backups are owned by
  their creator and record the source visibility/workspace; restores still
  create a new private volume owned by the requester and are never
  re-shared. Live capture of attached volumes is unchanged (still refused).
- Log downloads: `GET /servers/{id}/logs/download` and
  `GET /jobs/{id}/logs/download` stream bounded plain-text attachments with
  the same ownership/scope rules as the JSON log endpoints; the server and
  job log viewers now download through these endpoints.
- System webhooks: admins can configure platform webhook endpoints in Admin →
  Settings (job/server/recovery/alert event families, enable/disable, one-time
  signing secret with rotation, last-delivery status). Deliveries are signed
  per endpoint from celery-worker after the originating commit, so a broken
  receiver never changes a job, recovery, or alert result. Cloud-metadata
  and link-local targets are blocked; private/internal receivers are
  allowed. Alert rules' webhook URLs now actually deliver. Server lifecycle
  events (`server.started`, `server.stopped`, `server.failed`) now emit to
  `notify_servers` endpoints after the lifecycle commit, with payloads
  bounded to the server id, state, and outcome code.
- Cosign image signing: tagged release builds now keyless-sign all eight
  GHCR images (backend, frontend, auth-sidecar, volume-helper, and the four
  environment images) by digest with Cosign via GitHub OIDC (no secrets),
  alongside the build-provenance/SBOM attestations. The release workflow
  verifies every signature fail-closed, bound to this repo's CI workflow
  identity and the GitHub Actions issuer. First live verification happens
  on the next tagged release.
- Scoped workload secrets pilot for batch jobs (disabled by default):
  owners can store named secrets (optionally scoped to one environment
  template) through JWT-only `POST/GET /workload-secrets` routes with
  rotate/revoke; values are AES-256-GCM encrypted with dedicated
  `WORKLOAD_SECRET_ENCRYPTION_KEYS` and are write-only (metadata-only
  responses, `no-store`). A job submission (`secret_id`) pins the resolved
  version; admission and the worker revalidate the pin before start and
  deliver the value to `/tmp/.nukelab-secret/secret` in the created container
  just before start, removing it with container cleanup. Enable with
  `BATCH_JOBS_SECRETS_ENABLED=true` plus configured keys on both the backend
  and celery-worker.

- Queue start estimates: owner queue entries now report a fit-based estimate
  (`eta_seconds`, `blocking_reason`, `ahead_count`) simulated against currently
  available capacity/GPU/volumes. An estimate is only shown when the request
  fits the current pool; otherwise the UI reports the estimate as unknown with
  the blocking reason. Optional aging promotion (`QUEUE_AGING_*`, off by
  default) can promote long-waiting entries at dispatch time.
- Scheduled batch submission: jobs can be submitted with a future start time
  and stay dormant (no queue deadline, no credit hold) until admission
  activates them and rechecks revision, plan, volume, cohort, and paid-plan
  policy. Recurring job schedules submit a frozen job payload on a cron
  cadence from the scheduler beat, with per-occurrence idempotency so retries
  cannot double-fire.
- Batch job retries and parameter sweeps: submissions can freeze a retry
  policy (total attempts with capped exponential backoff). A proof-backed
  failure or timeout respawns as a new child job after its backoff — terminal
  rows are never rewritten, cancelled/expired/recovery-required/policy
  failures never retry, each attempt bills separately under a worst-case
  per-chain credit cap, and a periodic scan re-drives spawn intents after a
  crash without duplicating children. Parameter sweeps submit a group of argv
  variants atomically (all-or-nothing under the owner's queue caps) with
  derived group status and one group-cancel action; job detail shows the
  full attempt chain.
- Schedule-engine fixes: server and job schedules now compute next runs in
  their named timezone (DST-aware, stored as naive UTC), skip occurrences
  missed beyond a grace window with a counted `missed_count`, back off
  exponentially after failures instead of refiring every scheduler tick, and
  record bounded per-run fired/skipped/failed history.

- Volume file transfers and declared job outputs: owners can upload files into
  a volume folder (streamed to a hidden temp file and renamed into place under
  the volume writer guard, with upload-size and volume-quota caps) and download
  a whole folder as a bounded tar.gz snapshot. Batch jobs can declare expected
  output files under `/work` at submission; the terminal result records whether
  each declared file exists and its size, shown on the job page with per-file
  downloads and deep links into the volume browser.
- Password recovery and email verification: enumeration-safe reset requests
  with hashed, single-use, expiring tokens delivered by the celery worker;
  reset confirmation revokes existing sessions; admins can issue a reset for
  a user with a reason. Email changes clear verification and issue a fresh
  verification token (login is not gated on verification). OIDC ID tokens are
  verified against the provider JWKS, email-based account linking requires a
  verified email claim, and OAuth users store their real issuer/provider.
- Programmatic batch-job access: API tokens can carry `jobs:read`, `jobs:submit`,
  and `jobs:cancel` scopes for owner-only job routes (admin routes stay
  JWT-only); owners can bulk-cancel up to 50 jobs with per-item results, admins
  can bulk-cancel with one audited reason per job, and jobs can be
  cloned/resubmitted with optional argv/runtime overrides (blocked while a job
  needs operator verification).
- `./nukelabctl upgrade` is a shipped controller for pinned upgrades: it runs
  the documented cutover phases (preflight, stage, drain, barrier, verified
  checkpoint, migrate, local readiness, public open) as a detached,
  SSH-independent job holding a cross-phase lock, with a durable record
  (releases, image/container identities, revisions, checkpoint + SHA-256),
  a mutation-free `--dry-run`, `--status`, agreement-checked `--resume`,
  and image-only `--rollback`. It composes the existing `update`, `doctor`,
  and `db-migrate` primitives; the manual runbook remains the reference and
  fallback.
- Shipped host-scheduled database backups: `scripts/systemd/` units (systemd
  service/timer and a cron.d variant) run `./nukelabctl backup
  --retention-days 30` daily. `backup` now verifies the plain-SQL dump header,
  records and self-checks a sha256 sidecar, prunes expired routine and
  pre-migration backups (never the newest), and records the last-success
  epoch in `backups/.last-backup-success` plus an optional Prometheus textfile
  gauge (`nukelab_backup_last_success`).
- Monitoring coverage: generalized `NukeLabTargetDown` across all scrape
  jobs, Celery queue-backlog, batch recovery/cleanup, and stale-backup alerts;
  a provisioned **NukeLab Jobs & Recovery** Grafana dashboard (read-only
  provider in the NukeLab folder); and an Alertmanager webhook alongside
  email on the critical route (`ALERTMANAGER_WEBHOOK_URL`).
- TOTP two-factor authentication (admin-first): users can enroll an
  authenticator app from Profile settings (secret + setup URI shown once,
  eight single-use recovery codes), confirm with a live code, and disable
  again with their current password. Password sign-in then requires the
  second factor through a short-lived pending-token challenge with replay
  and recovery-code protection. Setting `AUTH_REQUIRE_2FA_FOR_ADMINS=true`
  forces ADMIN_ACCESS accounts through enrollment at sign-in (via the
  pending-token setup flow, never a lockout); it defaults to off.
- Hermetic shell regressions cover the signed-commit, base-image pinning,
  base-image drift, backup, and monitoring-config helpers.
- Admin audit coverage is explicit and fail-closed for plan mutations and
  user administration: creates, updates, activation/deactivation,
  per-user/workspace plan access, role changes, disable/enable, deletion,
  and impersonation issuance stage an audit row in the mutation transaction
  (an audit outage blocks the change). Permanent plan deletion now requires
  a bounded reason, prompted in Admin → Plans. The generic audit middleware
  no longer duplicates these pockets and resolves nested and
  `/api/admin/...` targets correctly.
- Bundle-size budget check: `frontend/scripts/check-bundle-size.mjs`
  (`npm run bundle:check`) reports dist assets by class (entry, shared
  vendor, route chunks, CSS) against per-class budgets calibrated from the
  2.5.0 baseline build. It runs report-only in the Lint Frontend CI job
  (warnings, never blocking); `--enforce` makes violations fail the check.
  Vite warns past 400 kB chunks, sourcemaps are emitted hidden and deleted
  from the frontend image build, so maps no longer ship in the runtime
  image (they were ~9.7 MB of the tested dist).
- Accessibility gates: `eslint-plugin-jsx-a11y` runs at warn level in the
  frontend lint, and a Playwright axe spec (`e2e/accessibility.spec.ts`)
  covers login, dashboard, the deploy dialog, jobs, and admin jobs. Icon-only
  controls across the shell (sidebar, headers, notifications, server-row
  actions, mobile table selection) gained accessible names, the login page
  gained a main landmark, and volume-size inputs are labelled. The spec
  waives only `color-contrast`, with the dark-theme palette rationale
  recorded in the spec.
- Playwright flake reporting: CI browser jobs emit a JSON report and
  publish a non-blocking retry-then-pass flake list per job
  (`frontend/scripts/report-flakes.mjs`, `playwright-flakes-*` artifacts).
  Required-gate semantics are unchanged.
- Load baseline revalidated: Locust smoke (1 user/60s) and baseline
  (50 users/5m) ran against a local dev stack with zero failures (baseline
  p95 16 ms over 2,657 requests); results and run caveats are recorded in
  `backend/tests/load/README.md`.

### Changed

- Removed the legacy `GET /api/servers/{id}/queue-status` endpoint; queue
  discovery is served by the owner-scoped `/api/server-queue` routes.
- Signed-commit CI now checks only the event range (pull-request base..head or
  push before..after) instead of full branch history, so legacy unsigned
  commits are excluded; the check remains advisory until PENT-NKL-007 signing
  adoption and branch protection are enabled.
- Release attestation verification now covers all eight published images,
  including every environment image, and `scripts/bump-version.sh` prints a
  signed tag command (`git tag -s`).
- The upgrade rehearsal's strict forward phase now drives the shipped
  `./nukelabctl upgrade` controller against the disposable stack instead of
  hand-stepped commands, and its fallback restores the controller checkpoint
  (`restore --stamp`) when the previous and candidate Alembic heads differ,
  keeping the image-only fallback only for matching heads. `restore` now
  resolves PostgreSQL through the active Compose project and can stamp from
  a one-off backend when the application is stopped.
- The upgrade rehearsal can inject controller faults inside the strict
  forward phase (`REHEARSAL_INJECT=writer-failure,migration-kill,session-loss`):
  a poisoned candidate backend must fail the migrate gate closed with the
  checkpoint intact, a SIGKILLed Alembic migration must terminate failed
  without starting candidate writers and resume to the candidate head
  exactly once, and a detached controller must survive SIGHUP to its
  launcher session (SSH loss) and finish `--status`-visible and complete.

### Fixed

- Secret Scan false failure on every pull request: full-history gitleaks
  scans failed on one historic example access token in the deleted
  `docs/phase1-completion.md` (expired dev token). Its fingerprint is now
  recorded in `.gitleaksignore`; verified locally with no leaks over the
  full history.
- Notification events are reconciled end to end: batch-job completion/cancellation,
  volume-recovery completion/failure, schedule execution, and queue expiry now
  deliver through the preference-gated notification service with registered
  event keys and in-app-only defaults, and the settings page lists the same
  catalogue. Dead queue-position and server-backup preferences were removed.

## [2.4.1] - 2026-12-12

### Added

- Read-only `./nukelabctl doctor --pre-upgrade` verifies the requested release
  image identity (tags or verified digests, baked backend version, consistent
  backend/worker/Beat and frontend artifacts), rendered production settings,
  schema compatibility, maintenance state, the effective proxy configuration,
  and the full live-work/recovery drain guard before downtime.
- An isolated forward/fallback upgrade rehearsal and an opt-in `Upgrade
  Rehearsal` workflow exercise the strict shipped operator path with the
  production Compose CLI version and upload image, revision, checkpoint and
  timing evidence.
- A hermetic shell regression suite under `scripts/tests/` runs in `selftest`
  and the `Test Scripts` CI gate; shell linting is also a required CI job.

### Changed

- `./nukelabctl doctor --post-upgrade` retries transient ingress connection
  failures, bounds the whole run with a deadline, detaches stdin from every
  probe, verifies digest-pinned image identity, and can probe the backend
  container locally when ingress is closed. Local mode verifies only the data
  and application services (no Traefik, frontend or frontend image identity)
  and reads the release version from the running backend process.
  `--allow-maintenance` applies to the local probe only; public verification
  requires a healthy `200` through ingress. Worker readiness requires a fresh
  heartbeat whose container ID and exact start time match the currently running
  Celery worker; historical rows never satisfy it.
- `./nukelabctl doctor --pre-upgrade` binds frontend identity to the requested
  release through the OCI `org.opencontainers.image.version` label. For
  unlabeled images, the local expected-version tag must resolve to the same
  image.
- `./nukelabctl update` verifies pinned candidate images and effective Compose
  rendering before reporting success. `db-migrate` keeps its snapshot contract
  and detaches stdin for non-interactive probes.
- The upgrade runbook keeps ingress closed through a verified checkpoint and
  the local readiness gate, then clears maintenance through the private backend
  path and re-verifies locally before starting the frontend and proxy. It
  closes ingress after a public verification failure and rolls back the images
  on a compatible live schema, preserving writes since the checkpoint. This
  release shares Alembic revision `d42cf30ea917` with v2.4.0.
- The upgrade rehearsal runs in strict mode by default and requires the shipped
  preflight, migration and post-upgrade verifier; skips and direct-migration
  fallbacks fail the release rehearsal. It stops and verifies ingress and
  writers before the checkpoint, uses the shipped plain-SQL checkpoint verified by loading it into a
  scratch database, uses `--pull never` for targeted startup, exercises busy and
  drained preflight, cold maintenance, historical-heartbeat rejection, private
  clear and public recovery, and records lifecycle state at each gate.
- Application image publication in CI now depends on the shell lint and script
  test jobs; a failing or cancelled shell gate leaves image pushes unreachable.
  Published and rehearsal app images carry the OCI version label.

### Fixed

- The backend Docker healthcheck accepts HTTP 200 `healthy` and the expected
  HTTP 503 `maintenance` response, so Celery worker and Beat can cold-start
  while persisted maintenance is enabled. Shutdown, transport failures,
  malformed bodies and unrelated 503s remain unhealthy.
- The upgrade runbook clears persisted maintenance through a tested private
  backend command plus a backend recreate, because each uvicorn worker caches
  the flag and the admin UI/API only updates the worker that handled the
  request.
- A stale frontend tag or digest fails preflight. A conflicting OCI version
  label fails even when an expected-version local tag points to that image.
- A fresh historical Celery heartbeat row no longer satisfies readiness; the
  verifier requires the current worker container ID and exact start time and
  rejects a worker that changes during verification.
- Ingress-stop and checkpoint failures now abort the rehearsal before any
  candidate writer starts; stop errors are no longer ignored.
- The interrupted-readiness rehearsal requires a terminated waiter and a
  successful retry against live ingress.
- Production Compose now passes `SESSION_SECRET` to `celery-worker` and
  `celery-beat`, and gives Beat the same `APP_ENV`, `DEV_MODE`, and
  `JWT_SECRET` semantics as the worker, so production settings validation no
  longer requires a worker-only overlay.
- `check-env` accepts the supported optional keys that `.env.example`
  comments out (`COMPOSE_OVERLAYS`, `NUKELAB_IMAGE_TAG`, `NUKELAB_VERSION`,
  `XFS_QUOTA_DEVICE_PATH`) while still reporting missing, unknown and retired
  keys; messages list key names only.
- `nukelabctl` resolves a usable home directory when `HOME` is unset, so
  detached operator and service-managed launchers do not abort before running
  the verifier.

## [2.4.0] - 2026-12-01

### Added

- Single-run batch jobs for approved environments, CPU plans, and private work
  volumes. Owners can submit and cancel jobs, follow their status, and read
  retained results and logs from Jobs.
- Opt-in paid batch plans reserve the maximum cost at submission, charge for
  verified runtime, and release the unused authorization.
- Admin Jobs gives authorized operators a cross-owner view and reason-audited
  cancellation and reconciliation.
- Plans can be configured for servers, batch jobs, or both. The deploy dialog
  and dashboard preselect current catalog defaults for guided first launch.
- Batch job completion notifications, bounded log retention, and recovery
  metrics.
- `./nukelabctl doctor --post-upgrade` checks deployment health, image and schema
  compatibility, workers, and unresolved recovery rows.

### Fixed

- Interrupted batch operations retain reservations, volume guards, and paid
  holds until resolved. Recovery can remove an identified preparation helper
  or never-started container when the daemon evidence supports release.
- XFS quota ownership keeps project IDs and hard limits independent across
  volumes. Required batch admission verifies the exact Docker volume and its
  kernel-enforced cap.
- Stopped-server plan changes recheck eligibility before committing and
  preserve the original configuration if interrupted or rejected.
- Queued paid jobs release their credit holds at expiry even when storage
  verification is unavailable. Server stop billing settles against locked
  spendable credits and leaves existing job holds intact.
- Deleting a verified legacy XFS volume clears its quota and project mapping.

### Security

- Batch workloads use approved immutable images, bounded resources, a
  read-only root filesystem, and no network. The work volume is reserved for
  the job until runtime termination is proved.
- Job access is owner-scoped by default. Cross-owner operations require
  explicit permissions, and interactive credit charges respect active holds.
- Malformed batch pilot allowlists are rejected during configuration loading.

Batch submission and paid plans default to disabled. See the
[batch job rollout and drain guide](docs/operations/OPERATIONS.md#115-batch-job-rollout-and-drain).

## [2.3.0] - 2026-11-22

### Added

- Crash-safe recovery foundation: per-process worker heartbeats with container
  incarnation identity, fenced operation heartbeats, and active approval reuse.
  Heartbeat age is an inspection trigger only; it never releases reservations
  or proves termination by itself.
- Registry-verified environment identity: bounded OCI/Docker registry
  resolution with Bearer/Basic authentication, exact platform manifest digest
  proof, optional registry-verified pulls, and a portable environment
  fingerprint for cross-install matching. Tag movement never creates a new
  approval automatically.
- A range-scoped signed-commit check for pull requests, pushes and release
  tags, so legacy unsigned history does not block new work.
- Cross-install environment manifests now match destination approvals by the
  portable fingerprint only; local-only manifests keep strict local revision
  matching. Admin operations visibility adds sanitized list/detail views and a
  proof-only reconcile action with no force path.
- `doctor` now reports recovery-journal, heartbeat, registry-verification,
  credential, and legacy-row state without mutating the stack.
- External Dockerfile base images are now checked by a strict `Base Image
  Pinning` security job included in `Security Gate`; a weekly review reports
  upstream tag drift in one tracked issue.
- Tagged release CI publishes deterministic CycloneDX SBOMs plus build
  provenance and SBOM attestations for every image, then verifies them with
  `gh attestation verify`. Normal branch CI does not run the release-only
  scans.
- Operators get a read-only cross-owner queue view, and owners get deduplicated
  recovery attention/completion notifications plus a bounded daily reminder
  for unresolved recovery-required work. Queue rows include sanitized
  owner/environment/plan names, requested resources and status summaries; the
  owner filter uses a directory picker when the operator can read users.
- Recovery operations show sanitized target and owner names, and environment
  revision history supports loaded-page portability/revocation filters, search,
  and copyable full IDs, fingerprints and manifest digests.
- Recovery metrics and alerts cover worker-heartbeat freshness, recovery-scan
  health, stalled or recovery-required operations, and registry-verification
  gaps. Scan freshness is persisted so the backend scrape reports work that ran
  in the Celery process.
- Queue `starting` requests are mapped to their launch operation. An orphaned
  request stays operator-visible until runtime absence is proved, and work is
  never blindly requeued or cancelled.
- A backup artifact cleanup interrupted after its durable `delete:<uuid>` claim
  is recovered only after the claimant is proven stopped; the retry rechecks
  mounts and either removes the artifact or records `delete_failed`.
- Volume backup/restore execution now heartbeats under its fenced operation,
  and proof-backed completion is applied by the reconciler only after artifact
  and helper-termination checks. The admin UI adds environment-revision and
  recovery-operation consoles; the console has no force or override path.
- A launch left `uncertain` by a crash may be adopted as success only when
  complete runtime and public-readiness proof is available; otherwise it stays
  protected for operator reconciliation.

### Changed

- Mobile page content and the bottom navigation dock respect iOS safe-area
  insets, so the last controls remain scrollable above the dock.
- Recovery scans now use partial indexes matching the active launch, backup and
  restore selection order. On a 100k/50k/50k seeded journal the three-query
  p95 dropped from 16.9 ms to 2.4 ms, so the 30-second scan no longer reads
  completed history.
- The root README architecture map is now a generated light/dark SVG pair
  selected by `<picture>`, with local brand icons embedded as data URIs and no
  CDN or runtime network dependency. The old HTML/PNG source was removed and
  docs CI verifies the generated SVGs against their checked-in generator.

### Security

- Updated the frontend nginx base to 1.31.9 with Alpine package upgrades, moved
  the shared environment base to Debian 13.7 and require
  `nginx >= 1.26.3-3+deb13u11`, and rebuilt the auth sidecar with Go 1.27.4.
  This picks up the nginx2root and related DSA-6642-1 fixes (CVE-2026-123007,
  CVE-2026-123633, CVE-2026-121810, CVE-2026-123634, CVE-2026-113425,
  CVE-2026-118899) plus current Go standard-library fixes.
- Upgraded Traefik from the end-of-life 3.6 line to 3.7.19, including fixes for
  the HTTP/1 opaque request-target routing/auth bypass, CONNECT connection-pool
  poisoning, and ReplacePathRegex traversal advisories. Enabled
  `global.aliasHeadersStrategy: delete` and bounded monitoring ForwardAuth
  response bodies.
- Refreshed frontend lockfile dependencies to clear all `npm audit` findings,
  including the seroval deserialization issue.
- Updated the backend runtime base to Python 3.13.18 on Debian 13.7, PyJWT
  2.14.0, and msgpack 1.2.3, and removed the unused pip/setuptools tools from
  shipped backend and volume-helper images. Trivy now reports no fixed
  HIGH/CRITICAL vulnerabilities in either image.

## [2.2.0] - 2026-11-20

### Added

- Required frontend test CI: Vitest units, Vite-only account-switch specs, a
  disposable real-stack browser suite (including direct gateway access), and the
  workspace/IDE gateway image job now block image publication. The browser jobs
  build the real base runtime, approve A/B fixture images, publish Playwright
  failure artifacts and clean up only their own stack resources.
- A combined real-stack acceptance scenario covers approved environment A, an
  offline private-volume backup and restore into a new volume, queued recreation
  with a capacity wait, owner/privacy checks, actual runtime identity, restored
  file hashes and a corrupted-artifact failure drill.
- The trusted volume helper is built, scanned, version-tagged and published as
  `ghcr.io/nukehub-dev/nukelab-volume-helper`; `pull`/`update` fetch an explicitly
  configured remote helper image.
- Owner-scoped offline private-volume backups and restore into new private volumes,
  with bounded storage, retention, protected recovery history and capability-gated UI.
  Requires an operator-configured private artifact bind and trusted local helper image.
- Saved launch provenance and sanitized environment export, with owner recreation
  and manifest import through currently approved revisions, plans and explicit
  volume choices. The UI shows the last verified launch and local-only limits.
- Owner-scoped waiting requests with typed queued acceptance, capability-gated
  queue polling, pending cancellation and duplicate-request navigation.
- Dashboard first-run guidance for users without servers, with a direct link
  that opens the deploy flow instead of leaving new users to find it.
- Admin first-run `/admin/setup` checklist for publishing an active public
  environment, making plans available to users and testing the first launch.
  Dashboard and deploy dialogs now show truthful prerequisite states when the
  catalog is incomplete.
- Fresh installs seed Small/Medium/Large plans visible to the `user` role;
  XLarge remains admin-only. Re-seeding never overwrites admin edits.
- Durable fenced lifecycle operations for start, restart, resize, stop and delete;
  pinned launch generations and reservations survive uncertain runtime outcomes.
- Shared launch orchestration reserves server, GPU and volume-mount identities
  before provisioning, with pinned runtime/toolchain artifacts and bounded queue
  dispatch selected by creation APIs and queue workers.
- Immutable toolchain cache preparation verifies artifact, platform and layout;
  live caches are never repopulated and uncertain helpers retain their locks.
  An opt-in isolated container test rehearses tag replacement while a reader
  keeps the original cache mounted.
- Backend foundations for durable queue requests, approved environment revisions,
  launch provenance, transaction-owned admission, and exclusive volume operations.
- Bounded archive validation and extraction into fresh destinations, with checksum,
  path/link, metadata, expansion and ownership checks.
- Configurable allocatable CPU, memory and disk budgets and queue policy settings.

### Changed

- The new waiting-request, environment-provenance and volume-recovery surfaces
  now follow the platform's bubble cards, semantic status pills, compact
  metadata, responsive drawers and mobile layouts.
- Volume recovery history uses full-width Backups/Restores tabs, opens
  restore-only volumes on Restores and avoids duplicating the summary grid.
- Plan administration now refuses to remove the last active plan, or the last
  active plan available to users, so the catalog cannot be made un-deployable.
  Admins can still edit resources, pricing, names and other plan fields.

### Fixed

- Notification toasts deduplicate by notification id and suppress recent replay
  on shell remounts, so queue/usage/volume page switches no longer repeat the
  same server-start event.
- Admin deep links and refreshes wait for the first profile fetch instead of
  redirecting to the dashboard while the persisted auth store is still empty.
- `./nukelabctl restore` accepts `--stamp <revision>` so a pre-migration rollback
  snapshot is stamped with the previous release's Alembic head instead of the
  running image's head. Compose now passes `DB_SCHEMA_GUARD` from `.env`.
- Queue-, schedule- and health-admitted servers now receive the same container
  hardening, server-auth, public URL and runtime settings as API-created
  servers; the Celery worker no longer silently spawns unhardened runtimes.
- A newly created empty private volume selected by a launch is initialized for
  the non-root runtime once; existing data volumes keep their permissions.
- Read-only runtime root filesystems provide a writable `/home`, so servers that
  mount only explicit data volumes can start.
- Recovery attachment/artifact checks ignore trusted platform containers that
  bind the private storage root, so child volumes can detach and retained
  backups can be deleted.
- Traefik is upgraded to a release compatible with Docker Engine 29's minimum
  API version, and Kombu is pinned to the version compatible with the pinned
  redis-py.
- Frontend permission evaluation now expands `*_read_all`/`*_write_all` grants
  into their owner-scoped implications, matching backend RBAC so admins can use
  queue, provenance and recovery controls, while a wildcard grant still covers
  future permissions.
- Admin bulk server actions now require server-write authority, a cross-user
  reason and the shared audit/notification path; they no longer bypass the
  owner bulk authorization contract.
- Offline server edits initialize newly selected empty volumes for the hardened
  runtime and refresh plan allocations and quota usage immediately.
- Runtime volume data ignores no longer hide volume API regression tests.
- Backup retention skips active restore pins and unsupported artifacts before
  applying its batch limit, so older pinned copies cannot block later cleanup.
- Recreation preview requires read and manage permissions/scopes so management
  tokens cannot read saved manifests through a metadata preview.
- Data mounts cannot shadow platform security paths or approved toolchain roots.
- Home-volume sharing warnings survive lifecycle edits and server deletion;
  resumed legacy mounts retain their usage history.
- Delayed runtime status reads cannot overwrite a newer lifecycle reservation.
- Queue scans rotate through bounded batches so an early non-fitting batch does
  not permanently hide later requests.
- Queue positions now use deterministic priority ordering and return no position
  for missing or terminal requests.
- Fresh runtime drivers close partially initialized clients after connection failure.
- Lint commands now propagate backend and frontend tool failures out of their
  subshells, including `--fix`, so later successful checks cannot mask failures.
- The CPU-mask write-open regression compares native kernel behavior with and
  without the library, allowing the test to run correctly as root in containers.

## [2.1.0] - 2026-08-22

### Added

- Pull-based production deploys: pin `NUKELAB_VERSION` or `NUKELAB_IMAGE_TAG`
  to switch `nukelabctl start` / `update` from source builds to pulling tagged
  `ghcr.io/nukehub-dev/nukelab-backend` and `-frontend` images. The three
  backend services share one backend image; `update --build` forces a source
  rebuild even in pull mode. Unpinned deploys keep today's source-build
  behavior.
- Release versioning: git tags (`vX.Y.Z`) are the single source of truth.
  `scripts/bump-version.sh` syncs `VERSION`, `frontend/package.json`,
  `frontend/package-lock.json`, and this changelog. The backend version stays
  dynamic through `APP_VERSION`; `backend/app/version.py` remains the
  `0.0.0-dev` fallback.
- Dynamic version injection: CI image builds pass the resolved tag as the
  `APP_VERSION` build arg (`backend/Dockerfile`), so running containers
  report the exact image tag (`2.1.0`, `main`, `pr-42`). The API root,
  `/health/status`, and the OpenTelemetry service version resolve via
  `settings.app_version`; empty or unset `APP_VERSION` falls back to the
  static literal in `app/version.py`.
- Compose builds bake the platform version into locally built backend images:
  `nukelabctl` exports `NUKELAB_VERSION` (from the `VERSION` file / git tag,
  overridable via the env file) and `compose.yml` passes it as the
  `APP_VERSION` build arg to the backend and celery images, so stacks
  deployed with `nukelabctl` report the checkout version instead of
  `0.0.0-dev`.
- Automatic pre-migration backups: `./nukelabctl db-migrate` now takes a
  `pg_dump` snapshot before running `alembic upgrade head`. The snapshot name
  is `backups/pre-migrate-<NUKELAB_VERSION>-<current-revision>-<timestamp>.dump`.
  If the backup fails, the migration aborts; if the migration then fails, the
  exact `./nukelabctl restore <file>` command is printed. Use `--no-backup` to
  skip the snapshot.
- Startup schema-compatibility guard (`app/db/schema_guard.py`) refuses to boot
  an old backend image against a newer database schema. Controlled by the
  `DB_SCHEMA_GUARD` setting (`auto` refuse in production/warn elsewhere,
  `enforce` always refuse, `off` disabled). If the database is unreachable the
  guard logs a warning and does not block startup.
- Environment-file drift detection and repair: `./nukelabctl check-env` compares
  `.env` / `.env.development` against `.env.example` and reports missing or
  stale keys (optionally value differences with `--changed`, all files with
  `--all`). `./nukelabctl sync-env` non-destructively appends missing keys from
  `.env.example` while preserving existing local values and secrets; stale keys
  are reported but left for manual removal. Both commands are read-only by
  default unless `sync-env` is invoked with `--yes` or confirmed interactively.
- Production version guard: when `APP_ENV=production`, `nukelabctl` refuses to
  boot if the resolved version is `0.0.0-dev`. Production requires a real
  release via `VERSION`, a git tag, or an explicit `NUKELAB_VERSION` /
  `NUKELAB_IMAGE_TAG` (the latter is useful when pulling pre-built GHCR
  images).

### Changed

- Backend version string is no longer hardcoded: `app/main.py`,
  `app/api/health.py`, and the OpenTelemetry service version in
  `app/config.py` all resolve through `settings.app_version` (env-first,
  static fallback in `app/version.py`).
- The static fallback in `app/version.py` is now the fixed sentinel
  `0.0.0-dev` instead of a release-looking literal — a version that can
  never be mistaken for a release, and which `bump-version.sh` no longer
  touches (only `VERSION`, `frontend/package.json` + lockfile, and this
  changelog are bumped at release time).
- `frontend/package.json` version set from `0.0.0` placeholder to the
  platform version.

### Fixed

- CI/CD workflow now triggers on `v*.*.*` tags and builds/pushes release
  images when a tag is pushed, including platform environment images
  (`nukelab-environment-base`, `nukelab-environment-conda-base`, `nukelab-environment-workspace`, `nukelab-environment-dev`).
  The `build-images` job and per-matrix `Build and push` step both run for tag
  pushes regardless of path-filter results, and the path-filter `any` rule is
  updated so version-only changes trigger builds. A new `Release` workflow
  creates a draft GitHub Release from the matching `CHANGELOG.md` section and
  appends the published container image references.

## [2.0.0]

The 2.0 platform was delivered phase-by-phase without git tags. See
[docs/plan/IMPLEMENTATION-PHASES.md](docs/plan/IMPLEMENTATION-PHASES.md)
for the full delivery record and [docs/plan/ROADMAP.md](docs/plan/ROADMAP.md)
for recent milestones.
