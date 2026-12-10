#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause
#
# Hermetic regressions for `nukelabctl doctor --post-upgrade`. All external
# probes are bash stubs; no daemon, network, or running stack is required.

# shellcheck disable=SC2034
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-doctor-post.XXXXXX")"
trap 'rm -rf "$WORK"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

assert_contains() {
    local file="$1" needle="$2"
    grep -qF -- "$needle" "$file" || fail "expected output to contain: ${needle}"
}

assert_not_contains() {
    local file="$1" needle="$2"
    if grep -qF -- "$needle" "$file"; then
        fail "output must not contain: ${needle}"
    fi
}

assert_equals() {
    local actual="$1" expected="$2" label="$3"
    [ "$actual" = "$expected" ] || fail "${label}: expected '${expected}', got '${actual}'"
}

# ─── Minimal output/dispatcher contract ────────────────────────────────────

BOLD=""
RESET=""
CONTAINER_ENGINE="testengine"
COMPOSE="testcompose"
COMPOSE_ARGS=(-f "$ROOT/compose.yml")
DIR="$ROOT"
USE_DEV_MODE=false

DOCTOR_CONTAINER_PREFIX="nukelab"
DOCTOR_API_BASE_URL="http://127.0.0.1:8080"
DOCTOR_EXPECTED_VERSION="2.4.1"
DOCTOR_ALLOW_MAINTENANCE=false
DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS=30
DOCTOR_INGRESS_RETRIES=3
DOCTOR_INGRESS_RETRY_DELAY_SECONDS=0

ok() { echo "OK: $*"; }
warn() { echo "WARN: $*"; }
err() { echo "ERR: $*" >&2; }
info() { echo "INFO: $*"; }
step() { echo "STEP: $*"; }
die() {
    echo "DIE: $*" >&2
    exit 1
}
_doctor_container_running() { return 0; }
_nukelab_version() { echo "2.4.1"; }
testengine() { return 0; }
LOCAL_PROBE_MODE=""
testcompose() {
    if [ -z "$LOCAL_PROBE_MODE" ]; then
        return 0
    fi
    local arg url=""
    for arg in "$@"; do
        case "$arg" in
            http://127.0.0.1:8000/*) url="$arg" ;;
        esac
    done
    if [ "$LOCAL_PROBE_MODE" = "unreachable" ]; then
        return 3
    fi
    case "$url" in
        */api/system/health) printf '200\n{"status":"healthy"}' ;;
        */api/health/status) printf '200\n{"version":"2.4.1"}' ;;
        *) return 3 ;;
    esac
}

# shellcheck source=../manage.d/doctor.sh
source "$ROOT/scripts/manage.d/doctor.sh"

# Run stubs directly instead of through the real timeout binary.
_doctor_timeout() {
    shift
    "$@"
}

# ─── Curl stub ─────────────────────────────────────────────────────────────

CURL_CODES="$WORK/curl-codes"
CURL_RCS="$WORK/curl-rcs"
CURL_BODIES="$WORK/curl-bodies"
CURL_LOG="$WORK/curl-log"
mkdir -p "$CURL_BODIES"
: > "$CURL_CODES"
: > "$CURL_RCS"
: > "$CURL_LOG"

