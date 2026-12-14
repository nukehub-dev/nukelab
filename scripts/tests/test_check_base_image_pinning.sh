#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Regression harness for scripts/security/check-base-image-pinning.sh. The
# checker anchors discovery at the repo root derived from its own path, so
# the real script is copied into a throwaway fixture repo with synthetic,
# git-tracked Dockerfiles. Runs offline with no container engine.

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TEST_DIR/../.." && pwd)"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-base-image-pinning-test.XXXXXX")"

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

PASSES=0
CASE=""
LAST_OUTPUT=""
LAST_STATUS=0
FIXTURE="$WORK_DIR/repo"
CHECKER="$FIXTURE/scripts/security/check-base-image-pinning.sh"

fail() {
    echo "FAIL: ${CASE}: $*" >&2
    exit 1
}

pass() {
    PASSES=$((PASSES + 1))
    echo "PASS: ${CASE}: $*"
}

run_case() {
    if LAST_OUTPUT="$("$CHECKER" "$@" 2>&1)"; then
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

PINNED_DIGEST="$(make_digest a)"

mkdir -p "$FIXTURE/scripts/security"
cp "$REPO_ROOT/scripts/security/check-base-image-pinning.sh" "$CHECKER"
chmod +x "$CHECKER"
git init -q -b main "$FIXTURE"
git -C "$FIXTURE" config user.name "Base Image Pinning Test"
git -C "$FIXTURE" config user.email "test@example.invalid"

CASE="digest-pinned external image passes strict"
write_dockerfile Dockerfile "FROM ubuntu:24.04@${PINNED_DIGEST}"
run_case --strict
assert_status 0
assert_output_contains "All external base images are pinned"

CASE="unpinned external image fails strict with file and line"
write_dockerfile Dockerfile "FROM ubuntu:24.04"
run_case --strict
assert_status 1
assert_output_contains "Dockerfile:1  unpinned base image: ubuntu:24.04"
assert_output_contains "Found 1 unpinned external base image(s)."

CASE="unpinned external image is reported but passes without strict"
run_case
assert_status 0
assert_output_contains "Found 1 unpinned external base image(s)."

CASE="scratch, build-arg, and internal images are skipped"
write_dockerfile Dockerfile \
    "FROM scratch" \
    "FROM \$BASE_IMAGE" \
    "FROM \${BASE_IMAGE:-ubuntu:24.04}" \
    "FROM nukelab-environment-base:latest"
run_case --strict
assert_status 0
assert_output_contains "All external base images are pinned"

CASE="platform flag is stripped and stage aliases are skipped"
write_dockerfile Dockerfile \
    "FROM --platform=linux/amd64 ubuntu:24.04@${PINNED_DIGEST} AS builder" \
    "FROM builder"
run_case --strict
assert_status 0
assert_output_contains "All external base images are pinned"

CASE="platform flag is not reported as part of an unpinned ref"
write_dockerfile Dockerfile \
    "FROM --platform=linux/amd64 ubuntu:24.04 AS base"
run_case --strict
assert_status 1
assert_output_contains "Dockerfile:1  unpinned base image: ubuntu:24.04"
assert_output_not_contains "--platform"

CASE="unknown option is rejected"
run_case --bogus
assert_status 1
assert_output_contains "Unknown option"

CASE="unpinned images across multiple Dockerfiles are counted"
write_dockerfile Dockerfile "FROM ubuntu:24.04"
write_dockerfile Dockerfile.worker \
    "FROM alpine:3.20" \
    "FROM debian:12"
run_case --strict
assert_status 1
assert_output_contains "Dockerfile.worker:1  unpinned base image: alpine:3.20"
assert_output_contains "Dockerfile.worker:2  unpinned base image: debian:12"
assert_output_contains "Found 3 unpinned external base image(s)."

echo "PASS: check-base-image-pinning harness completed (${PASSES} assertions)"
