# CI Scripts

## Purpose

Reproducible helpers used by the GitHub Actions workflows. `e2e-stack.sh`
builds, starts, waits on, and stops the disposable production stack that runs
the browser suite; the same commands work on a local checkout.
`seed-jobs-fixture.py` seeds the zero-cost and paid batch-job plans and the
approved local-identity revision used by the job browser and drill lanes, and
`jobs-drill.sh` runs the opt-in checkpoint interruption drill. `upgrade-rehearsal.sh`
runs the isolated forward/fallback production-upgrade rehearsal.
`toolchain-manifest-smoke.sh` runs the conda-base toolchain manifest generator
against the e2e fixture activation script and asserts the manifest shape. The same
commands work locally.

## Ownership

All files under `scripts/ci/`. Workflow definitions and the tests they invoke
remain owned by `.github/workflows/` and their respective domains.

## Local Contracts

- `e2e-stack.sh` takes exactly one subcommand: `build [--workspace] [--dev]
  [--toolchain]`, `start`, `wait`, `stop`, or `fixtures [--toolchain]`.
  Unknown subcommands and flags exit non-zero.
- `build` builds the backend/frontend compose images, the volume helper, the
  base environment, and fixture A/B; any of `--workspace`/`--dev`/`--toolchain`
  builds the environment chain instead (`base`, `conda-base`, plus `workspace`
  and/or `dev`), without the helper/fixtures the IDE suites do not use, and
  `--toolchain` additionally builds the toolchain fixture from the just-built
  conda-base. `fixtures` builds only the A/B runtime images, or only the
  toolchain fixture (`nukelab-e2e-toolchain:latest`, `E2E_TOOLCHAIN_IMAGE`)
  with `--toolchain`.
- `toolchain-manifest-smoke.sh` runs `nukelab-generate-toolchain-manifest`
  inside the built conda-base image (`E2E_CONDA_BASE_IMAGE`, default
  `nukelab-environment-conda-base:latest`) against
  `frontend/e2e/fixtures/toolchain-env.sh` and asserts the generated manifest
  (`env` scalars, `env_prepend` PATH entries, mounts). `--manifest <path>`
  asserts an existing manifest without an engine (hermetic regressions in
  `scripts/tests/test_toolchain_manifest_smoke.sh` use this mode); `--output
  <path>` copies the generated manifest out of the container run.
- `start` runs `./nukelabctl start all --no-build`; `wait` polls the backend
  health endpoint, the frontend origin, and admin login with a bounded
  deadline; `stop` uses `./nukelabctl stop all --include-servers` and then
  stops any remaining `nukelab.managed=true` containers.
- Fixtures build from `frontend/e2e/fixtures/runtime.Dockerfile`, passing
  `BASE_IMAGE` and `VARIANT` (`A` or `B`) and tagging
  `nukelab-e2e-runtime:a` / `nukelab-e2e-runtime:b` by default. Because the
  Dockerfile uses repo-root-relative `COPY` paths, the script stages the
  fixture tree in a temporary repo-shaped build context instead of sending the
  repository-root context through the root `.dockerignore`.
- The helper image builds from the repository root with
  `services/volume-helper/Dockerfile`; the per-Dockerfile ignore file limits
  the context to the reviewed backend archive module and helper sources.
- `CONTAINER_ENGINE` is honored when set (`docker` or `podman`), otherwise it
  is auto-detected. Process environment values take precedence over `.env`
  values, matching `nukelabctl`; do not append duplicate keys to `.env` to
  override a value.
- Readiness and cleanup use bounded polls and idempotent stops. Only
  platform-managed containers and the disposable compose project are touched;
  never prune unrelated host resources.
