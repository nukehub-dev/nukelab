#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause
#
# Hermetic regressions for `nukelabctl doctor --pre-upgrade`. Compose, engine,
# psql and network probes are bash stubs; no daemon or network is required.

# shellcheck disable=SC2034
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-doctor-pre.XXXXXX")"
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

# ─── Minimal output/dispatcher contract ────────────────────────────────────

BOLD=""
RESET=""
CONTAINER_ENGINE="testengine"
COMPOSE="testcompose"
COMPOSE_ARGS=(-f "$ROOT/compose.yml")
DIR="$ROOT"
USE_DEV_MODE=false
DOCTOR_CONTAINER_PREFIX="rehearsal"

ok() { echo "OK: $*"; }
warn() { echo "WARN: $*"; }
err() { echo "ERR: $*" >&2; }
info() { echo "INFO: $*"; }
step() { echo "STEP: $*"; }
die() {
    echo "DIE: $*" >&2
    exit 1
}

# shellcheck source=../manage.d/doctor.sh
source "$ROOT/scripts/manage.d/doctor.sh"

_doctor_timeout() {
    shift
    "$@"
}

# ─── Fixture state ─────────────────────────────────────────────────────────

REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend:2.4.1"
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"
REF_TRAEFIK="docker.io/library/traefik:v3.7.19"
CURRENT_REV="0af8d939f206"
CANDIDATE_HEAD="d42cf30ea917"
MAINTENANCE_STATE="false"
QUEUED_LAUNCHES=0
ACTIVE_LAUNCHES=0
ACTIVE_SERVERS=0
RECOVERY_ROWS=0
ACTIVE_BATCH=0
BATCH_TABLE="t"
MISSING_IMAGE_REF=""
OMIT_SERVICE=""
OMIT_KEY=""
OVERRIDE_SERVICE=""
OVERRIDE_KEY=""
OVERRIDE_VALUE=""
PROXY_RUNNING=true
ENGINE_LOG="$WORK/engine-log"

emit_service() {
    local name="$1" image="$2"
    shift 2
    echo "  ${name}:"
    echo "    image: ${image}"
    echo "    environment:"
    local entry key value
    for entry in "$@"; do
        key="${entry%%=*}"
        value="${entry#*=}"
        if [ "$name" = "$OMIT_SERVICE" ] && [ "$key" = "$OMIT_KEY" ]; then
            continue
        fi
        if [ "$name" = "$OVERRIDE_SERVICE" ] && [ "$key" = "$OVERRIDE_KEY" ]; then
            value="$OVERRIDE_VALUE"
        fi
        printf '      %s: "%s"\n' "$key" "$value"
    done
}

render_config() {
    echo "name: rehearsal"
    echo "services:"
    emit_service backend "$REF_BACKEND" \
        APP_ENV=production \
        DEV_MODE=false \
        JWT_SECRET=SUPER-JWT-SECRET-123 \
        SESSION_SECRET=SUPER-SESSION-SECRET-456 \
        USER_AUTH_SECRETS_DIR=/run/user-secrets
    emit_service frontend "$REF_FRONTEND"
    emit_service celery-worker "$REF_BACKEND" \
        APP_ENV=production \
        DEV_MODE=false \
        JWT_SECRET=SUPER-JWT-SECRET-123 \
        SESSION_SECRET=SUPER-SESSION-SECRET-456 \
        USER_AUTH_SECRETS_DIR=/run/user-secrets
    emit_service celery-beat "$REF_BACKEND" \
        APP_ENV=production \
        DEV_MODE=false \
        JWT_SECRET=SUPER-JWT-SECRET-123 \
        SESSION_SECRET=SUPER-SESSION-SECRET-456 \
        USER_AUTH_SECRETS_DIR=/run/user-secrets
    emit_service traefik "$REF_TRAEFIK"
}

testcompose() {
    local joined=" $* "
    case "$joined" in
        *" version --short "*) echo "2.26.1" ;;
        *" version "*) echo "Docker Compose version v2.26.1" ;;
        *" config --quiet "*) return 0 ;;
        *" config "*) render_config ;;
        *) return 1 ;;
    esac
}

