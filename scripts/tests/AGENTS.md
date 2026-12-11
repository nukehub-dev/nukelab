# Shell Regression Tests

## Purpose

Hermetic regression tests for `nukelabctl`, `scripts/lib.sh`, management
modules, and doctor helpers. They reproduce script-level failures without a
container engine, network, running stack, or operator environment file.

## Ownership

All files under `scripts/tests/`.

## Local Contracts

- Tests are executable `test_*.sh` files, start with `#!/bin/bash`, use
  `set -euo pipefail`, create every temporary file under `${TMPDIR:-/tmp}`,
  and install a cleanup trap.
- Tests must not require Docker/Podman, network access, a running stack, or an
  operator `.env`. Stub external commands and source the real module under
  test.
- Exit nonzero on the first failed assertion and print a clear failure line.
  Success prints one summary line.
- Do not print secret values, environment values, payloads, mounts, or owner
  identifiers. Assert on key names and redacted output.
- `scripts/tests/run.sh [filter]` discovers and runs the suite. `selftest` and
  the CI `Test Scripts` job run it; a new test file needs no central list.

## Work Guidance

- Prefer exact behavior over source-text greps: source the module, stub the
  container engine/compose/curl/psql functions, and assert exit state and
  output.
- Keep fixtures inline or beside the test; do not depend on local images,
  production data, or host paths.
- When a helper belongs in `scripts/lib.sh`, add it there rather than
  duplicating it across tests.

## Verification

```bash
./scripts/tests/run.sh
```

## Child NAD Index

- None.
