#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Regression harness for the toolchain manifest smoke assertion. Runs the
# real conda-base generator host-side against the e2e fixture activation
# script, then exercises `--manifest` mode against good and broken manifests.
# Never touches a container engine.

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TEST_DIR/../.." && pwd)"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-toolchain-smoke-test.XXXXXX")"

cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

SMOKE="$REPO_ROOT/scripts/ci/toolchain-manifest-smoke.sh"
GENERATOR="$REPO_ROOT/environments/conda-base/generate-toolchain-manifest.py"
FIXTURE_SCRIPT="$REPO_ROOT/frontend/e2e/fixtures/toolchain-env.sh"
GOOD_MANIFEST="$WORK_DIR/good.json"

python3 "$GENERATOR" \
    --name e2e-toolchain \
    --version fixture-1 \
    --script "$FIXTURE_SCRIPT" \
    --output "$GOOD_MANIFEST" > /dev/null

if ! "$SMOKE" --manifest "$GOOD_MANIFEST" > "$WORK_DIR/out.txt" 2>&1; then
    echo "FAIL: generated fixture manifest should pass the smoke assertion" >&2
    cat "$WORK_DIR/out.txt" >&2
    exit 1
fi
echo "PASS: generated fixture manifest passes"

mutate_manifest() {
    local mutation="$1"
    local output="$2"
    python3 - "$GOOD_MANIFEST" "$output" "$mutation" << 'PY'
import json
import sys

source, dest, mutation = sys.argv[1], sys.argv[2], sys.argv[3]
with open(source, encoding="utf-8") as handle:
    manifest = json.load(handle)
if mutation == "drop-env-var":
    del manifest["env"]["NUKE_E2E_TOOLCHAIN"]
elif mutation == "move-path-to-env":
    manifest["env"]["PATH"] = manifest["env_prepend"].pop("PATH")
elif mutation == "wrong-mounts":
    manifest["mounts"] = ["/opt/other"]
else:
    raise SystemExit(f"unknown mutation: {mutation}")
with open(dest, "w", encoding="utf-8") as handle:
    json.dump(manifest, handle)
PY
}

assert_rejected() {
    local mutation="$1"
    local needle="$2"
    local mutated="$WORK_DIR/${mutation}.json"
    mutate_manifest "$mutation" "$mutated"
    if "$SMOKE" --manifest "$mutated" > "$WORK_DIR/out.txt" 2>&1; then
        echo "FAIL: ${mutation} manifest should be rejected" >&2
        exit 1
    fi
    if ! grep -q "$needle" "$WORK_DIR/out.txt"; then
        echo "FAIL: ${mutation} rejection should mention '$needle'" >&2
        cat "$WORK_DIR/out.txt" >&2
        exit 1
    fi
    echo "PASS: ${mutation} manifest rejected (${needle})"
}

assert_rejected drop-env-var "NUKE_E2E_TOOLCHAIN"
assert_rejected move-path-to-env "env_prepend.PATH"
assert_rejected wrong-mounts "mounts"

if ! "$SMOKE" --help > /dev/null 2>&1; then
    echo "FAIL: --help should exit 0" >&2
    exit 1
fi
echo "PASS: --help exits 0"

if "$SMOKE" --bogus > /dev/null 2>&1; then
    echo "FAIL: unknown option should exit nonzero" >&2
    exit 1
fi
echo "PASS: unknown option rejected"

echo "PASS: toolchain manifest smoke harness completed"
