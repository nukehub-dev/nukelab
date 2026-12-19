# Nuke Agent Doc (NAD) Framework

## Purpose

Binding work contract for AI agents and human contributors working on the NukeLab platform.

## Ownership

This root `AGENTS.md` owns the NAD hierarchy, project-wide workflow rules, and cross-domain standards. Domain-specific guidance lives in child `AGENTS.md` files listed in the Child NAD Index.

## NAD Core Contract

- `AGENTS.md` files are binding work contracts for their subtrees.
- Work products, source materials, instructions, records, assets, and durable docs must stay understandable from the nearest applicable `AGENTS.md` plus every parent `AGENTS.md` above it.

### Read Before Editing

1. Read this root `AGENTS.md`.
2. Identify every file or folder you expect to touch.
3. Walk from the repository root to each target path.
4. Read every `AGENTS.md` found along each route.
5. If a parent `AGENTS.md` lists a child `AGENTS.md` whose scope contains the path, read that child and continue from there.
6. Use the nearest `AGENTS.md` as the local contract and parent docs for repo-wide rules.
7. If docs conflict, the closer doc controls local work details, but no child doc may weaken NAD.

### Update After Editing

Every meaningful change requires a NAD pass before the task is done.

Update the closest owning `AGENTS.md` when a change affects:

- purpose, scope, ownership, or responsibilities
- durable structure, contracts, workflows, or operating rules
- required inputs, outputs, permissions, constraints, side effects, or artifacts
- user preferences about behavior, communication, process, organization, or quality
- `AGENTS.md` creation, deletion, move, rename, or index contents

Update parent docs when parent-level structure, ownership, workflow, or child index changes. Update child docs when parent changes alter local rules. Remove stale or contradictory text immediately. Small edits that do not change behavior or contracts may leave docs unchanged, but the NAD pass still must happen.

## Hierarchy

- Root `AGENTS.md` is the NAD rail: project-wide instructions, global preferences, durable workflow rules, and the top-level Child NAD Index.
- Child `AGENTS.md` files own domain-specific instructions and their own Child NAD Index.
- Each parent explains what its direct children cover and what stays owned by the parent.
- The closer a doc is to the work, the more specific and practical it must be.

## Child Doc Shape

Create a child `AGENTS.md` when a folder becomes a durable boundary with its own purpose, rules, responsibilities, workflow, materials, or quality standards.

Default section order:

- Purpose
- Ownership
- Local Contracts
- Work Guidance
- Verification
- Child NAD Index

## Style

- Keep docs concise, current, and operational.
- Document stable contracts, not diary entries.
- Put broad rules in parent docs and concrete details in child docs.
- Prefer direct bullets with explicit names.
- Do not duplicate rules across many files unless each scope needs a local version.
- Delete stale notes instead of explaining history.
- Trim obvious statements, repeated rules, misplaced detail, and warnings for risks that no longer exist.
- Use descriptive titles in README navigation links. Show a file path when the reader needs it for a concrete task.

## Closeout

1. Re-check changed paths against the NAD chain.
2. Update nearest owning docs and any affected parents or children.
3. Refresh every affected Child NAD Index.
4. Remove stale or contradictory text.
5. Run existing verification when relevant.
6. Report any docs intentionally left unchanged and why.

## User Preferences

When the user requests a durable behavior change, record it here or in the relevant child `AGENTS.md`.

- Use a root `.research/` workspace for local research and working plans, following the NucleIDE layout: `studies/`, `plans/`, and `clones/`. The entire workspace is git-ignored. Keep shared roadmap status and accepted decisions in `docs/plan/`; committed documentation and code must not depend on local research files.
- Keep temporary implementation phases, cycle numbers, plan/research IDs, execution checklists, research reports, and agent progress logs inside the ignored research workspace. Do not add them to source identifiers, comments, test names, product UI, or committed docs; describe durable behavior and contracts instead. Committed code and docs must not link to or cite local research files. This rule does not prohibit domain concepts such as server plans or simulation cycles, or the existing shared roadmap and historical delivery summary.
- Root NAD owns the local research workflow; initialize a local `AGENTS.md` in that workspace to describe its materials and verification when creating it.

---

## NukeLab Project Guidance

## Required tooling

Install once before making changes:

- **podman** or **docker** + matching compose (podman-compose / docker-compose).
  `CONTAINER_ENGINE=docker` overrides auto-detection if you have both.
- **Node.js 24+** + npm (frontend only).
- **shellcheck** — shell static analysis (`./nukelabctl lint shell`).
- **shfmt** — shell formatter (`./nukelabctl lint shell --fix`).

The backend Python toolchain (ruff, bandit, pip-audit, pytest, etc.) is run
inside containers; you do **not** need a local Python venv. Lint and security
commands auto-provision `backend/.venv-dev` only when a host-side invocation
needs a tool that isn't installed globally.

## Before committing

Run these from the repo root. They are the canonical "did I break anything"
checks:

```bash
./nukelabctl lint all       # ruff + eslint/prettier + shellcheck/shfmt + markdownlint/lychee
./nukelabctl test all       # frontend unit tests + backend pytest suite in a one-off container
./nukelabctl selftest       # nukelabctl sanity check + shellcheck + shfmt strict
./scripts/tests/run.sh      # hermetic shell regressions (also run by selftest and CI)
```

Notes:

- `lint all` is the default target. Use `lint <backend|frontend|shell|markdown>`
  to scope. `test all` does not run Playwright; browser gates run in CI and can
  be reproduced against a disposable stack (see `frontend/AGENTS.md`).
- `lint <target> --fix` auto-fixes where possible. For shell that means
  `shfmt -w` (shellcheck findings are reported but never auto-applied).
- `selftest` enables shfmt strict mode by default. Set
  `NUKELAB_STRICT_FMT=0` to downgrade to a warning when prototyping.
- `test backend <paths/flags…>` forwards the rest of argv to pytest, e.g.
  `./nukelabctl test backend tests/services/test_volume_service.py -x -v`.
- Frontend has no per-file passthrough — run unit tests with `cd frontend &&
  npm run test:unit -- path/to/file.test.ts`, and Playwright with `npm run test
  -- path/to/file.spec.ts`. See `frontend/AGENTS.md` for frontend conventions.

## Releases

- Version source of truth: git tags (`vX.Y.Z`). `scripts/ci-version.sh` turns
  them into semver image tags plus `latest` in CI, and CI injects the resolved
  version into the backend image via the `APP_VERSION` build arg (runtime
  resolution: `settings.app_version`, fallback `backend/app/version.py`).
  Local compose builds get the same treatment: `nukelabctl` exports
  `NUKELAB_VERSION` (VERSION file / git describe) and `compose.yml` passes it
  as the `APP_VERSION` build arg.
- Production hosts can deploy by pinning `NUKELAB_VERSION` or
  `NUKELAB_IMAGE_TAG` so `nukelabctl start` / `update` pull tagged images from
  `ghcr.io/nukehub-dev/nukelab-backend` and `-frontend` instead of rebuilding
  from source. Unpinned deploys keep the source-build path.