- `seed-jobs-fixture.py` runs inside the backend container, requires
  `NUKELAB_JOBS_SEED_ALLOW=1`, an enabled submission gate, and the local
  `nukelab-e2e-runtime:a` image. It idempotently creates/reuses the
  `jobs-e2e-cpu`, `jobs-e2e-paid`, and `jobs-e2e-filler` plans plus the
  `jobs-e2e-runtime` template and an approved local-identity revision, and
  raises the disposable admin’s balance to the fixture minimum. It prints one
  JSON object with fixture ids (including `paid_plan_id`, `paid_rate_per_hour`
  and a `plans` map), admin balance and no secrets or environment values.
- `jobs-drill.sh` assumes a dedicated running stack unless `--start` or
  `--build` is passed. The default `--scenario running` submits one real
  zero-cost job, interrupts `celery-worker` (default) or `redis`, restarts it,
  and asserts one job row, one create/start event, one terminal result, one
  completed volume guard and no negative credit transactions from the database,
  API and Docker events. `--dry-run` performs read-only preflight, `--stop`
  stops the stack, and the default run leaves an already-running stack alone
  except for its own volume and containers.
- `--scenario` also selects `reserved`, `helper_present`, `prepared`, `created`,
  `start_requested`, `missing_start`, `post_execution`, `watchdog`,
  `before_admission`, or `all`. Pre-start
  checkpoints use the production admission advisory lock as a disposable
  checkpoint gate: it is taken only while the worker is stopped, is released
  after the checkpoint is recorded, and never adds a production pause hook.
  `helper_present` interrupts the worker while the exact preparation helper is
  running. `prepared` interrupts after preparation and before the main create.
  Both require a proof-backed zero-start terminal result after recovery.
  `created` proves exact unstarted object cleanup. `post_execution` preserves a
  natural exit across worker loss. `missing_start` removes the runtime only on
  the disposable stack and checks that unresolved paid execution retains the
  hold, balance, ledger and guard. `watchdog` observes the independent deadline
  while worker, Beat and Redis are offline, then checks the bounded unknown
  outcome. `before_admission` proves that queued work runs once after broker loss.
- `--billing paid` submits the seeded paid plan and asserts one settled
  `credit_holds` row, a charge between one and the authorized amount, one
  `batch_job_usage` ledger entry, a refund equal to authorized minus charged,
  and no negative balance or unexpected negative transaction. It requires
  `BATCH_JOBS_ALLOW_PAID_PLANS=true`. `missing_start` selects the paid plan by
  default. `--interrupt broker` applies to running and start-requested
  checkpoints. Pre-start checkpoints and post-execution hard-stop the worker.
- `--evidence-dir` writes one bounded JSON object per scenario; the nightly
  workflow uploads those files even when the drill fails. Evidence identifies
  the commit and records retained protections before fixture cleanup.
  `--scenario all` runs the zero-cost checkpoints and, when paid plans are
  enabled, the paid running and missing-start scenarios.
- The batch-job browser lane runs with `E2E_JOBS_RUNTIME=1` and, in CI,
  `E2E_JOBS_CAPACITY=1`; capacity occupation requires a dedicated stack whose
  `RESOURCE_POOL_CPU` matches the seeded filler plan. The CI lane also sets
  `BATCH_JOBS_ALLOW_PAID_PLANS=true` and `E2E_JOBS_REQUIRE_PAID=1`. The paid
  scenario must be collected and fail if the paid plan is missing or billing
  is disabled. Local runs can omit `E2E_JOBS_REQUIRE_PAID` for a zero-cost-only
  stack. Keep it separate from the `@workspace` lane and exclude `@jobs-runtime`
  from the general browser job.
