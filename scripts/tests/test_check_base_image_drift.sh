#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Regression harness for scripts/security/check-base-image-drift.sh. The
# checker anchors discovery at the repo root derived from its own path and
# resolves tags through `docker buildx imagetools inspect --raw`, so the
# real script is copied into a throwaway fixture repo and `docker` is
# replaced by a PATH shim serving synthetic manifests. Runs offline and
# never touches a registry, container engine daemon, or network.

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TEST_DIR/../.." && pwd)"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-base-image-drift-test.XXXXXX")"

cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

# Keep fixture git configuration independent of the host operator setup.
export GIT_CONFIG_GLOBAL="$WORK_DIR/gitconfig"
export GIT_CONFIG_SYSTEM="/dev/null"
export GIT_CONFIG_NOSYSTEM=1
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE || true
: > "$GIT_CONFIG_GLOBAL"

for tool in git jq sha256sum timeout; do
    if ! command -v "$tool" > /dev/null 2>&1; then
        echo "FAIL: required tool not found: ${tool}" >&2
        exit 1
    fi
done

PASSES=0
CASE=""
LAST_OUTPUT=""
LAST_STATUS=0
FIXTURE="$WORK_DIR/repo"
CHECKER="$FIXTURE/scripts/security/check-base-image-drift.sh"
FAKE_BIN="$WORK_DIR/bin"
FAKE_DOCKER_LOG="$WORK_DIR/docker-calls.log"
export FAKE_DOCKER_LOG
export FAKE_DOCKER_FAIL_BUILDX=0
export FAKE_DOCKER_STDERR=""
export FAKE_MANIFEST_FILE=""

fail() {
    echo "FAIL: ${CASE}: $*" >&2
    exit 1
}

pass() {
    PASSES=$((PASSES + 1))
    echo "PASS: ${CASE}: $*"
}

reset_fake_docker() {
    FAKE_DOCKER_FAIL_BUILDX=0
    FAKE_DOCKER_STDERR=""
    unset FAKE_DOCKER_EXIT || true
    export FAKE_DOCKER_FAIL_BUILDX FAKE_DOCKER_STDERR
    : > "$FAKE_DOCKER_LOG"
}

run_case() {
    if LAST_OUTPUT="$(PATH="$FAKE_BIN:$PATH" "$CHECKER" "$@" 2>&1)"; then
        LAST_STATUS=0
    else
        LAST_STATUS=$?
    fi
}

assert_status() {
    local expected="$1"
    if [ "$LAST_STATUS" -ne "$expected" ]; then
        fail "expected exit status $expected, got $LAST_STATUS"
    fi
    pass "exit status $expected"
}

assert_output_contains() {
    local needle="$1"
    if [[ "$LAST_OUTPUT" != *"$needle"* ]]; then
        fail "expected output to contain '$needle'"
    fi
    pass "output contains '$needle'"
}

assert_output_not_contains() {
    local needle="$1"
    if [[ "$LAST_OUTPUT" == *"$needle"* ]]; then
        fail "output unexpectedly contains '$needle'"
    fi
    pass "output omits '$needle'"
}

assert_docker_log_not_contains() {
    local needle="$1"
    if grep -q "$needle" "$FAKE_DOCKER_LOG"; then
        fail "expected docker call log to omit '$needle'"
    fi
    pass "docker call log omits '$needle'"
}

write_dockerfile() {
    local name="$1"
    shift
    printf '%s\n' "$@" > "$FIXTURE/$name"
    git -C "$FIXTURE" add "$name"
}

make_digest() {
    local digest
    digest="$(printf '%064d' 0 | tr '0' "$1")"
    printf 'sha256:%s' "$digest"
}

digest_of_file() {
    sha256sum "$1" | cut -d ' ' -f1
}

mkdir -p "$FIXTURE/scripts/security" "$FAKE_BIN"
cp "$REPO_ROOT/scripts/security/check-base-image-drift.sh" "$CHECKER"
chmod +x "$CHECKER"

cat > "$FAKE_BIN/docker" << 'STUB'
#!/bin/bash
set -u
if [ -n "${FAKE_DOCKER_LOG:-}" ]; then
    printf '%s\n' "$*" >> "$FAKE_DOCKER_LOG"
fi
if [ "${1:-}" = "buildx" ] && [ "${2:-}" = "version" ]; then
    if [ "${FAKE_DOCKER_FAIL_BUILDX:-0}" = "1" ]; then
        echo "fake buildx unavailable" >&2
        exit 1
    fi
    echo "fake buildx version"
    exit 0
fi
if [ "${1:-}" = "buildx" ] && [ "${2:-}" = "imagetools" ]; then
    if [ -n "${FAKE_DOCKER_STDERR:-}" ]; then
        printf '%s\n' "$FAKE_DOCKER_STDERR" >&2
        exit "${FAKE_DOCKER_EXIT:-1}"
    fi
    cat "${FAKE_MANIFEST_FILE:?FAKE_MANIFEST_FILE is required}"
    exit 0
fi
echo "fake docker: unexpected arguments: $*" >&2
exit 1
STUB
chmod +x "$FAKE_BIN/docker"

git init -q -b main "$FIXTURE"
git -C "$FIXTURE" config user.name "Base Image Drift Test"
git -C "$FIXTURE" config user.email "test@example.invalid"

ZERO_DIGEST="$(make_digest 0)"
A_DIGEST="$(make_digest a)"
PLATFORM_DIGEST="$(make_digest b)"
ARM_DIGEST="$(make_digest c)"