- Rollback safety: `./nukelabctl db-migrate` takes an automatic pre-migration
  snapshot, and the backend startup guard refuses to boot an old image on a
  newer schema. For a compatible live schema, switch back to the previous
  images while retaining live data. Choose and approve a recovery point
  before a database restore. Follow the
  [rollback runbook](docs/operations/PRODUCTION-DEPLOYMENT.md#rollback-runbook)
  and require local readiness before opening ingress.
- Before tagging, run the opt-in `Upgrade Rehearsal` workflow (or
  `scripts/ci/upgrade-rehearsal.sh all` on an isolated host) against the
  previous release and the candidate images. In strict mode its forward
  phase drives the shipped `./nukelabctl upgrade` controller, and fallback
  is image-only only when the Alembic heads match (otherwise it restores the
  controller checkpoint), with the production Compose CLI version; it
  uploads evidence and a required failure blocks the release.
- Cut a release with `scripts/bump-version.sh X.Y.Z` — it syncs `VERSION`,
  `frontend/package.json`, `frontend/package-lock.json`, and `CHANGELOG.md`
  (the backend version is dynamic via `APP_VERSION`;
  `backend/app/version.py` stays `0.0.0-dev`), then prints the commit/signed-tag/push
  commands (`git tag -s ...`, matching the SSH-signed v2.4.x tags; it never runs them).
- Pushing a `v*.*.*` tag triggers two workflows: `CI/CD` builds and pushes the
  release images (backend, frontend, auth-sidecar, volume-helper, base,
  conda-base, workspace, dev), and `Release` creates a **draft** GitHub Release. The release body is
  extracted from the matching `## [X.Y.Z]` section in `CHANGELOG.md`, so keep
  it curated.
- The release maintainer closes out the release after tagged `CI/CD` and the
  follow-up `Verify release attestations` job finish. Use the results to update
  the baseline and outstanding priorities in [the roadmap](docs/plan/ROADMAP.md).
  Keep individual run links and execution details with the release evidence.
  See the [planning contract](docs/plan/AGENTS.md).
- Record notable changes in the root `CHANGELOG.md` (Keep a Changelog format,
  `[Unreleased]` section).

## Architecture pointer

High-level layout; see the Child NAD Index below for domain-specific details.

- `nukelabctl` + `scripts/` — top-level dispatcher, shared shell library,
  command modules, build helpers, and security scanners.
- `backend/` — Python FastAPI backend, models, migrations, tests.
- `frontend/` — Vite + React 19 SPA and Playwright e2e tests.
- `services/` — auxiliary services (e.g., Go auth-sidecar).
- `environments/` — user environment Docker image definitions.
- `infrastructure/traefik/` — reverse proxy and network config.
- `monitoring/` — Prometheus, Grafana, Alertmanager, Jaeger, OTEL.
- `docs/` — architecture, operations, security, development, and reference
  documentation.

## Common pitfalls

- **Dev and prod share container names**; only one stack may run at a time.
  `_require_other_stack_stopped` enforces this.
- **The backend healthcheck accepts HTTP 200 healthy and the expected HTTP 503
  maintenance response**, but rejects shutdown, transport failures, malformed
  bodies and unrelated 503s. This lets Celery worker/Beat start from stopped
  containers while persisted maintenance is enabled. The public maintenance
  response remains HTTP 503; use `DOCTOR_API_PROBE=local` and the private
  clearing sequence in the upgrade runbook.
- **Notification emails are sent by `celery-worker`, not the API container**
  (task `send_notification_channels` in `backend/app/tasks.py`). Any env-based
  config used by background tasks (e.g. `SMTP_*`) must be passed to
  `celery-worker` in `compose.yml`, not only to `backend` — otherwise it fails
  silently in prod while request-path features (like the SMTP test) still work.
- **Queue, schedule and health tasks also spawn servers from `celery-worker`.**
  Pass runtime/security settings there too, not just to `backend`:
  `CONTAINER_HARDENING_ENABLED`, `CONTAINER_RUNTIME`, `SERVER_AUTH_*`,
  `APP_URL`/`PUBLIC_URL`, `DEV_MODE`/`APP_ENV`, GPU, resource-pool and
  `QUEUE_AGING_*` settings.
  A missing value changes behavior only on background-admitted launches.
- **Batch jobs execute from `celery-worker`, with `celery-beat` scheduling
  dispatch, monitoring and recovery.** Keep the `BATCH_JOBS_*` runtime, limit,
  interval and cohort values consistent across `backend`, `celery-worker` and
  `celery-beat`; a missing worker or Beat value changes admission, scheduling,
  or leaves jobs uninspected.
- **`evaluate_schedules` also fires recurring job schedules.** The beat task
  submits frozen job payloads from `celery-worker` and records each
  fired/skipped/failed outcome in `schedule_run_history`; keep the
  `BATCH_JOBS_*` worker/Beat values consistent (below) so recurring firings
  admit, bill, and cap exactly like interactive submissions.
- **`BATCH_JOBS_SUBMISSION_ENABLED=false` blocks new submissions only.**
  Existing queued and admitted jobs continue dispatch, monitoring, cleanup and
  cancellation, and owner/admin history stays readable. Drain a pilot by
  disabling submission and letting active rows finish.
- **Workload secrets pilot is flag+key gated.** `BATCH_JOBS_SECRETS_ENABLED`
  and `WORKLOAD_SECRET_ENCRYPTION_KEYS` must reach both `backend` (capabilities,
  submit pinning, secrets API) and `celery-worker` (delivery/decryption);
  configured on only one side, secrets report unavailable or jobs fail
  `secret_unavailable` before start. Keys are dedicated AES keys, never
  derived from `JWT_SECRET`.
- **Batch jobs support zero-cost and gated paid plans.** Zero-cost plans always
  work. A nonzero plan requires `BATCH_JOBS_ALLOW_PAID_PLANS=true` and
  `CREDITS_ENABLED=true`; submission holds `ceil(rate × max_runtime / 3600)`
  credits (minimum 1), terminal proof settles actual runtime, and the unused
  authorization is refunded. For future-scheduled jobs, submission freezes the
  amount with `billing_state=none`; the hold is created at activation under the
  same lock order, and cancelling a dormant paid job releases nothing.
  `recovery_required` retains the hold until
  proof-backed reconciliation. Plans must also be marked `allow_batch_jobs`;
  job-only plans stay out of server deployment.
- **Batch retries are separate child jobs spawned from `celery-worker`.** A
  retryable terminal result stamps a spawn intent in the finalization
  transaction; the worker (post-commit hook plus the
  `spawn_due_batch_job_retries` beat, every
  `BATCH_JOBS_RETRY_SPAWN_INTERVAL_SECONDS`) creates the next attempt through
  the normal submit path with a server-derived idempotency key and its own
  credit hold. Keep the `BATCH_JOBS_RETRY_*` and `BATCH_JOBS_SWEEP_*` values
  consistent across `backend`, `celery-worker` and `celery-beat` (the spawn
  interval must also reach Beat); a missing worker value silently changes
  caps/backoff or leaves due retries unspawned until the scan with the right
  config runs. Cancelled, expired, `recovery_required` and policy failures
  never respawn.
- **A batch reservation holds exclusive `job_writer` volume guards on every
  mounted volume** (the read/write `/work` output plus each read-only
  `/inputs/<name>` input). File deletion, uploads, folder-download snapshots,
  metadata/sharing changes, backup/restore, server mount intent and volume
  deletion must respect them; release only after terminal runtime termination
  is proved, and release all of them together. Recovery and cleanup never
  release on a timer.
- **`/work` ownership prep must run before the non-root job.** The bounded root
  helper fixes the single job volume; bypassing it leaves the fixed UID 65532
  job unable to write its working directory.
- **Frontend CI is a required gate.** `CI/CD` runs Vitest unit tests, Vite-only
  mocked browser tests, the external disposable browser stack, the workspace/IDE
  stack and the trusted volume-helper unit/runtime tests before publishing
  images. Use `scripts/ci/e2e-stack.sh` for the same local stack
  build/start/stop flow; browser or helper failures block image publication.
- **`.env` and `.env.development` drift out of date** as `.env.example` evolves.
  Run `./nukelabctl check-env` to detect missing or stale keys, and
  `./nukelabctl sync-env` to non-destructively append missing keys from
  `.env.example` while preserving local values and secrets.
- **Production deployments must be version-pinned**. When `APP_ENV=production`,
  `nukelabctl` refuses to boot if the resolved version is `0.0.0-dev`. Pin a
  release with a `VERSION` file, a git tag, or an explicit `NUKELAB_VERSION`
  / `NUKELAB_IMAGE_TAG` (use the latter when pulling pre-built GHCR images).

## Security & penetration testing

The project maintains a comprehensive penetration test plan in
`docs/security/PENETRATION-TEST-PLAN.md`. When adding security features or addressing
findings:

- Keep `docs/security/PENETRATION-TEST-PLAN.md` in sync with implemented controls and
  current scope decisions.
- Track individual findings in `docs/security/PENETRATION-TEST-FINDINGS.md` and
  remediation ownership in `docs/security/PENETRATION-TEST-REMEDIATION.md`.
- Add regression tests for every confirmed finding under
  `backend/tests/security/` so it cannot silently regress.
- Use `./nukelabctl security` as the canonical dependency/container scanning
  checkpoint; extend it rather than adding one-off scanners.
- Use `./nukelabctl verify-hardening [container]` to confirm spawned server
  containers are hardened (non-root, no capabilities, read-only rootfs,
  no-new-privileges).
- Container escape, network pivoting, and daemon-level tests must run in an
  isolated environment or CI job, never against a shared production stack.

### Verifying container hardening in a dev stack

Container hardening is gated by `CONTAINER_HARDENING_ENABLED`. In production it
defaults to **enabled**; in dev mode it defaults to **disabled** so local
iteration is not blocked. To verify hardening against a local dev stack:

1. Ensure `.env.development` contains `CONTAINER_HARDENING_ENABLED=true` (it
   should already).
2. Start the dev stack: `./nukelabctl dev`.
3. Create a server through the API/UI.
4. Verify the running container:

   ```bash
   ./nukelabctl verify-hardening <container_name>
   ```

   Expected output: `User: 65532:65532`, `CapDrop: [ALL]`, `ReadonlyRootfs: true`,
   `SecurityOpt: [no-new-privileges:true]`, `Container uid: uid=65532(nukelab)`,
   and `Container capability sets are zeroed`.
5. If you need the raw inspect values, the command is equivalent to:

   ```bash
   podman inspect <container_name> --format '{{.Config.User}} {{.HostConfig.CapDrop}} {{.HostConfig.ReadonlyRootfs}} {{.HostConfig.SecurityOpt}}'
   ```

   Expected: `65532:65532 [ALL] true [no-new-privileges:true]`.
6. Inside the container, run `id` and `cat /proc/self/status | grep Cap`.
   Expected: `uid=65532(nukelab)` and all capability sets zeroed.

The regression test `backend/tests/security/test_container_isolation.py` mocks
the Docker client directly; run it inside the backend test container with
`--confcutdir=tests/security` to avoid the root `conftest.py` Postgres/Redis
fixtures.

### CI/CD supply-chain checks

The entries in `.gitleaksignore` identify synthetic JWT fixtures in the
isolated upgrade rehearsal's history and one historic example access token
in the deleted `docs/phase1-completion.md` (expired dev token; its
fingerprint otherwise fails every full-history Secret Scan). The scan still
applies to other findings.

The security command supports optional supply-chain checks:

- `./nukelabctl security --check-base-images` — fail if external Dockerfile
  `FROM` images are not pinned by digest. The `Base Image Pinning` job in
  `.github/workflows/security.yml` runs this strictly and is part of
  `Security Gate`; branch protection must require `Security Gate` for merge
  blocking.
- `./nukelabctl security --signed-commits` — fail if the current branch contains
  unsigned commits. CI uses a range-scoped check (PR base..head, push
  before..after) and keeps it advisory until maintainers can sign, so legacy
  unsigned history is excluded by ranging.
- `./nukelabctl security --sbom` — generate ad-hoc CycloneDX SBOMs under
  `backend/reports/security/sbom/`. Tagged release CI uses the deterministic
  `scripts/security/generate-release-sbom.sh`, then publishes and verifies
  build-provenance and SBOM attestations for every release image. Tagged
  release CI also keyless-signs every image by digest with Cosign
  (SHA-pinned `sigstore/cosign-installer`, GitHub OIDC, no secrets) in
  `ci.yml` / the build-environment composite action, and the release
  verification job fail-closed verifies those signatures
  (`--certificate-identity-regexp` bound to `ci.yml` plus the GitHub
  Actions issuer) alongside the `gh` attestations.

The local command keeps these checks off by default because they require
process or registry changes.

## Child NAD Index

- `.research/AGENTS.md` — Local-only research materials and working plans; created locally, git-ignored, with the root research workflow applying when absent.
- `backend/AGENTS.md` — Python FastAPI backend, models, migrations, tests.
- `docs/AGENTS.md` — Project documentation: architecture, operations, security, development, reference guides, and planning.
- `environments/AGENTS.md` — User environment Docker image definitions.
- `frontend/AGENTS.md` — Vite + React 19 SPA and e2e tests.
- `infrastructure/AGENTS.md` — Traefik reverse proxy and network config.
- `monitoring/AGENTS.md` — Prometheus, Grafana, Alertmanager, Jaeger, OTEL.
- `resources/AGENTS.md` — Native/shared resources (`libnukelab_cpu`).
- `scripts/AGENTS.md` — `nukelabctl`, shared library, build/security helpers.
  - `scripts/ci/AGENTS.md` — Reproducible CI helpers for the disposable browser-e2e stack.
- `services/AGENTS.md` — Auxiliary services.
  - `services/auth-sidecar/AGENTS.md` — Go authentication sidecar.
  - `services/volume-helper/AGENTS.md` — Bounded offline private-volume archive capture and restore.