testengine() {
    case "${1:-}" in
        info)
            return 0
            ;;
        image)
            [ "${2:-}" = "inspect" ] || return 1
            local ref="${3:-}"
            [ -n "$ref" ] || return 1
            if [ -n "$MISSING_IMAGE_REF" ] && [ "$ref" = "$MISSING_IMAGE_REF" ]; then
                return 1
            fi
            printf 'sha256:%s\n' "$ref"
            ;;
        ps)
            local pattern=""
            while [ $# -gt 0 ]; do
                case "$1" in
                    --filter)
                        pattern="$2"
                        shift 2
                        ;;
                    *)
                        shift
                        ;;
                esac
            done
            printf 'ps %s\n' "$pattern" >> "$ENGINE_LOG"
            if [ "$pattern" = "name=^rehearsal-server-" ] && [ "${RUNNING_SERVERS:-0}" -gt 0 ]; then
                echo "rehearsal-server-demo"
            fi
            if [ "$pattern" = "name=^rehearsal-launch-" ] && [ "${RUNNING_LAUNCHES:-0}" -gt 0 ]; then
                echo "rehearsal-launch-demo"
            fi
            ;;
        inspect)
            echo "$REF_TRAEFIK"
            ;;
        run)
            printf 'run %s\n' "$*" >> "$ENGINE_LOG"
            case " $* " in
                *" alembic heads "*)
                    echo "${CANDIDATE_HEAD} (head)"
                    ;;
                *" alembic show "*)
                    echo "Revision: ${CURRENT_REV}"
                    ;;
                *" traefik "*)
                    return "${PROXY_VALIDATION_RC:-124}"
                    ;;
                *)
                    return 1
                    ;;
            esac
            ;;
        *)
            return 1
            ;;
    esac
}

_doctor_container_running() {
    [ "${1:-}" = "${DOCTOR_CONTAINER_PREFIX}-traefik" ] && $PROXY_RUNNING
}

_doctor_load_schema() {
    _DOCTOR_DB_STATE="reachable"
}

_doctor_psql() {
    local sql="$1"
    case "$sql" in
        *"to_regclass('public.alembic_version')"*) echo "t" ;;
        *"SELECT version_num FROM alembic_version"*) echo "$CURRENT_REV" ;;
        *"to_regclass('public.system_settings')"*) echo "t" ;;
        *"FROM system_settings WHERE key = 'maintenance_mode'"*) echo "$MAINTENANCE_STATE" ;;
        *"FROM server_queue"*) echo "$QUEUED_LAUNCHES" ;;
        *"FROM servers WHERE status"*) echo "$ACTIVE_SERVERS" ;;
        *"FROM server_launch_operations WHERE state IN ('prepared', 'executing')"*) echo "$ACTIVE_LAUNCHES" ;;
        *"FROM server_launch_operations WHERE state = 'uncertain'"*) echo "$RECOVERY_ROWS" ;;
        *"to_regclass('public.batch_jobs')"*) echo "$BATCH_TABLE" ;;
        *"FROM batch_jobs"*) echo "$ACTIVE_BATCH" ;;
        *) return 1 ;;
    esac
}

run_pre_upgrade() {
    local output="$1"
    if (_doctor_pre_upgrade) > "$output" 2>&1; then
        return 0
    else
        return $?
    fi
}

# ─── Case 1: clean pass, isolated container prefix, production settings ────

: > "$ENGINE_LOG"
output="$WORK/clean.out"
run_pre_upgrade "$output" || fail "clean pre-upgrade must pass"
assert_contains "$output" "[1/8]"
assert_contains "$output" "[8/8]"
assert_contains "$output" "Pre-upgrade preflight passed"
assert_contains "$output" "Candidate Alembic head: d42cf30ea917"
assert_contains "$output" "current=0af8d939f206 candidate_head=d42cf30ea917 (migration required)"
assert_contains "$ENGINE_LOG" "name=^rehearsal-server-"
assert_contains "$ENGINE_LOG" "infrastructure/traefik:/etc/traefik:ro"
assert_contains "$ENGINE_LOG" "docker.io/library/traefik:v3.7.19"
assert_not_contains "$output" "SUPER-JWT-SECRET-123"
assert_not_contains "$output" "SUPER-SESSION-SECRET-456"