- `upgrade-rehearsal.sh` takes exactly one subcommand: `prepare`, `forward`,
  `fallback`, `verify`, `cleanup`, or `all`. It derives a project-scoped
  Compose overlay that prefixes every container name, named volume, and network
  and moves Traefik to high host ports; it refuses the production `nukelab` /
  `nukelab-dev` projects. It resolves one Compose command (honoring a pre-set
  `COMPOSE`) for harness and `nukelabctl` subprocesses and records its
  executable/version. It also creates a digest-pinned site overlay fixture
  (previous digests on the previous stack, candidate digests for target) and a
  pre-edited `.env` target-pin case; strict forward proves `upgrade --prepare`
  captures running previous identity, `--dry-run` names an offending overlay,
  forward/rollback restore previous pins/overlays, rollback refuses mismatch,
  and the upgrade record contains no secret values. The workflow pre-pulls
  the base runtime images used with `--pull never` (PostgreSQL, Redis,
  Traefik, PgBouncer) on fresh runners before running the rehearsal. Strict mode is the default: after `prepare` seeds and
  verifies the previous stack, `forward` drives the shipped
  `./nukelabctl upgrade --foreground` controller with
  `NUKELAB_UPGRADE_RECORD_DIR=<workdir>/upgrade-record`, the candidate
  `--target-version`/`--expected-revision`, the fixture
  `--previous-version`, and `--target-image-tag rehearsal-<project>-candidate`
  (the harness retags the local previous/candidate images to those tags and
  resets the env-file pins to the previous release first so the controller
  captures them). The controller owns barrier, checkpoint, migrate,
  readiness and open; because the harness pre-stages local images, its stage
  pull/build is skipped via `NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true` while
  its local candidate verification still runs — there is no fallback to the
  hand-stepped path in strict mode. `REHEARSAL_STRICT=false` keeps the older
  hand-stepped diagnostic path (including the historical-heartbeat
  injection, which strict controller runs reject up front). The busy fixture
  must still fail the shipped preflight before drain, and the transient-
  ingress, missing-home, interrupted and failed-startup injections run
  against the live candidate stack after the controller completes. The
  controller fault injections (`session-loss`, `migration-kill`,
  `writer-failure`; strict mode only) run as bounded attempts inside the
  forward phase before the one successful completion: `writer-failure`
  recreates the candidate backend with a missing user-auth private-key
  path (generated poison overlay, included only for that attempt; a
  database-host poison would be bypassed by PgBouncer URL derivation) and requires
  the migrate gate to fail closed with ingress closed and the checkpoint
  hash intact; `migration-kill` launches the controller detached, watches
  the record for the migrate phase, SIGKILLs the in-container
  `alembic upgrade` process, and requires a failed terminal record with
  the revision still at the previous or candidate head, no candidate
  writers or ingress started, and fixture counts unchanged after the
  agreement-checked resume; `session-loss` launches the controller
  detached from a lingering setsid launcher session, SIGHUPs the launcher
  process group (SSH loss), and requires the job PID to survive, the
  record to advance, `--status` to answer, and the job to complete (or
  resume in the foreground). Recovered writer failures are additionally
  proven by the fallback booting the previous release
  (`REHEARSAL_CHECK_WRITER_FAILURE_FALLBACK_BOOT`). The harness then
  independently re-verifies the fixture write, schema head,
  worker heartbeat and public doctor result. `prepare` seeds at
  `REHEARSAL_PREVIOUS_HEAD` (default `c21f9e8a7b42`); the candidate head is
  `REHEARSAL_EXPECTED_HEAD` (default `c21f9e8a7b42`). The workflow dispatch
  exposes both heads plus previous/candidate versions as inputs for
  schema-changing releases. When the heads differ,
  `fallback` stops the application services and runs
  `./nukelabctl restore --yes --stamp <checkpoint-revision> <checkpoint>`
  from the controller record before booting the previous images — fixture
  rows were seeded and drained before the checkpoint so they survive, the
  fixture volume file is untouched by a database restore, and any database
  writes made after the checkpoint are discarded (recorded as
  `REHEARSAL_FALLBACK_LOST_WRITES`). When the heads match, `fallback` keeps
  the image-only path on the live database. Candidate images carry
  `org.opencontainers.image.version` so the frontend release evidence is real.
  Targeted `up` uses `--no-build --pull never` and `--force-recreate` where
  required. It writes `summary.env`, `summary.json`, logs and checkpoint
  hashes to the private work directory (extended keys:
  `REHEARSAL_PREVIOUS_HEAD`, `REHEARSAL_UPGRADE_*`, `REHEARSAL_FALLBACK_MODE`,
  `REHEARSAL_FALLBACK_LOST_WRITES`; legacy same-head evidence without them
  still verifies); `cleanup` removes only rehearsal resources and preserves
  evidence. It never pulls candidate images or touches production mounts,
  queues, or networks.

