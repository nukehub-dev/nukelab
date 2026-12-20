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

assert_no_pull() {
    if grep -qE '(^| )pull( |$)' "$ENGINE_LOG"; then
        fail "candidate probes must not pull images"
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

DOCTOR_EXPECTED_VERSION="2.4.1"
NUKELAB_IMAGE_TAG="2.4.1"

_doctor_timeout() {
    shift
    "$@"
}

# ─── Fixture state ─────────────────────────────────────────────────────────

RELEASE_VERSION="2.4.1"
CURRENT_REV="0af8d939f206"
CANDIDATE_HEAD="d42cf30ea917"

REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend:${RELEASE_VERSION}"
REF_WORKER="$REF_BACKEND"
REF_BEAT="$REF_BACKEND"
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:${RELEASE_VERSION}"
REF_TRAEFIK="docker.io/library/traefik:v3.7.19"

declare -A IMAGE_IDS=()
declare -A IMAGE_APP_VERSIONS=()
declare -A IMAGE_LABELS=()

MAINTENANCE_STATE="false"
QUEUED_LAUNCHES=0
ACTIVE_LAUNCHES=0
ACTIVE_SERVERS=0
RECOVERY_ROWS=0
BATCH_TABLE="t"
BATCH_QUEUED=0
BATCH_STARTING=0
BATCH_RUNNING=0
BATCH_CANCELLING=0
BATCH_RECOVERY_REQUIRED=0
BACKUP_PENDING=0
BACKUP_IN_PROGRESS=0
BACKUP_RECOVERY_REQUIRED=0
RESTORE_PENDING=0
RESTORE_IN_PROGRESS=0
RESTORE_RECOVERY_REQUIRED=0
VOLUME_GUARDS=0
RUNNING_SERVERS=0
RUNNING_LAUNCHES=0
RUNNING_JOBS=0
RUNNING_RECOVERY=0
PSQL_UNAVAILABLE=false
PS_UNAVAILABLE=false
DB_REACHABLE=true
MISSING_IMAGE_REF=""
OMIT_SERVICE=""
OMIT_KEY=""
OVERRIDE_SERVICE=""
OVERRIDE_KEY=""
OVERRIDE_VALUE=""
PROXY_RUNNING=true
ENGINE_LOG="$WORK/engine-log"

# The effective proxy mount is what the doctor must follow. The default is the
# ordinary checkout; individual cases can point at a site overlay directory.
TRAEFIK_CONFIG_CONTAINER="/etc/traefik/traefik.yml"
TRAEFIK_STATIC_SOURCE="$ROOT/infrastructure/traefik/traefik.yml"
TRAEFIK_STATIC_TARGET="/etc/traefik/traefik.yml"
TRAEFIK_DYNAMIC_SOURCE="$ROOT/infrastructure/traefik/dynamic"
TRAEFIK_DYNAMIC_TARGET="/etc/traefik/dynamic"
TRAEFIK_EXTRA_MOUNTS=()

reset_traefik_mounts() {
    TRAEFIK_CONFIG_CONTAINER="/etc/traefik/traefik.yml"
    TRAEFIK_STATIC_SOURCE="$ROOT/infrastructure/traefik/traefik.yml"
    TRAEFIK_STATIC_TARGET="/etc/traefik/traefik.yml"
    TRAEFIK_DYNAMIC_SOURCE="$ROOT/infrastructure/traefik/dynamic"
    TRAEFIK_DYNAMIC_TARGET="/etc/traefik/dynamic"
    TRAEFIK_EXTRA_MOUNTS=()
}

reset_candidate_refs() {
    REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend:${RELEASE_VERSION}"
    REF_WORKER="$REF_BACKEND"
    REF_BEAT="$REF_BACKEND"
    REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:${RELEASE_VERSION}"
}

clear_image_maps() {
    IMAGE_IDS=()
    IMAGE_APP_VERSIONS=()
    IMAGE_LABELS=()
}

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

emit_mount() {
    local source="$1" target="$2"
    echo "      - type: bind"
    echo "        source: ${source}"
    echo "        target: ${target}"
    echo "        read_only: true"
    echo "        bind: {}"
}

render_traefik() {
    local extra
    echo "  traefik:"
    echo "    image: ${REF_TRAEFIK}"
    echo "    command:"
    echo "      - --configFile=${TRAEFIK_CONFIG_CONTAINER}"
    echo "    volumes:"
    emit_mount "$TRAEFIK_STATIC_SOURCE" "$TRAEFIK_STATIC_TARGET"
    if [ -n "$TRAEFIK_DYNAMIC_SOURCE" ]; then
        emit_mount "$TRAEFIK_DYNAMIC_SOURCE" "$TRAEFIK_DYNAMIC_TARGET"
    fi
    for extra in "${TRAEFIK_EXTRA_MOUNTS[@]:-}"; do
        [ -n "$extra" ] || continue
        emit_mount "${extra%%|*}" "${extra#*|}"
    done
    emit_mount "/var/run/docker.sock" "/var/run/docker.sock"
    emit_mount "$WORK/certs" "/certs"
    echo "      - type: volume"
    echo "        source: letsencrypt"
    echo "        target: /letsencrypt"
    echo "        volume: {}"
    echo "    ports:"
    echo "      - target: 80"
    echo "        published: \"8080\""
    echo "        protocol: tcp"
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
    emit_service celery-worker "$REF_WORKER" \
        APP_ENV=production \
        DEV_MODE=false \
        JWT_SECRET=SUPER-JWT-SECRET-123 \
        SESSION_SECRET=SUPER-SESSION-SECRET-456 \
        USER_AUTH_SECRETS_DIR=/run/user-secrets
    emit_service celery-beat "$REF_BEAT" \
        APP_ENV=production \
        DEV_MODE=false \
        JWT_SECRET=SUPER-JWT-SECRET-123 \
        SESSION_SECRET=SUPER-SESSION-SECRET-456 \
        USER_AUTH_SECRETS_DIR=/run/user-secrets
    render_traefik
}

# ─── Engine and Compose stubs ──────────────────────────────────────────────

testcompose() {
    local joined=" $* "
    case "$joined" in
        *" pull "*) fail "Compose must not pull during the pre-upgrade probe" ;;
        *" version --short "*) echo "2.26.1" ;;
        *" version "*) echo "Docker Compose version v2.26.1" ;;
        *" config --quiet "*) return 0 ;;
        *" config "*) render_config ;;
        *) return 1 ;;
    esac
}

