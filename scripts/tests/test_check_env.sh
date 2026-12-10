#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Regression harness for check-env optional-key handling. Runs offline against
# synthetic environment files and never touches a container engine.

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TEST_DIR/../.." && pwd)"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-check-env-test.XXXXXX")"

cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

PASSES=0
CASE=""
LAST_OUTPUT=""
LAST_STATUS=0

fail() {
    echo "FAIL: ${CASE}: $*" >&2
    exit 1
}

pass() {
    PASSES=$((PASSES + 1))
    echo "PASS: ${CASE}: $*"
}

# Run the real check-env command in a subshell rooted at the fixture directory.
# die is overridden so a command error fails the subshell instead of exiting 0
# the way the sourced shared-library definition would in the test process.
run_check_env() {
    local changed="$1"
    (
        cd "$WORK_DIR" || exit 1
        # shellcheck disable=SC2034 # resolves the repo root for lib.sh
        DIR="$REPO_ROOT"
        # shellcheck source=../lib.sh
        source "$REPO_ROOT/scripts/lib.sh"
        # shellcheck source=../manage.d/check-env.sh
        source "$REPO_ROOT/scripts/manage.d/check-env.sh"
        die() { exit 1; }
        # shellcheck disable=SC2034 # consumed by cmd_check_env
        USE_DEV_MODE=false
        # shellcheck disable=SC2034 # consumed by cmd_check_env
        CHECK_ENV_ALL=false
        # shellcheck disable=SC2034 # consumed by cmd_check_env
        CHECK_ENV_CHANGED="$changed"
        cmd_check_env
    ) 2>&1
}

run_case() {
    local changed="$1"
    if LAST_OUTPUT="$(run_check_env "$changed")"; then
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

write_env_files() {
    printf '%s\n' "$1" > "$WORK_DIR/.env.example"
    printf '%s\n' "$2" > "$WORK_DIR/.env"
}

BASE_EXAMPLE='APP_ENV=production
JWT_SECRET=template-jwt-secret
SESSION_SECRET=template-session-secret'

BASE_TARGET='APP_ENV=production
JWT_SECRET=template-jwt-secret
SESSION_SECRET=template-session-secret'

OPTIONAL_TARGET='COMPOSE_OVERLAYS=compose.pgbouncer.yml
NUKELAB_IMAGE_TAG=2.4.1
NUKELAB_VERSION=2.4.1
XFS_QUOTA_DEVICE_PATH=/dev/mapper/nukelab-data'

CASE="supported optional keys are accepted"
write_env_files "$BASE_EXAMPLE" "$BASE_TARGET
$OPTIONAL_TARGET"
run_case false
assert_status 0
assert_output_not_contains "Missing keys"
assert_output_not_contains "Stale keys"

CASE="unknown key is still reported stale"
write_env_files "$BASE_EXAMPLE" "$BASE_TARGET
$OPTIONAL_TARGET
RETIRED_OPTION=1"
run_case false
assert_status 1
assert_output_contains "Stale keys"
assert_output_contains "RETIRED_OPTION"
assert_output_not_contains "COMPOSE_OVERLAYS"

CASE="required key missing is still reported"
write_env_files "$BASE_EXAMPLE" 'JWT_SECRET=template-jwt-secret
SESSION_SECRET=template-session-secret'
run_case false
assert_status 1
assert_output_contains "Missing keys"
assert_output_contains "APP_ENV"

CASE="template key present in both files passes"
write_env_files "$BASE_EXAMPLE
LEGACY_SETTING=1" "$BASE_TARGET
LEGACY_SETTING=1"
run_case false
assert_status 0

CASE="key removed from the template is still reported stale"
write_env_files "$BASE_EXAMPLE" "$BASE_TARGET
LEGACY_SETTING=1"
run_case false
assert_status 1
assert_output_contains "Stale keys"
assert_output_contains "LEGACY_SETTING"

CASE="--changed reports key names without values"
write_env_files "$BASE_EXAMPLE" 'APP_ENV=production
JWT_SECRET=changed-jwt-value-4b1c
SESSION_SECRET=changed-session-value-9f3a'
run_case true
assert_status 1
assert_output_contains "Changed values"
assert_output_contains "JWT_SECRET"
assert_output_contains "SESSION_SECRET"
assert_output_not_contains "changed-jwt-value-4b1c"
assert_output_not_contains "changed-session-value-9f3a"
assert_output_not_contains "template-jwt-secret"
assert_output_not_contains "template-session-secret"

echo "PASS: check-env harness completed (${PASSES} assertions)"