SINGLE_MANIFEST="$WORK_DIR/manifest-single.json"
printf '%s' '{"schemaVersion":2,"mediaType":"application/vnd.oci.image.manifest.v1+json","config":{"size":2},"layers":[]}' > "$SINGLE_MANIFEST"
SINGLE_DIGEST="sha256:$(digest_of_file "$SINGLE_MANIFEST")"

INDEX_MANIFEST="$WORK_DIR/manifest-index.json"
printf '%s' "{\"schemaVersion\":2,\"manifests\":[{\"digest\":\"${PLATFORM_DIGEST}\",\"platform\":{\"architecture\":\"amd64\",\"os\":\"linux\"}},{\"digest\":\"${ARM_DIGEST}\",\"platform\":{\"architecture\":\"arm64\",\"os\":\"linux\"}}]}" > "$INDEX_MANIFEST"
INDEX_DIGEST="sha256:$(digest_of_file "$INDEX_MANIFEST")"

IMAGE_REF="example.com/test/image:v1"

CASE="parser skips scratch, build-arg, internal, digest-only, unpinned, malformed, and stage refs"
reset_fake_docker
write_dockerfile Dockerfile \
    "FROM scratch" \
    "FROM \$BASE_IMAGE" \
    "FROM \${BASE_IMAGE}" \
    "FROM nukelab-environment-base:latest@${A_DIGEST}" \
    "FROM ubuntu@${A_DIGEST}" \
    "FROM ubuntu:24.04" \
    "FROM ubuntu:24.04@sha256:not-a-digest" \
    "FROM ubuntu:24.04 AS builder" \
    "FROM builder"
run_case
assert_status 0
assert_output_contains "checked=0 drifted=0 current=0 resolution_errors=0"
assert_output_contains "skipped_scratch=1 skipped_build_arg=2 skipped_internal=1 skipped_stage=1 skipped_digest_only=1 skipped_unpinned=2 skipped_malformed=1"
assert_docker_log_not_contains "imagetools inspect"

CASE="pinned digest matching the single-manifest index digest is current"
reset_fake_docker
export FAKE_MANIFEST_FILE="$SINGLE_MANIFEST"
write_dockerfile Dockerfile "FROM ${IMAGE_REF}@${SINGLE_DIGEST}"
run_case
assert_status 0
assert_output_contains "checked=1 drifted=0 current=1 resolution_errors=0"
assert_output_contains "resolution=ok digest=${SINGLE_DIGEST}"

CASE="pinned digest differing from the resolved manifest is drift"
reset_fake_docker
export FAKE_MANIFEST_FILE="$SINGLE_MANIFEST"
write_dockerfile Dockerfile "FROM ${IMAGE_REF}@${ZERO_DIGEST}"
run_case
assert_status 1
assert_output_contains "Dockerfile:1 ${IMAGE_REF} ${ZERO_DIGEST} ${SINGLE_DIGEST}"
assert_output_contains "checked=1 drifted=1 current=0"

CASE="pinned digest matching the selected platform manifest is current"
reset_fake_docker
export FAKE_MANIFEST_FILE="$INDEX_MANIFEST"
write_dockerfile Dockerfile "FROM ${IMAGE_REF}@${PLATFORM_DIGEST}"
run_case
assert_status 0
assert_output_contains "checked=1 drifted=0 current=1 resolution_errors=0"
assert_output_contains "index=${INDEX_DIGEST} platform=${PLATFORM_DIGEST}"

CASE="pinned digest differing from index and platform digests is drift with the index digest as current"
reset_fake_docker
export FAKE_MANIFEST_FILE="$INDEX_MANIFEST"
write_dockerfile Dockerfile "FROM ${IMAGE_REF}@${ZERO_DIGEST}"
run_case
assert_status 1
assert_output_contains "Dockerfile:1 ${IMAGE_REF} ${ZERO_DIGEST} ${INDEX_DIGEST}"
assert_output_contains "status=drift index=${INDEX_DIGEST} platform=${PLATFORM_DIGEST}"

CASE="registry auth failure is classified without leaking registry stderr"
reset_fake_docker
export FAKE_MANIFEST_FILE="$SINGLE_MANIFEST"
export FAKE_DOCKER_STDERR="ERROR: 401 unauthorized token=fake-secret-value"
export FAKE_DOCKER_EXIT=1
write_dockerfile Dockerfile "FROM ${IMAGE_REF}@${SINGLE_DIGEST}"
run_case
assert_status 2
assert_output_contains "resolution_errors=1"
assert_output_contains "reason=auth-required"
assert_output_not_contains "fake-secret-value"

CASE="manifest unknown is classified as not-found"
reset_fake_docker
export FAKE_MANIFEST_FILE="$SINGLE_MANIFEST"
export FAKE_DOCKER_STDERR="ERROR: manifest unknown"
export FAKE_DOCKER_EXIT=1
run_case
assert_status 2
assert_output_contains "reason=not-found"

CASE="missing docker buildx is a configuration failure"
reset_fake_docker
export FAKE_DOCKER_FAIL_BUILDX=1
run_case
assert_status 2
assert_output_contains "docker buildx is required"

CASE="invalid platform and unknown options are usage failures"
reset_fake_docker
run_case --platform bogus
assert_status 2
assert_output_contains "invalid platform"
run_case --bogus
assert_status 2
assert_output_contains "unknown option"

echo "PASS: check-base-image-drift harness completed (${PASSES} assertions)"