_test_image_id() {
    local ref="$1"
    case "$ref" in
        sha256:*) printf '%s\n' "$ref" ;;
        *)
            if [ -n "${IMAGE_IDS[$ref]:-}" ]; then
                printf '%s\n' "${IMAGE_IDS[$ref]}"
            else
                printf 'sha256:%s\n' "$ref"
            fi
            ;;
    esac
}

_test_image_inspect() {
    local ref="$1" format="$2" image_id
    if [ -n "$MISSING_IMAGE_REF" ] && [ "$ref" = "$MISSING_IMAGE_REF" ]; then
        return 1
    fi
    image_id="$(_test_image_id "$ref")"
    case "$format" in
        *Config.Env*)
            printf 'APP_VERSION=%s\n' "${IMAGE_APP_VERSIONS[$image_id]:-${RELEASE_VERSION}}"
            ;;
        *org.opencontainers.image.version*)
            printf '%s\n' "${IMAGE_LABELS[$image_id]:-}"
            ;;
        *Id*)
            printf '%s\n' "$image_id"
            ;;
        *)
            return 1
            ;;
    esac
}

# Run the proxy fixture exactly as the doctor requested it: find the mounted
# file for --configFile and treat fixture markers as Traefik v3.1 rejections.
_test_proxy_run() {
    local -a args=("$@")
    local i spec source target config_container="" config_host=""
    for ((i = 0; i < ${#args[@]}; i++)); do
        case "${args[$i]}" in
            --configFile=*) config_container="${args[$i]#--configFile=}" ;;
        esac
    done
    [ -n "$config_container" ] || return 1
    for ((i = 0; i < ${#args[@]}; i++)); do
        [ "${args[$i]}" = "-v" ] || continue
        spec="${args[$((i + 1))]}"
        source="${spec%%:*}"
        target="${spec#*:}"
        target="${target%%:*}"
        if [ "$target" = "$config_container" ]; then
            config_host="$source"
        elif [[ "$config_container" == "$target"/* ]]; then
            config_host="${source}/${config_container#"$target"/}"
        fi
    done
    [ -n "$config_host" ] || return 1
    [ -f "$config_host" ] || return 1
    if grep -q "INCOMPATIBLE_MARKER" "$config_host"; then
        return 1
    fi
    if grep -q "REJECTED_MARKER" "$config_host"; then
        return 1
    fi
    if [ "${PROXY_VALIDATION_RC:-124}" != "124" ]; then
        return "$PROXY_VALIDATION_RC"
    fi
    if ${PROXY_FILE_ERROR:-false}; then
        echo "time=now level=error msg=\"Error while building configuration (for the first time)\" error=\"collecting file configs: bad yaml\""
        return 124
    fi
    return 124
}

testengine() {
    printf 'engine %s\n' "$*" >> "$ENGINE_LOG"
    case "${1:-}" in
        info)
            return 0
            ;;
        pull)
            fail "Container engine must not pull during the pre-upgrade probe"
            ;;
        image)
            [ "${2:-}" = "inspect" ] || return 1
            local ref="${3:-}" format=""
            shift 3
            while [ $# -gt 0 ]; do
                case "$1" in
                    --format)
                        format="${2:-}"
                        shift 2
                        ;;
                    *)
                        shift
                        ;;
                esac
            done
            _test_image_inspect "$ref" "$format"
            ;;
        ps)
            $PS_UNAVAILABLE && return 1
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
            case "$pattern" in
                "name=^rehearsal-server-")
                    [ "$RUNNING_SERVERS" -gt 0 ] && echo "rehearsal-server-demo"
                    ;;
                "name=^rehearsal-launch-")
                    [ "$RUNNING_LAUNCHES" -gt 0 ] && echo "rehearsal-launch-demo"
                    ;;
                "name=^rehearsal-job-")
                    [ "$RUNNING_JOBS" -gt 0 ] && echo "rehearsal-job-demo"
                    ;;
                "name=^rehearsal-recovery-")
                    [ "$RUNNING_RECOVERY" -gt 0 ] && echo "rehearsal-recovery-demo"
                    ;;
            esac
            return 0
            ;;
        inspect)
            echo "$REF_TRAEFIK"
            ;;
        run)
            case " $* " in
                *" alembic heads "*)
                    echo "${CANDIDATE_HEAD} (head)"
                    ;;
                *" alembic show "*)
                    echo "Revision: ${CURRENT_REV}"
                    ;;
                *" traefik "*)
                    _test_proxy_run "$@"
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
    if $DB_REACHABLE; then
        _DOCTOR_DB_STATE="reachable"
    else
        _DOCTOR_DB_STATE="unreachable"
    fi
}

_doctor_psql() {
    local sql="$1" total
    $PSQL_UNAVAILABLE && return 1
    case "$sql" in
        *"to_regclass('public.alembic_version')"*) echo "t" ;;
        *"SELECT version_num FROM alembic_version"*) echo "$CURRENT_REV" ;;
        *"to_regclass('public.system_settings')"*) echo "t" ;;
        *"FROM system_settings WHERE key = 'maintenance_mode'"*) echo "$MAINTENANCE_STATE" ;;
        *"FROM server_queue"*) echo "$QUEUED_LAUNCHES" ;;
        *"FROM servers WHERE status"*) echo "$ACTIVE_SERVERS" ;;
        *"FROM server_launch_operations WHERE state IN ('prepared', 'executing')"*) echo "$ACTIVE_LAUNCHES" ;;
        *"FROM server_launch_operations WHERE state = 'uncertain'"*) echo "$RECOVERY_ROWS" ;;
        *"FROM volume_backups WHERE status IN ('pending', 'in_progress', 'recovery_required')"*)
            total=$((BACKUP_PENDING + BACKUP_IN_PROGRESS + BACKUP_RECOVERY_REQUIRED))
            echo "$total"
            ;;
        *"FROM volume_restores WHERE status IN ('pending', 'in_progress', 'recovery_required')"*)
            total=$((RESTORE_PENDING + RESTORE_IN_PROGRESS + RESTORE_RECOVERY_REQUIRED))
            echo "$total"
            ;;
        *"FROM volume_operations WHERE state IN ('reserved', 'running', 'recovery_required')"*) echo "$VOLUME_GUARDS" ;;
        *"to_regclass('public.batch_jobs')"*) echo "$BATCH_TABLE" ;;
        *"FROM batch_jobs"*)
            total=$((BATCH_QUEUED + BATCH_STARTING + BATCH_RUNNING + BATCH_CANCELLING + BATCH_RECOVERY_REQUIRED))
            echo "$total"
            ;;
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

write_proxy_fixture() {
    local dir="$1" marker="$2" provider_kind="$3" provider_path="$4"
    mkdir -p "$dir"
    {
        echo "global:"
        echo "  checkNewVersion: false"
        if [ -n "$marker" ]; then
            echo "  # ${marker}"
        fi
        echo "providers:"
        echo "  file:"
        echo "    ${provider_kind}: ${provider_path}"
        echo "    watch: true"
        echo "entryPoints:"
        echo "  web:"
        echo "    address: \":80\""
    } > "$dir/traefik.yml"
    echo "http:" > "$dir/dynamic.yml"
}

mkdir -p "$WORK/certs"
write_proxy_fixture "$WORK/site-ok" "" filename "/etc/traefik/site/dynamic.yml"
write_proxy_fixture "$WORK/site-bad" "INCOMPATIBLE_MARKER" filename "/etc/traefik/site/dynamic.yml"
write_proxy_fixture "$WORK/site-rejected" "REJECTED_MARKER" filename "/etc/traefik/site/dynamic.yml"
# A checkout configuration that the bundled v3.1 image would reject. The site
# override below replaces the effective mount, so this file is not used.
write_proxy_fixture "$WORK/checkout-incompatible" "INCOMPATIBLE_MARKER" directory "/etc/traefik/dynamic"

# ─── Case 1: clean pass, isolated container prefix, production settings ────

: > "$ENGINE_LOG"
output="$WORK/clean.out"
run_pre_upgrade "$output" || fail "clean pre-upgrade must pass"
assert_contains "$output" "[1/8]"
assert_contains "$output" "[8/8]"
assert_contains "$output" "Requested release version: 2.4.1"
assert_contains "$output" "Pre-upgrade preflight passed"
assert_contains "$output" "Candidate Alembic head: d42cf30ea917"
assert_contains "$output" "current=0af8d939f206 candidate_head=d42cf30ea917 (migration required)"
assert_contains "$output" "images=pass"
assert_contains "$output" "proxy=pass"
assert_contains "$ENGINE_LOG" "name=^rehearsal-server-"
assert_contains "$ENGINE_LOG" "name=^rehearsal-launch-"
assert_contains "$ENGINE_LOG" "name=^rehearsal-job-"
assert_contains "$ENGINE_LOG" "--network none"
assert_contains "$ENGINE_LOG" "--read-only"
assert_contains "$ENGINE_LOG" "--pull=never"
assert_contains "$ENGINE_LOG" "run --rm --network none --pull=never sha256:${REF_BACKEND} alembic heads"
assert_contains "$ENGINE_LOG" "sha256:${REF_TRAEFIK}"
assert_contains "$ENGINE_LOG" "-v ${ROOT}/infrastructure/traefik/traefik.yml:/etc/traefik/traefik.yml:ro"
assert_contains "$ENGINE_LOG" "-v ${ROOT}/infrastructure/traefik/dynamic:/etc/traefik/dynamic:ro"
assert_not_contains "$ENGINE_LOG" "docker.sock:/var/run/docker.sock"
assert_not_contains "$ENGINE_LOG" ":/letsencrypt:"
assert_not_contains "$ENGINE_LOG" "--publish"
assert_not_contains "$ENGINE_LOG" "-p 8080"
assert_contains "$ENGINE_LOG" "--tmpfs /letsencrypt"
assert_not_contains "$output" "SUPER-JWT-SECRET-123"
assert_not_contains "$output" "SUPER-SESSION-SECRET-456"
assert_not_contains "$output" "$WORK"
assert_no_pull

# ─── Case 1b: requested release resolution ─────────────────────────────────

# NUKELAB_VERSION is used when --expected-version is absent; a leading "v" is
# normalized to the bare image tag.
DOCTOR_EXPECTED_VERSION=""
NUKELAB_VERSION="v2.4.1"
output="$WORK/version-from-env.out"
run_pre_upgrade "$output" || fail "NUKELAB_VERSION must resolve the requested release"
assert_contains "$output" "Requested release version: 2.4.1"
assert_contains "$output" "images=pass"

# The checkout version helper is the last fallback.
_nukelab_version() {
    printf 'v%s\n' "$RELEASE_VERSION"
}
NUKELAB_VERSION=""
output="$WORK/version-from-helper.out"
run_pre_upgrade "$output" || fail "the checkout version helper must resolve the requested release"
assert_contains "$output" "Requested release version: 2.4.1"
assert_contains "$output" "images=pass"
DOCTOR_EXPECTED_VERSION="2.4.1"

# ─── Case 2: each outstanding work state blocks the cutover ───────────────

expect_live_work_failure() {
    local output="$1" needle="$2"
    if run_pre_upgrade "$output"; then
        fail "outstanding work must fail the live-work guard: ${needle}"
    fi
    assert_contains "$output" "Live-work guard found work that must be drained"
    assert_contains "$output" "$needle"
    assert_contains "$output" "live_work=busy"
}

QUEUED_LAUNCHES=1
expect_live_work_failure "$WORK/live-queued.out" "queued_launches=1"
QUEUED_LAUNCHES=0

ACTIVE_SERVERS=1
expect_live_work_failure "$WORK/live-server-row.out" "server_rows=1"
ACTIVE_SERVERS=0

ACTIVE_LAUNCHES=1
expect_live_work_failure "$WORK/live-launch-op.out" "active_launches=1"
ACTIVE_LAUNCHES=0

RECOVERY_ROWS=1
expect_live_work_failure "$WORK/live-recovery.out" "recovery_rows=1"
RECOVERY_ROWS=0

# One recovery-required batch job is the only outstanding work.
BATCH_RECOVERY_REQUIRED=1
expect_live_work_failure "$WORK/live-batch-recovery.out" "batch_jobs=1"
BATCH_RECOVERY_REQUIRED=0

# One cancelling batch job is the only outstanding work.
BATCH_CANCELLING=1
expect_live_work_failure "$WORK/live-batch-cancelling.out" "batch_jobs=1"
BATCH_CANCELLING=0

# One pending volume backup is the only outstanding work.
BACKUP_PENDING=1
expect_live_work_failure "$WORK/live-backup-pending.out" "volume_backups=1"
BACKUP_PENDING=0

# One in-progress volume backup is the only outstanding work.
BACKUP_IN_PROGRESS=1
expect_live_work_failure "$WORK/live-backup-in-progress.out" "volume_backups=1"
BACKUP_IN_PROGRESS=0

# One recovery-required volume backup is the only outstanding work.
BACKUP_RECOVERY_REQUIRED=1
expect_live_work_failure "$WORK/live-backup-recovery.out" "volume_backups=1"
BACKUP_RECOVERY_REQUIRED=0

# One in-progress volume restore is the only outstanding work.
RESTORE_IN_PROGRESS=1
expect_live_work_failure "$WORK/live-restore-in-progress.out" "volume_restores=1"
RESTORE_IN_PROGRESS=0

# One recovery-required volume restore is the only outstanding work.
RESTORE_RECOVERY_REQUIRED=1
expect_live_work_failure "$WORK/live-restore-recovery.out" "volume_restores=1"
RESTORE_RECOVERY_REQUIRED=0

VOLUME_GUARDS=1
expect_live_work_failure "$WORK/live-volume-guard.out" "volume_guards=1"
VOLUME_GUARDS=0

RUNNING_SERVERS=1
expect_live_work_failure "$WORK/live-server-container.out" "containers=1"
RUNNING_SERVERS=0

RUNNING_LAUNCHES=1
expect_live_work_failure "$WORK/live-launch-container.out" "containers=1"
RUNNING_LAUNCHES=0

RUNNING_JOBS=1
expect_live_work_failure "$WORK/live-job-container.out" "containers=1"
RUNNING_JOBS=0

RUNNING_RECOVERY=1
expect_live_work_failure "$WORK/live-recovery-container.out" "containers=1"
RUNNING_RECOVERY=0

# An unreachable database fails closed instead of looking drained.
DB_REACHABLE=false
if run_pre_upgrade "$WORK/live-db-unavailable.out"; then
    fail "an unavailable database must fail the preflight"
fi
assert_contains "$WORK/live-db-unavailable.out" "Live-work guard could not verify a drained stack"
assert_contains "$WORK/live-db-unavailable.out" "live_work=unavailable"
DB_REACHABLE=true

# A failed live-work query also fails closed.
PSQL_UNAVAILABLE=true
if run_pre_upgrade "$WORK/live-query-unavailable.out"; then
    fail "a failed drain query must fail the preflight"
fi
assert_contains "$WORK/live-query-unavailable.out" "Live-work guard could not count queued launches"
PSQL_UNAVAILABLE=false

# A failed container observation fails closed.
PS_UNAVAILABLE=true
if run_pre_upgrade "$WORK/live-container-unavailable.out"; then
    fail "a failed container observation must fail the preflight"
fi
assert_contains "$WORK/live-container-unavailable.out" "Live-work guard could not count active server containers"
PS_UNAVAILABLE=false

# A drained fixture still passes with the container checks in place.
output="$WORK/drained.out"
run_pre_upgrade "$output" || fail "the drained fixture must pass"
assert_contains "$output" "Live-work guard is clear"
assert_contains "$output" "live_work=pass"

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

# ─── Case 4: candidate identity failures and equivalent digest pins ────────

# Missing local image: fail, stop that image's probes, and never pull.
MISSING_IMAGE_REF="$REF_BACKEND"
: > "$ENGINE_LOG"
output="$WORK/missing-image.out"
if run_pre_upgrade "$output"; then
    fail "a missing pinned backend image must fail"
fi
assert_contains "$output" "Candidate image is missing locally for service: backend"
assert_contains "$output" "images=fail"
assert_contains "$output" "schema=unavailable"
assert_contains "$output" "Candidate backend image is unavailable"
assert_not_contains "$ENGINE_LOG" "alembic heads"
assert_no_pull
MISSING_IMAGE_REF=""

# Mixed backend/worker images fail even when both are locally present.
REF_WORKER="ghcr.io/nukehub-dev/nukelab-backend:2.4.0"
output="$WORK/mixed-images.out"
if run_pre_upgrade "$output"; then
    fail "mixed backend and worker images must fail"
fi
assert_contains "$output" "Candidate backend service images differ across backend, celery-worker and celery-beat"
assert_contains "$output" "images=fail"
reset_candidate_refs

# The same schema with the wrong baked backend version fails.
IMAGE_APP_VERSIONS["sha256:${REF_BACKEND}"]="2.4.0"
output="$WORK/wrong-app-version.out"
if run_pre_upgrade "$output"; then
    fail "a backend image with the wrong APP_VERSION must fail"
fi
assert_contains "$output" "Candidate backend image release version does not match the requested release: expected=2.4.1 observed=2.4.0 for service: backend"
assert_contains "$output" "images=fail"
assert_contains "$output" "schema=pass"
clear_image_maps

# A stale frontend tag fails even when the configured pin names that same stale
# tag. A configured pin or arbitrary tag alone is not release evidence.
NUKELAB_IMAGE_TAG="2.4.0"
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:2.4.0"
: > "$ENGINE_LOG"
output="$WORK/stale-frontend-stale-pin.out"
if run_pre_upgrade "$output"; then
    fail "a stale frontend tag with a stale configured pin must fail"
fi
assert_contains "$output" "Candidate frontend image does not match the requested release: expected=2.4.1 for service: frontend"
assert_not_contains "$output" "pin="
assert_contains "$output" "images=fail"
assert_no_pull
reset_candidate_refs

# A stale digest backed by a stale project alias still fails: the digest and
# alias agree, but neither carries requested-release evidence.
NUKELAB_IMAGE_TAG="rehearsal-demo-previous"
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend@sha256:$(printf 'c%.0s' {1..64})"
IMAGE_IDS["$REF_FRONTEND"]="sha256:frontend-stale"
IMAGE_IDS["ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-demo-previous"]="sha256:frontend-stale"
: > "$ENGINE_LOG"
output="$WORK/stale-frontend-digest-stale-alias.out"
if run_pre_upgrade "$output"; then
    fail "a stale frontend digest backed by a stale alias must fail"
fi
assert_contains "$output" "Candidate frontend image does not match the requested release: expected=2.4.1 for service: frontend"
assert_contains "$output" "images=fail"
assert_no_pull
clear_image_maps
reset_candidate_refs

# The requested release artifact itself is missing locally: fail without a pull.
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"
MISSING_IMAGE_REF="$REF_FRONTEND"
: > "$ENGINE_LOG"
output="$WORK/missing-requested-frontend.out"
if run_pre_upgrade "$output"; then
    fail "a missing requested frontend artifact must fail"
fi
assert_contains "$output" "Candidate image is missing locally for service: frontend"
assert_contains "$output" "images=fail"
assert_no_pull
MISSING_IMAGE_REF=""
NUKELAB_IMAGE_TAG="2.4.1"
reset_candidate_refs

# The effective expected-version tag is release evidence.
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"
output="$WORK/matching-frontend-tag.out"
run_pre_upgrade "$output" || fail "the matching frontend release tag must pass"
assert_contains "$output" "images=pass"
assert_contains "$output" "Candidate frontend image matches the requested release: 2.4.1 (verified by local tag)"

# A locally retagged image still carries release evidence for the old release.
IMAGE_LABELS["sha256:${REF_FRONTEND}"]="2.4.0"
: > "$ENGINE_LOG"
output="$WORK/frontend-conflicting-label.out"
if run_pre_upgrade "$output"; then
    fail "an expected-version tag must not overrule a conflicting OCI label"
fi
assert_contains "$output" "Candidate frontend image does not match the requested release: expected=2.4.1 for service: frontend"
assert_contains "$output" "images=fail"
assert_no_pull
clear_image_maps
reset_candidate_refs

# A stale backend digest override fails through its baked version.
REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend@sha256:$(printf 'd%.0s' {1..64})"
REF_WORKER="$REF_BACKEND"
REF_BEAT="$REF_BACKEND"
IMAGE_IDS["$REF_BACKEND"]="sha256:backend-stale"
IMAGE_APP_VERSIONS["sha256:backend-stale"]="2.4.0"
output="$WORK/stale-backend-digest.out"
if run_pre_upgrade "$output"; then
    fail "a stale backend digest override must fail"
fi
assert_contains "$output" "Candidate backend image release version does not match the requested release: expected=2.4.1 observed=2.4.0 for service: backend"
assert_contains "$output" "images=fail"
clear_image_maps
reset_candidate_refs

# Digest-pinned backend and frontend references that resolve to the release
# artifacts pass. The digest image itself carries no tags; the local
# expected-version tag proves the frontend release association.
REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend@sha256:$(printf 'a%.0s' {1..64})"
REF_WORKER="$REF_BACKEND"
REF_BEAT="$REF_BACKEND"
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend@sha256:$(printf 'b%.0s' {1..64})"
IMAGE_IDS["$REF_BACKEND"]="sha256:backend-release"
IMAGE_IDS["ghcr.io/nukehub-dev/nukelab-backend:2.4.1"]="sha256:backend-release"
IMAGE_APP_VERSIONS["sha256:backend-release"]="2.4.1"
IMAGE_IDS["$REF_FRONTEND"]="sha256:frontend-release"
IMAGE_IDS["ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"]="sha256:frontend-release"
output="$WORK/digest-pins.out"
run_pre_upgrade "$output" || fail "equivalent digest pins must pass"
assert_contains "$output" "images=pass"
assert_contains "$output" "Candidate backend image baked release version matches the requested release: 2.4.1"
assert_contains "$output" "Candidate frontend image matches the requested release: 2.4.1 (verified by local tag)"
IMAGE_LABELS["sha256:frontend-release"]="2.4.0"
: > "$ENGINE_LOG"
output="$WORK/digest-frontend-conflicting-label.out"
if run_pre_upgrade "$output"; then
    fail "a digest matching the local release tag must not overrule a conflicting OCI label"
fi
assert_contains "$output" "images=fail"
assert_no_pull
clear_image_maps
reset_candidate_refs

# The strict rehearsal retags candidate images with a project-scoped alias and
# builds the candidate frontend with the expected OCI version label.
NUKELAB_IMAGE_TAG="rehearsal-demo-candidate"
REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend:rehearsal-demo-candidate"
REF_WORKER="$REF_BACKEND"
REF_BEAT="$REF_BACKEND"
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-demo-candidate"
IMAGE_LABELS["sha256:${REF_FRONTEND}"]="2.4.1"
output="$WORK/rehearsal-alias-label.out"
run_pre_upgrade "$output" || fail "a rehearsal alias carrying the release label must pass"
assert_contains "$output" "images=pass"
assert_contains "$output" "Candidate frontend image matches the requested release: 2.4.1 (verified by local label)"

# A rehearsal alias whose image has the expected-version local tag also passes.
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-tagged-candidate"
IMAGE_IDS["$REF_FRONTEND"]="sha256:frontend-rehearsal"
IMAGE_IDS["ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"]="sha256:frontend-rehearsal"
output="$WORK/rehearsal-alias-tag.out"
run_pre_upgrade "$output" || fail "a rehearsal alias tied to the expected-version tag must pass"
assert_contains "$output" "images=pass"
assert_contains "$output" "Candidate frontend image matches the requested release: 2.4.1 (verified by local tag)"

# A rehearsal alias without either form of release evidence fails; the
# configured alias alone is not proof.
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-other-candidate"
: > "$ENGINE_LOG"
output="$WORK/rehearsal-alias-unverified.out"
if run_pre_upgrade "$output"; then
    fail "a rehearsal alias without release evidence must fail"
fi
assert_contains "$output" "Candidate frontend image does not match the requested release: expected=2.4.1 for service: frontend"
assert_contains "$output" "images=fail"
assert_no_pull
clear_image_maps
reset_candidate_refs
NUKELAB_IMAGE_TAG="2.4.1"

# A mutable tag is never accepted as a candidate.
REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend:latest"
REF_WORKER="$REF_BACKEND"
REF_BEAT="$REF_BACKEND"
output="$WORK/unpinned-image.out"
if run_pre_upgrade "$output"; then
    fail "an unpinned candidate image must fail"
fi
assert_contains "$output" "Candidate image reference is not pinned for service: backend"
assert_contains "$output" "images=fail"
reset_candidate_refs

# ─── Case 5: enabled maintenance is a warning but still passes ─────────────

MAINTENANCE_STATE="true"
output="$WORK/maintenance.out"
run_pre_upgrade "$output" || fail "enabled maintenance must be a warning, not a failure"
assert_contains "$output" "Maintenance mode is enabled in system_settings"
assert_contains "$output" "maintenance=enabled"
assert_contains "$output" "Pre-upgrade preflight passed with 1 warning(s)"
MAINTENANCE_STATE="false"

# ─── Case 6: effective proxy configuration ─────────────────────────────────

# The site overlay mounts a different directory and command. It passes even
# though a checkout-style configuration with the marker would be rejected.
TRAEFIK_CONFIG_CONTAINER="/etc/traefik/site/traefik.yml"
TRAEFIK_STATIC_SOURCE="$WORK/site-ok"
TRAEFIK_STATIC_TARGET="/etc/traefik/site"
TRAEFIK_DYNAMIC_SOURCE=""
TRAEFIK_EXTRA_MOUNTS=("$WORK/checkout-incompatible/traefik.yml|/etc/traefik/checkout/traefik.yml")
: > "$ENGINE_LOG"
output="$WORK/proxy-site-ok.out"
run_pre_upgrade "$output" || fail "a compatible site proxy override must pass"
assert_contains "$output" "proxy=pass"
assert_contains "$ENGINE_LOG" "-v ${WORK}/site-ok/traefik.yml:/etc/traefik/site/traefik.yml:ro"
assert_contains "$ENGINE_LOG" "-v ${WORK}/site-ok/dynamic.yml:/etc/traefik/site/dynamic.yml:ro"
assert_not_contains "$ENGINE_LOG" "checkout-incompatible"
assert_not_contains "$output" "$WORK"
assert_no_pull

# The inverse: the checkout config is compatible but the site override is not.
TRAEFIK_STATIC_SOURCE="$WORK/site-bad"
TRAEFIK_EXTRA_MOUNTS=("$ROOT/infrastructure/traefik/traefik.yml|/etc/traefik/checkout/traefik.yml")
: > "$ENGINE_LOG"
output="$WORK/proxy-site-bad.out"
if run_pre_upgrade "$output"; then
    fail "a rejected site proxy override must fail"
fi
assert_contains "$output" "Effective Traefik configuration is rejected by the selected local proxy image for service: traefik"
assert_contains "$output" "proxy=fail"
assert_not_contains "$ENGINE_LOG" "infrastructure/traefik/traefik.yml:/etc/traefik/checkout/traefik.yml"
assert_not_contains "$output" "$WORK"

# A configuration path that resolves outside the mounted files fails.
TRAEFIK_CONFIG_CONTAINER="/etc/traefik/site/missing.yml"
TRAEFIK_STATIC_SOURCE="$WORK/site-ok"
TRAEFIK_EXTRA_MOUNTS=()
output="$WORK/proxy-missing.out"
if run_pre_upgrade "$output"; then
    fail "a missing effective proxy configuration must fail"
fi
assert_contains "$output" "Effective proxy static configuration is missing or unreadable for service: traefik"
assert_contains "$output" "proxy=fail"

# A configured dynamic file that is absent fails before the probe.
write_proxy_fixture "$WORK/site-missing-dynamic" "" filename "/etc/traefik/site/absent.yml"
TRAEFIK_CONFIG_CONTAINER="/etc/traefik/site/traefik.yml"
TRAEFIK_STATIC_SOURCE="$WORK/site-missing-dynamic"
output="$WORK/proxy-missing-dynamic.out"
if run_pre_upgrade "$output"; then
    fail "a missing dynamic proxy configuration file must fail"
fi
assert_contains "$output" "Effective proxy dynamic configuration file is missing or unreadable for service: traefik"
assert_contains "$output" "proxy=fail"

# A configured dynamic directory that is absent also fails.
write_proxy_fixture "$WORK/site-missing-dynamic-dir" "" directory "/etc/traefik/site/absent-dir"
TRAEFIK_STATIC_SOURCE="$WORK/site-missing-dynamic-dir"
output="$WORK/proxy-missing-dynamic-dir.out"
if run_pre_upgrade "$output"; then
    fail "a missing dynamic proxy configuration directory must fail"
fi
assert_contains "$output" "Effective proxy dynamic configuration directory is missing or unreadable for service: traefik"
assert_contains "$output" "proxy=fail"

# A static configuration path that is not a readable file fails.
TRAEFIK_CONFIG_CONTAINER="/etc/traefik/site/traefik.yml"
mkdir -p "$WORK/site-unreadable/traefik.yml"
TRAEFIK_STATIC_SOURCE="$WORK/site-unreadable"
output="$WORK/proxy-unreadable.out"
if run_pre_upgrade "$output"; then
    fail "an unreadable effective proxy configuration must fail"
fi
assert_contains "$output" "Effective proxy static configuration is missing or unreadable for service: traefik"
assert_contains "$output" "proxy=fail"

# A configuration rejected by the exact selected image fails.
TRAEFIK_CONFIG_CONTAINER="/etc/traefik/site/traefik.yml"
TRAEFIK_STATIC_SOURCE="$WORK/site-rejected"
output="$WORK/proxy-rejected.out"
if run_pre_upgrade "$output"; then
    fail "a genuinely rejected proxy configuration must fail"
fi
assert_contains "$output" "Effective Traefik configuration is rejected by the selected local proxy image for service: traefik"
assert_contains "$output" "proxy=fail"

# A dynamic file-provider parse error fails even though the process keeps
# running (the provider logs the error after startup).
PROXY_FILE_ERROR=true
TRAEFIK_STATIC_SOURCE="$WORK/site-ok"
output="$WORK/proxy-dynamic-rejected.out"
if run_pre_upgrade "$output"; then
    fail "a dynamic file-provider parse error must fail"
fi
assert_contains "$output" "Effective Traefik configuration is rejected by the selected local proxy image for service: traefik"
assert_contains "$output" "proxy=fail"
PROXY_FILE_ERROR=false

# A missing selected proxy image fails before any probe and never pulls.
reset_traefik_mounts
MISSING_IMAGE_REF="$REF_TRAEFIK"
: > "$ENGINE_LOG"
output="$WORK/proxy-image-missing.out"
if run_pre_upgrade "$output"; then
    fail "a missing selected proxy image must fail"
fi
assert_contains "$output" "Candidate proxy image is missing locally for service: traefik"
assert_contains "$output" "proxy=fail"
assert_not_contains "$ENGINE_LOG" " traefik "
assert_no_pull
MISSING_IMAGE_REF=""

# ─── Case 7: effective image provenance and overlay mismatch details ───────

reset_candidate_refs
clear_image_maps
REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend@sha256:$(printf 'a%.0s' {1..64})"
REF_WORKER="$REF_BACKEND"
REF_BEAT="$REF_BACKEND"
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend@sha256:$(printf 'b%.0s' {1..64})"
IMAGE_IDS["$REF_BACKEND"]="sha256:backend-overlay"
IMAGE_APP_VERSIONS["sha256:backend-overlay"]="2.4.1"
IMAGE_IDS["$REF_FRONTEND"]="sha256:frontend-overlay"
IMAGE_LABELS["sha256:frontend-overlay"]="2.4.1"
DIGEST_OVERLAY="$WORK/site-images.yml"
cat > "$DIGEST_OVERLAY" << EOF
services:
  backend:
    image: ${REF_BACKEND}
  celery-worker:
    image: ${REF_BACKEND}
  celery-beat:
    image: ${REF_BACKEND}
  frontend:
    image: ${REF_FRONTEND}
EOF
COMPOSE_ARGS=(-f "$ROOT/compose.yml")
COMPOSE_OVERLAYS="$DIGEST_OVERLAY"
output="$WORK/digest-overlay-provenance.out"
run_pre_upgrade "$output" || fail "a matching digest-pinned site overlay must pass"
assert_contains "$output" "Service backend effective image: ${REF_BACKEND} (source: ${DIGEST_OVERLAY})"
assert_contains "$output" "Service frontend effective image: ${REF_FRONTEND} (source: ${DIGEST_OVERLAY})"
assert_contains "$output" "images=pass"
assert_no_pull
unset COMPOSE_OVERLAYS
COMPOSE_ARGS=(-f "$ROOT/compose.yml" -f "$DIGEST_OVERLAY")

IMAGE_APP_VERSIONS["sha256:backend-overlay"]="2.4.0"
IMAGE_LABELS["sha256:frontend-overlay"]="2.4.0"
output="$WORK/digest-overlay-mismatch.out"
if run_pre_upgrade "$output"; then
    fail "a stale digest-pinned site overlay must fail"
fi
assert_contains "$output" "Candidate backend image release version does not match the requested release: expected=2.4.1 observed=2.4.0 for service: backend"
assert_contains "$output" "effective_ref=${REF_BACKEND} source=${DIGEST_OVERLAY}"
assert_contains "$output" "Candidate frontend image does not match the requested release: expected=2.4.1 for service: frontend"
assert_contains "$output" "observed_label=2.4.0 effective_ref=${REF_FRONTEND} source=${DIGEST_OVERLAY}"
assert_contains "$output" "images=fail"
assert_no_pull
clear_image_maps
reset_candidate_refs
COMPOSE_ARGS=(-f "$ROOT/compose.yml")

# ─── Case 8: legacy worker-session overlay advisory ────────────────────────

WORKER_SESSION_OVERLAY="$WORK/.nukelab-worker-session-2.4.0.yml"
cat > "$WORKER_SESSION_OVERLAY" << 'EOF'
services:
  celery-worker:
    environment:
      SESSION_SECRET: "${SESSION_SECRET}"
  celery-beat:
    environment:
      SESSION_SECRET: "${SESSION_SECRET}"
EOF
COMPOSE_ARGS=(-f "$ROOT/compose.yml" -f "$WORKER_SESSION_OVERLAY")
output="$WORK/worker-session-advisory.out"
run_pre_upgrade "$output" || fail "a legacy worker-session overlay must remain an advisory warning"
assert_contains "$output" "Legacy worker-session overlay detected: ${WORKER_SESSION_OVERLAY}"
assert_contains "$output" "remove it manually after worker heartbeat and Beat verification"
assert_contains "$output" "Pre-upgrade preflight passed with 1 warning(s)"
assert_contains "$output" "images=pass"
COMPOSE_ARGS=(-f "$ROOT/compose.yml")

echo "test_doctor_pre_upgrade.sh: all assertions passed"