# ─── Case 2: live work blocks the cutover ──────────────────────────────────

QUEUED_LAUNCHES=1
output="$WORK/live-work.out"
if run_pre_upgrade "$output"; then
    fail "queued launches must fail the live-work guard"
fi
assert_contains "$output" "Live-work guard found work that must be drained"
assert_contains "$output" "queued_launches=1"
assert_contains "$output" "live_work=busy"
QUEUED_LAUNCHES=0

# ─── Case 2b: an active server row blocks the cutover ──────────────────────

ACTIVE_SERVERS=1
output="$WORK/live-server-row.out"
if run_pre_upgrade "$output"; then
    fail "active server rows must fail the live-work guard"
fi
assert_contains "$output" "Live-work guard found work that must be drained"
assert_contains "$output" "server_rows=1"
assert_contains "$output" "live_work=busy"
ACTIVE_SERVERS=0

# ─── Case 3: missing rendered required key fails ───────────────────────────

OMIT_SERVICE="celery-worker"
OMIT_KEY="SESSION_SECRET"
output="$WORK/missing-key.out"
if run_pre_upgrade "$output"; then
    fail "a missing rendered SESSION_SECRET must fail"
fi
assert_contains "$output" "Rendered settings are missing required keys for celery-worker: SESSION_SECRET"
assert_not_contains "$output" "SUPER-JWT-SECRET-123"
assert_not_contains "$output" "SUPER-SESSION-SECRET-456"
OMIT_SERVICE=""
OMIT_KEY=""

# ─── Case 3b: development JWT default in production fails ──────────────────

OVERRIDE_SERVICE="celery-worker"
OVERRIDE_KEY="JWT_SECRET"
OVERRIDE_VALUE="dev-jwt-secret-change-in-production-min-32-chars"
output="$WORK/dev-default-key.out"
if run_pre_upgrade "$output"; then
    fail "a development JWT default in production must fail"
fi
assert_contains "$output" "Rendered JWT_SECRET is empty or uses the development default for celery-worker"
assert_not_contains "$output" "$OVERRIDE_VALUE"

# ─── Case 3c: empty session secret in production fails ─────────────────────

OVERRIDE_KEY="SESSION_SECRET"
OVERRIDE_VALUE=""
output="$WORK/empty-key.out"
if run_pre_upgrade "$output"; then
    fail "an empty production session secret must fail"
fi
assert_contains "$output" "Rendered SESSION_SECRET is empty or uses the development default for celery-worker"
OVERRIDE_SERVICE=""
OVERRIDE_KEY=""
OVERRIDE_VALUE=""

# ─── Case 4: missing pinned candidate image fails ──────────────────────────

MISSING_IMAGE_REF="$REF_BACKEND"
output="$WORK/missing-image.out"
if run_pre_upgrade "$output"; then
    fail "a missing pinned backend image must fail"
fi
assert_contains "$output" "Pinned candidate image is missing locally: backend"
assert_contains "$output" "images=fail"
MISSING_IMAGE_REF=""

# ─── Case 5: enabled maintenance is a warning but still passes ─────────────

MAINTENANCE_STATE="true"
output="$WORK/maintenance.out"
run_pre_upgrade "$output" || fail "enabled maintenance must be a warning, not a failure"
assert_contains "$output" "Maintenance mode is enabled in system_settings"
assert_contains "$output" "maintenance=enabled"
assert_contains "$output" "Pre-upgrade preflight passed with 1 warning(s)"
MAINTENANCE_STATE="false"

echo "test_doctor_pre_upgrade.sh: all assertions passed"