## Work Guidance

- Keep the script a thin orchestrator over `nukelabctl` and the container
  engine. Add shared shell helpers to `scripts/lib.sh`, not here.
- Do not print tokens, env files, or full compose configuration. CI uploads
  Playwright reports, traces, and targeted container logs on failure only.
- CI browser jobs must keep `E2E_EXTERNAL_SERVER=1` and a fully started stack
  behind `BASE_URL`; combined tests are enabled with `E2E_COMBINED=1` and need
  the `VOLUME_BACKUP_*` helper/storage settings plus a helper-readable backup
  directory owned by UID 65532.
- Stop a running dev stack (`./nukelabctl dev stop`) before `start`; the dev and
  production stacks share container names and `nukelabctl start` refuses to run
  while the other mode is active.
- The workspace browser job builds `conda-base`, `workspace`, `dev`, and the
  toolchain fixture, runs the manifest-generator smoke, and runs the
  `@workspace` tag (including the `@dev`/`@toolchain` environment-image
  specs) before image publication, so environment images are gated by the
  same lane that gates the compose images.

## Verification

```bash
bash -n scripts/ci/e2e-stack.sh scripts/ci/jobs-drill.sh scripts/ci/upgrade-rehearsal.sh scripts/ci/toolchain-manifest-smoke.sh
shellcheck -x scripts/ci/e2e-stack.sh scripts/ci/jobs-drill.sh scripts/ci/upgrade-rehearsal.sh scripts/ci/toolchain-manifest-smoke.sh
shfmt -d scripts/ci/e2e-stack.sh scripts/ci/jobs-drill.sh scripts/ci/upgrade-rehearsal.sh scripts/ci/toolchain-manifest-smoke.sh
python3 -m py_compile scripts/ci/seed-jobs-fixture.py
./scripts/tests/test_rehearsal_contract.sh
./scripts/tests/run.sh toolchain
```

`upgrade-rehearsal.sh` is exercised by the opt-in `Upgrade Rehearsal`
workflow with Compose 2.26.1. Reproduce it locally on a disposable Docker host:

```bash
REHEARSAL_PROJECT=nukelab-rehearsal-local \
REHEARSAL_WORK_DIR=/tmp/nukelab-rehearsal-local \
REHEARSAL_PREVIOUS_BACKEND_IMAGE=ghcr.io/nukehub-dev/nukelab-backend:2.4.1 \
REHEARSAL_PREVIOUS_FRONTEND_IMAGE=ghcr.io/nukehub-dev/nukelab-frontend:2.4.1 \
REHEARSAL_CANDIDATE_BACKEND_IMAGE=nukelab-rehearsal-candidate-backend:2.5.0 \
REHEARSAL_CANDIDATE_FRONTEND_IMAGE=nukelab-rehearsal-candidate-frontend:2.5.0 \
  ./scripts/ci/upgrade-rehearsal.sh all
```

The drill is opt-in: `.github/workflows/jobs-drill.yml` runs nightly and on
manual dispatch, never on the default pull-request path. The workflow enables
paid plans on its disposable stack and dispatches `checkpoint`, `billing` and
`interrupt` inputs. It uploads per-scenario evidence even when the drill fails.
Reproduce it locally on a disposable host after preparing `.env`:

```bash
./scripts/ci/jobs-drill.sh --build --stop
./scripts/ci/jobs-drill.sh --scenario created --interrupt worker
./scripts/ci/jobs-drill.sh --scenario running --billing paid
./scripts/ci/jobs-drill.sh --scenario all --evidence-dir /tmp/jobs-evidence
```

## Child NAD Index

- None
