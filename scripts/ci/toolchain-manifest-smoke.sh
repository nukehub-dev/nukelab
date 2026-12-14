#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Smoke-test the toolchain manifest generator shipped in conda-base.
#
# Default mode runs `nukelab-generate-toolchain-manifest` inside a built
# conda-base image against the e2e fixture activation script
# (frontend/e2e/fixtures/toolchain-env.sh) and asserts the generated manifest
# shape: PATH-family values under env_prepend, fixture scalars under env.
# `--manifest <path>` skips the container run and asserts an existing
# manifest file instead (used by the hermetic shell regressions).
#
# Usage: scripts/ci/toolchain-manifest-smoke.sh
#        [--conda-base-image <ref>] [--output <path>] [--manifest <path>]

set -euo pipefail
set -E

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" > /dev/null 2>&1 && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." > /dev/null 2>&1 && pwd)"
# DIR is consumed by scripts/lib.sh when it defines shared paths.
# shellcheck disable=SC2034
DIR="$REPO_ROOT"
cd "$REPO_ROOT"

# shellcheck source=scripts/lib.sh
source "$REPO_ROOT/scripts/lib.sh"

CONDA_BASE_IMAGE="${E2E_CONDA_BASE_IMAGE:-nukelab-environment-conda-base:latest}"
FIXTURE_SCRIPT="$REPO_ROOT/frontend/e2e/fixtures/toolchain-env.sh"
MANIFEST_PATH=""
OUTPUT_PATH=""
SMOKE_TMPDIR=""

_cleanup() {
    if [ -n "$SMOKE_TMPDIR" ] && [ -d "$SMOKE_TMPDIR" ]; then
        rm -rf "$SMOKE_TMPDIR" || true
    fi
}
trap '_cleanup' EXIT

usage() {
    cat <<- EOF
Usage: scripts/ci/toolchain-manifest-smoke.sh [options]

Run the conda-base toolchain manifest generator against the e2e fixture
activation script and assert the generated manifest shape.

Options:
  --conda-base-image <ref>  Conda-base image to run the generator in
                            (default: ${CONDA_BASE_IMAGE})
  --output <path>           Also copy the generated manifest to <path>
  --manifest <path>         Assert an existing manifest instead of generating one
  -h, --help                Show this help

Environment:
  CONTAINER_ENGINE          docker | podman (auto-detected when unset)
  E2E_CONDA_BASE_IMAGE      Default conda-base image reference
EOF
}

_assert_manifest() {
    local manifest_path="$1"
    [ -f "$manifest_path" ] || die "Manifest file not found: ${manifest_path}"
    python3 - "$manifest_path" << 'PY'
import json
import sys

path = sys.argv[1]
with open(path, encoding="utf-8") as handle:
    manifest = json.load(handle)

failures = []


def check(condition, message):
    if not condition:
        failures.append(message)


check(manifest.get("name") == "e2e-toolchain", f"name is {manifest.get('name')!r}, want 'e2e-toolchain'")
check(
    manifest.get("version") == "fixture-1",
    f"version is {manifest.get('version')!r}, want 'fixture-1'",
)
check(manifest.get("mounts") == ["/opt/nuke"], f"mounts is {manifest.get('mounts')!r}, want ['/opt/nuke']")

env = manifest.get("env")
check(isinstance(env, dict), "env block is missing or not an object")
env = env if isinstance(env, dict) else {}
check(
    env.get("NUKE_E2E_TOOLCHAIN") == "fixture",
    f"env.NUKE_E2E_TOOLCHAIN is {env.get('NUKE_E2E_TOOLCHAIN')!r}, want 'fixture'",
)
check(
    env.get("NUKE_TOOLCHAIN_DATA_DIR") == "/opt/nuke/data",
    f"env.NUKE_TOOLCHAIN_DATA_DIR is {env.get('NUKE_TOOLCHAIN_DATA_DIR')!r}, want '/opt/nuke/data'",
)

prepend = manifest.get("env_prepend")
check(isinstance(prepend, dict), "env_prepend block is missing or not an object")
prepend = prepend if isinstance(prepend, dict) else {}
check(
    "/opt/nuke/bin" in prepend.get("PATH", "").split(":"),
    f"env_prepend.PATH is {prepend.get('PATH')!r}, want it to contain /opt/nuke/bin",
)
check(
    "/opt/nuke/lib" in prepend.get("LD_LIBRARY_PATH", "").split(":"),
    "env_prepend.LD_LIBRARY_PATH is "
    f"{prepend.get('LD_LIBRARY_PATH')!r}, want it to contain /opt/nuke/lib",
)
check(
    "NUKE_E2E_TOOLCHAIN" not in prepend,
    "env_prepend must not contain the NUKE_E2E_TOOLCHAIN scalar",
)

if failures:
    for failure in failures:
        print(f"FAIL: {failure}", file=sys.stderr)
    sys.exit(1)
print(f"Toolchain manifest OK: {path}")
PY
}

while [ $# -gt 0 ]; do
    case "$1" in
        --conda-base-image)
            [ $# -ge 2 ] || die "--conda-base-image requires a value"
            CONDA_BASE_IMAGE="$2"
            shift 2
            ;;
        --output)
            [ $# -ge 2 ] || die "--output requires a value"
            OUTPUT_PATH="$2"
            shift 2
            ;;
        --manifest)
            [ $# -ge 2 ] || die "--manifest requires a value"
            MANIFEST_PATH="$2"
            shift 2
            ;;
        -h | --help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1\nRun '$0 --help' for usage."
            ;;
    esac
done

if [ -n "$MANIFEST_PATH" ]; then
    _assert_manifest "$MANIFEST_PATH"
    exit 0
fi

[ -f "$FIXTURE_SCRIPT" ] || die "Missing fixture activation script: ${FIXTURE_SCRIPT}"
if [ -z "${CONTAINER_ENGINE:-}" ]; then
    detect_engine
fi

SMOKE_TMPDIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-toolchain-smoke.XXXXXX")"
log "Running toolchain manifest generator in ${CONDA_BASE_IMAGE}..."
$CONTAINER_ENGINE run --rm \
    --volume "${FIXTURE_SCRIPT}:/opt/nuke/etc/toolchain-env.sh:ro" \
    --volume "${SMOKE_TMPDIR}:/out" \
    "$CONDA_BASE_IMAGE" \
    nukelab-generate-toolchain-manifest \
    --name e2e-toolchain \
    --version fixture-1 \
    --script /opt/nuke/etc/toolchain-env.sh \
    --output /out/nukelab-toolchain.json

_assert_manifest "${SMOKE_TMPDIR}/nukelab-toolchain.json"

if [ -n "$OUTPUT_PATH" ]; then
    cp "${SMOKE_TMPDIR}/nukelab-toolchain.json" "$OUTPUT_PATH"
    log "Copied generated manifest to ${OUTPUT_PATH}"
fi