reset_curl() {
    : > "$CURL_CODES"
    : > "$CURL_RCS"
    : > "$CURL_LOG"
    rm -f "$CURL_BODIES"/*
}

# curl_case <http_code> <body> [curl_rc]
curl_case() {
    local code="$1" body="$2" rc="${3:-0}" index
    index=$(($(wc -l < "$CURL_CODES") + 1))
    printf '%s\n' "$code" >> "$CURL_CODES"
    printf '%s\n' "$rc" >> "$CURL_RCS"
    printf '%s' "$body" > "$CURL_BODIES/$index"
}

curl() {
    local out="" url="" arg
    while [ $# -gt 0 ]; do
        case "$1" in
            -o)
                out="$2"
                shift 2
                ;;
            --connect-timeout | --max-time)
                shift 2
                ;;
            -w)
                shift 2
                ;;
            -sS)
                shift
                ;;
            *)
                url="$1"
                shift
                ;;
        esac
    done
    [ -n "$url" ] || return 2

    local index code rc
    index=$(($(wc -l < "$CURL_LOG") + 1))
    printf '%s\n' "$url" >> "$CURL_LOG"
    code=$(sed -n "${index}p" "$CURL_CODES")
    rc=$(sed -n "${index}p" "$CURL_RCS")
    code="${code:-200}"
    rc="${rc:-0}"
    if [ "$rc" -ne 0 ]; then
        return "$rc"
    fi
    if [ -n "$out" ]; then
        cp "$CURL_BODIES/$index" "$out" 2> /dev/null || : > "$out"
    fi
    printf '%s' "$code"
}

# ─── Post-upgrade check stubs ──────────────────────────────────────────────

_doctor_check_recovery_config() { :; }
_doctor_load_schema() {
    _DOCTOR_DB_STATE="reachable"
    _DOCTOR_SCHEMA_WORKER_HB=true
    _DOCTOR_SCHEMA_LAUNCH_COLUMNS=true
    _DOCTOR_SCHEMA_BACKUP_COLUMNS=true
    _DOCTOR_SCHEMA_RESTORE_COLUMNS=true
}
_doctor_post_check_engine() {
    if [ "${STUB_ENGINE_SLEEP:-0}" -gt 0 ]; then
        sleep "$STUB_ENGINE_SLEEP"
    fi
    _doctor_pass "Stub container engine reachable"
}
_doctor_post_check_stack() {
    if [ -n "${STUB_STACK_MARKER:-}" ]; then
        printf 'ran\n' >> "$STUB_STACK_MARKER"
    fi
    _doctor_pass "Stub required services running"
}
_doctor_post_check_images() { _doctor_pass "Stub image identity"; }
_doctor_post_check_schema() { _doctor_pass "Stub schema head"; }
_doctor_post_check_worker() { _doctor_pass "Stub worker heartbeat"; }
_doctor_post_check_beat() { _doctor_pass "Stub Beat presence"; }
_doctor_post_check_recovery() { _doctor_pass "Stub recovery rows"; }
_doctor_post_check_batch_jobs() { _doctor_pass "Stub batch tables"; }

run_post_upgrade() {
    local output="$1"
    if (_doctor_post_upgrade) > "$output" 2>&1; then
        return 0
    else
        return $?
    fi
}

# ─── Case 1: maintenance status fails by default ───────────────────────────

reset_curl
curl_case 503 '{"status":"maintenance","message":"System under maintenance","secret":"SUPERSECRET"}' 0
curl_case 200 '{"version":"2.4.1","secret":"SUPERSECRET"}' 0
DOCTOR_ALLOW_MAINTENANCE=false

output="$WORK/maintenance-default.out"
if run_post_upgrade "$output"; then
    fail "maintenance status must fail without --allow-maintenance"
fi
assert_contains "$output" "API is in maintenance mode"
assert_contains "$output" "disable maintenance"
assert_contains "$output" "api=maintenance"
assert_not_contains "$output" "SUPERSECRET"
assert_equals "$(wc -l < "$CURL_LOG")" "2" "HTTP maintenance status is not retried"

# ─── Case 2: --allow-maintenance accepts the expected state ────────────────

reset_curl
curl_case 503 '{"status":"maintenance","message":"System under maintenance","secret":"SUPERSECRET"}' 0
curl_case 200 '{"version":"2.4.1","secret":"SUPERSECRET"}' 0
DOCTOR_ALLOW_MAINTENANCE=true

output="$WORK/maintenance-allowed.out"
run_post_upgrade "$output" || fail "--allow-maintenance must accept the expected maintenance state"
assert_contains "$output" "expected maintenance state"
assert_contains "$output" "Post-upgrade verification passed"
assert_not_contains "$output" "SUPERSECRET"

# ─── Case 3: transient ingress failure retries then succeeds ───────────────

reset_curl
curl_case 000 '' 56
curl_case 200 '{"status":"healthy"}' 0
curl_case 200 '{"version":"2.4.1"}' 0
DOCTOR_ALLOW_MAINTENANCE=false
_DOCTOR_FAIL=0
_DOCTOR_POST_EXPECTED_VERSION="2.4.1"
_DOCTOR_POST_API_STATE="unknown"

output="$WORK/transient-retry.out"
_doctor_post_check_api > "$output" 2>&1
assert_equals "$_DOCTOR_POST_API_STATE" "pass" "transient retry API state"
assert_contains "$output" "retrying"
assert_equals "$(wc -l < "$CURL_LOG")" "3" "retry curl call count"

# ─── Case 3a: a bounded request timeout also retries ───────────────────────

reset_curl
curl_case 000 '' 28
curl_case 200 '{"status":"healthy"}' 0
curl_case 200 '{"version":"2.4.1"}' 0
_DOCTOR_FAIL=0
_DOCTOR_POST_EXPECTED_VERSION="2.4.1"
_DOCTOR_POST_API_STATE="unknown"

output="$WORK/transient-timeout.out"
_doctor_post_check_api > "$output" 2>&1
assert_equals "$_DOCTOR_POST_API_STATE" "pass" "transient timeout API state"
assert_contains "$output" "retrying"
assert_equals "$(wc -l < "$CURL_LOG")" "3" "timeout retry curl call count"

# ─── Case 3b: local API probe works without ingress ────────────────────────

reset_curl
DOCTOR_API_PROBE="local"
LOCAL_PROBE_MODE="success"
output="$WORK/local-probe.out"
run_post_upgrade "$output" || fail "local API probe must pass without public ingress"
assert_contains "$output" "API basic health from inside the backend container returned healthy"
assert_contains "$output" "api_probe=local"
assert_contains "$output" "Post-upgrade verification passed"
assert_equals "$(wc -l < "$CURL_LOG")" "0" "local probe curl call count"
assert_not_contains "$output" "SUPERSECRET"

# ─── Case 3c: unreachable local probe fails clearly ────────────────────────

reset_curl
LOCAL_PROBE_MODE="unreachable"
output="$WORK/local-probe-unreachable.out"
if run_post_upgrade "$output"; then
    fail "an unreachable local API probe must fail"
fi
assert_contains "$output" "API health is not reachable from inside the backend container"
assert_contains "$output" "api_probe=local"
assert_contains "$output" "api=unreachable"
LOCAL_PROBE_MODE="success"

# ─── Case 3d: auto falls back to local on a connection failure ─────────────

reset_curl
curl_case 000 '' 7
DOCTOR_API_PROBE="auto"
DOCTOR_INGRESS_RETRIES=0
output="$WORK/auto-fallback.out"
run_post_upgrade "$output" || fail "auto probe must fall back to local on connection failure"
assert_contains "$output" "falling back to the backend-local API probe"
assert_contains "$output" "api_probe=local"
assert_contains "$output" "Post-upgrade verification passed"
DOCTOR_INGRESS_RETRIES=3
DOCTOR_API_PROBE="public"
LOCAL_PROBE_MODE=""

# ─── Case 3e: digest-pinned running images match local identity ────────────

DIGEST_REF="ghcr.io/nukehub-dev/nukelab-backend@sha256:$(printf 'a%.0s' {1..64})"
FRONTEND_DIGEST_REF="ghcr.io/nukehub-dev/nukelab-frontend@sha256:$(printf 'b%.0s' {1..64})"
RUNNING_BACKEND_ID="sha256:$(printf '1%.0s' {1..64})"
RUNNING_FRONTEND_ID="sha256:$(printf '2%.0s' {1..64})"
LOCAL_BACKEND_ID="$RUNNING_BACKEND_ID"
LOCAL_FRONTEND_ID="$RUNNING_FRONTEND_ID"
DIGEST_RESOLVE_FAIL=false

run_real_image_check() {
    local output="$1" state_file="$2"
    (
        # Restore the real image-identity check (the test stubbed it above).
        # shellcheck source=../doctor/post_upgrade.sh
        source "$ROOT/scripts/doctor/post_upgrade.sh"
        _doctor_timeout() {
            shift
            "$@"
        }
        _doctor_container_running() { return 0; }
        USE_DEV_MODE=false
        NUKELAB_IMAGE_TAG="2.4.1"
        _DOCTOR_POST_EXPECTED_VERSION="2.4.1"
        _DOCTOR_POST_IMAGE_STATE="unknown"
        testengine() {
            if [ "$1" = "inspect" ]; then
                case "$2" in
                    nukelab-backend | nukelab-celery-worker | nukelab-celery-beat)
                        printf '%s|%s\n' "$DIGEST_REF" "$RUNNING_BACKEND_ID"
                        ;;
                    nukelab-frontend)
                        printf '%s|%s\n' "$FRONTEND_DIGEST_REF" "$RUNNING_FRONTEND_ID"
                        ;;
                    *) return 1 ;;
                esac
            elif [ "$1" = "image" ]; then
                if $DIGEST_RESOLVE_FAIL && [ "$3" = "$DIGEST_REF" ]; then
                    return 1
                fi
                case "$3" in
                    "$DIGEST_REF") echo "$LOCAL_BACKEND_ID" ;;
                    "$FRONTEND_DIGEST_REF") echo "$LOCAL_FRONTEND_ID" ;;
                    *) return 1 ;;
                esac
            fi
        }
        _doctor_post_check_images
        printf '%s\n' "$_DOCTOR_POST_IMAGE_STATE" > "$state_file"
    ) > "$output" 2>&1
}

output="$WORK/digest-match.out"
state="$WORK/digest-match.state"
run_real_image_check "$output" "$state"
[ "$(cat "$state")" = "pass" ] || fail "matching digest refs must pass image identity"
assert_contains "$output" "Running service images match the pinned release 2.4.1"
assert_contains "$output" "digest:aaaaaaaaaaaa"
assert_contains "$output" "digest:bbbbbbbbbbbb"
assert_not_contains "$output" "$DIGEST_REF"
assert_not_contains "$output" "$FRONTEND_DIGEST_REF"

output="$WORK/digest-mismatch.out"
state="$WORK/digest-mismatch.state"
LOCAL_BACKEND_ID="sha256:$(printf '9%.0s' {1..64})"
run_real_image_check "$output" "$state"
[ "$(cat "$state")" = "mismatch" ] || fail "a mismatched digest image ID must fail image identity"
assert_contains "$output" "digest:aaaaaaaaaaaa"
assert_contains "$output" "local=999999999999"
assert_contains "$output" "running=111111111111"
assert_not_contains "$output" "$DIGEST_REF"
LOCAL_BACKEND_ID="$RUNNING_BACKEND_ID"

# ─── Case 3f: an unresolvable digest reference fails actionably ────────────

output="$WORK/digest-unresolved.out"
state="$WORK/digest-unresolved.state"
DIGEST_RESOLVE_FAIL=true
run_real_image_check "$output" "$state"
[ "$(cat "$state")" = "mismatch" ] || fail "an unresolvable digest reference must fail image identity"
assert_contains "$output" "unresolved locally"
assert_contains "$output" "pull the pinned image"
assert_not_contains "$output" "$DIGEST_REF"
DIGEST_RESOLVE_FAIL=false

# ─── Case 4: overall deadline stops the run ────────────────────────────────

reset_curl
DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS=1
STUB_ENGINE_SLEEP=2
STUB_STACK_MARKER="$WORK/stack-marker"
rm -f "$STUB_STACK_MARKER"

output="$WORK/deadline.out"
if run_post_upgrade "$output"; then
    fail "expired deadline must fail the verifier"
fi
assert_contains "$output" "deadline"
assert_contains "$output" "remaining checks were not run"
[ ! -e "$STUB_STACK_MARKER" ] || fail "a check ran after the deadline expired"
STUB_ENGINE_SLEEP=0
DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS=30

# ─── Case 5: psql and Compose probes receive EOF on stdin ──────────────────

# psql through compose exec.
printf 'leaked\n' > "$WORK/stdin-leak"
testcompose() {
    if IFS= read -r line; then
        printf 'stdin not detached: %s\n' "$line" >> "$WORK/stdin-leak"
        return 90
    fi
    echo "42"
}
result=$(_doctor_psql "SELECT 1" < <(printf 'leaked\n'))
assert_equals "$result" "42" "psql probe result"
assert_not_contains "$WORK/stdin-leak" "stdin not detached"

# Candidate Alembic probe through compose exec.
testcompose() {
    if IFS= read -r line; then
        printf 'stdin not detached: %s\n' "$line" >> "$WORK/stdin-leak"
        return 90
    fi
    echo "d42cf30ea917 (head)"
}
output="$WORK/schema-stdin.out"
(
    # Restore the real post-upgrade schema check (the test stubbed it above).
    # shellcheck source=../doctor/post_upgrade.sh
    source "$ROOT/scripts/doctor/post_upgrade.sh"
    _doctor_timeout() {
        shift
        "$@"
    }
    _DOCTOR_DB_STATE="reachable"
    _DOCTOR_POST_SCHEMA_STATE="unknown"
    _doctor_psql() {
        case "$1" in
            *to_regclass*) echo "t" ;;
            *) echo "d42cf30ea917" ;;
        esac
    }
    _doctor_post_check_schema
) < <(printf 'leaked\n') > "$output" 2>&1
assert_contains "$output" "Database schema matches the backend image head"
assert_not_contains "$WORK/stdin-leak" "stdin not detached"

# ─── Case 6: missing HOME does not abort the verifier ──────────────────────

reset_curl
curl_case 200 '{"status":"healthy"}' 0
curl_case 200 '{"version":"2.4.1"}' 0
DOCTOR_ALLOW_MAINTENANCE=false
output="$WORK/no-home.out"
if (
    unset HOME
    _doctor_post_upgrade
) > "$output" 2>&1; then
    :
else
    fail "post-upgrade verifier must not depend on HOME"
fi
assert_contains "$output" "Post-upgrade verification passed"

echo "test_doctor_post_upgrade.sh: all assertions passed"
