#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause
#
# Hermetic regressions for the shipped upgrade controller
# (scripts/manage.d/upgrade.sh). Compose, engine, nukelabctl subprocess and
# maintenance calls are bash stubs; no daemon, network, or running stack is
# required.

# shellcheck disable=SC2034
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-upgrade-ctl.XXXXXX")"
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

assert_order() {
    local file="$1"
    shift
    local prev=0 line needle
    for needle in "$@"; do
        line=$(grep -nF -- "$needle" "$file" | head -n 1 | cut -d: -f1 || true)
        [ -n "$line" ] || fail "expected output to contain: ${needle}"
        [ "$line" -gt "$prev" ] || fail "expected '${needle}' after line ${prev} in ${file}"
        prev="$line"
    done
}

# ─── Minimal command contract + fixtures ───────────────────────────────────

REPO="$WORK/repo"
mkdir -p "$REPO" "$WORK/home"
cat > "$REPO/.env" << 'EOF'
APP_ENV=production
NUKELAB_VERSION=2.4.1
NUKELAB_IMAGE_TAG=2.4.1
JWT_SECRET=super-secret-sentinel-value
DATABASE_USER=nukelab
DATABASE_NAME=nukelab
AUTO_CREATE_TABLES=true
EOF

BOLD=""
RESET=""
CYAN=""
DIR="$REPO"
COMPOSE="testcompose"
CONTAINER_ENGINE="testengine"
COMPOSE_ARGS=(-f "$ROOT/compose.yml")
TARGET="all"
EXTRA_ARGS=()
DATABASE_USER="nukelab"
DATABASE_NAME="nukelab"
NUKELAB_VERSION="2.4.1"
NUKELAB_IMAGE_TAG="2.4.1"

step() { :; }
log() { :; }
info() { printf 'INFO: %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
err() { printf 'ERR: %s\n' "$*" >&2; }
log_info() { :; }
log_warn() { printf 'WARN: %s\n' "$*" >&2; }
log_error() { printf 'ERR: %s\n' "$*" >&2; }
log_ok() { printf 'OK: %s\n' "$*"; }
ok() { printf 'OK: %s\n' "$*"; }
die() {
    printf 'DIE: %s\n' "$*" >&2
    exit 1
}
_nukelab_resolve_home() { printf '%s\n' "$WORK/home"; }
_nukelab_version() { echo "v2.4.1"; }
sleep() { :; }

COMPOSE_LOG="$WORK/compose.log"
CTL_LOG="$WORK/ctl.log"
ENGINE_LOG="$WORK/engine.log"
MAINT_LOG="$WORK/maint.log"
RUNNING_FILE="$WORK/running.txt"
MISSING_IMAGE_REF=""
CURRENT_REV="rev-shared-1"
MAINT_VALUE="false"
PG_CID="cid-postgres-1"
DOCTOR_PRE_RC=0
DOCTOR_PRE_BUSY=false
DOCTOR_POST_RC=0

_pg_dump_backup() {
    mkdir -p "$(dirname "$1")"
    printf 'checkpoint-dump\n' > "$1"
}
_nukelab_maintenance_persist() {
    printf 'persist:%s\n' "${1:-}" >> "$MAINT_LOG"
    MAINT_VALUE="true"
}
_nukelab_maintenance_clear() {
    printf 'clear\n' >> "$MAINT_LOG"
    MAINT_VALUE="false"
}

cid_for_svc() {
    case "$1" in
        postgres) echo "${PG_CID:-cid-postgres-1}" ;;
        redis) echo "cid-redis-1" ;;
        pgbouncer) echo "cid-pgbouncer-1" ;;
        *) echo "cid-$1-1" ;;
    esac
}

_overlay_service_images() {
    local file="$1"
    awk '
        function trim(value) {
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            if (value ~ /^".*"$/ || value ~ /^\x27.*\x27$/) {
                value = substr(value, 2, length(value) - 2)
            }
            return value
        }
        /^services:[[:space:]]*(#.*)?$/ { in_services = 1; next }
        in_services && /^[^[:space:]#]/ { exit }
        in_services && /^[[:space:]]*#/ { next }
        in_services && /^[[:space:]]*$/ { next }
        in_services {
            match($0, /^[[:space:]]*/)
            ind = RLENGTH
            rest = substr($0, ind + 1)
            if (!service_indent_set) {
                service_indent = ind
                service_indent_set = 1
            }
            if (ind == service_indent && rest ~ /^[A-Za-z0-9_.-]+:/) {
                current = rest
                sub(/:.*/, "", current)
                prop_indent = -1
                next
            }
            if (current != "") {
                if (ind <= service_indent) {
                    current = ""
                    next
                }
                if (rest ~ /^image:[[:space:]]*/) {
                    if (prop_indent == -1 || ind == prop_indent) {
                        value = rest
                        sub(/^image:[[:space:]]*/, "", value)
                        sub(/[[:space:]]+#.*$/, "", value)
                        value = trim(value)
                        if (value != "") {
                            print current "|" value
                            current = ""
                        }
                    }
                }
                if (prop_indent == -1 && rest != "") {
                    prop_indent = ind
                }
            }
        }
    ' "$file"
}

render_config() {
    local tag="${NUKELAB_IMAGE_TAG:-2.4.1}"
    local backend_image="ghcr.io/nukehub-dev/nukelab-backend:${tag}"
    local frontend_image="ghcr.io/nukehub-dev/nukelab-frontend:${tag}"
    local i file svc img
    for ((i = 0; i < ${#COMPOSE_ARGS[@]}; i++)); do
        if [ "${COMPOSE_ARGS[$i]}" = "-f" ]; then
            file="${COMPOSE_ARGS[$((i + 1))]}"
            i=$((i + 1))
        else
            continue
        fi
        [ "$file" = "$ROOT/compose.yml" ] && continue
        [ -f "$file" ] || continue
        while IFS='|' read -r svc img; do
            case "$svc" in
                backend) backend_image="$img" ;;
                frontend) frontend_image="$img" ;;
                celery-worker) worker_image="$img" ;;
                celery-beat) beat_image="$img" ;;
            esac
        done < <(_overlay_service_images "$file")
    done
    local worker_image="${worker_image:-$backend_image}"
    local beat_image="${beat_image:-$backend_image}"
    cat << EOF
name: nukelab
services:
  backend:
    image: ${backend_image}
    environment:
      AUTO_CREATE_TABLES: "false"
  frontend:
    image: ${frontend_image}
  celery-worker:
    image: ${worker_image}
  celery-beat:
    image: ${beat_image}
  postgres:
    image: docker.io/library/postgres:17
  redis:
    image: docker.io/library/redis:7
  traefik:
    image: docker.io/library/traefik:v3
  pgbouncer:
    image: docker.io/library/pgbouncer:1
EOF
}

_service_words_after() {
    # Echo known service names appearing after the given subcommand word.
    local marker="$1"
    shift
    local seen=false skip=false word
    for word in "$@"; do
        if [ "$word" = "$marker" ]; then
            seen=true
            continue
        fi
        $seen || continue
        if $skip; then
            skip=false
            continue
        fi
        if [ "$word" = "-t" ]; then
            skip=true
            continue
        fi
        case "$word" in
            postgres | redis | backend | frontend | celery-worker | celery-beat | traefik | pgbouncer)
                printf '%s\n' "$word"
                ;;
        esac
    done
}

testcompose() {
    printf 'compose:%s\n' "$*" >> "$COMPOSE_LOG"
    case " $* " in
        *" auto-create-probe "*)
            printf 'auto=%s\n' "${AUTO_CREATE_TABLES:-unset}" >> "$COMPOSE_LOG"
            ;;
    esac
    if printf '%s\n' "$*" | grep -q 'up -d.*backend'; then
        printf 'AUTO_CREATE_TABLES=%s\n' "${AUTO_CREATE_TABLES:-unset}" >> "$COMPOSE_LOG"
    fi
    case " $* " in
        *" ps --status running --services "*)
            cat "$RUNNING_FILE"
            ;;
        *" config --services "*)
            printf 'postgres\nredis\nbackend\ncelery-worker\ncelery-beat\nfrontend\ntraefik\npgbouncer\n'
            ;;
        *" config --quiet "*)
            return 0
            ;;
        *" config "*)
            render_config
            ;;
        *" stop "*)
            local svc tmp
            while IFS= read -r svc; do
                [ -n "$svc" ] || continue
                tmp="$RUNNING_FILE.tmp"
                grep -vxF "$svc" "$RUNNING_FILE" > "$tmp" || true
                mv "$tmp" "$RUNNING_FILE"
            done < <(_service_words_after stop "$@")
            ;;
        *" up "*)
            local svc
            while IFS= read -r svc; do
                [ -n "$svc" ] || continue
                grep -qxF "$svc" "$RUNNING_FILE" || printf '%s\n' "$svc" >> "$RUNNING_FILE"
            done < <(_service_words_after up "$@")
            ;;
        *" ps -q "*)
            local last="${!#}"
            cid_for_svc "$last"
            ;;
        *" CREATE DATABASE "* | *" DROP DATABASE "*)
            return 0
            ;;
        *"worker_heartbeats"*)
            echo "1"
            ;;
        *"version_num"*)
            echo "$CURRENT_REV"
            ;;
        *"maintenance_mode"*)
            echo "$MAINT_VALUE"
            ;;
        *" psql "*)
            if printf '%s\n' "$*" | grep -q -- '-f -'; then
                cat > /dev/null
            fi
            return 0
            ;;
        *) return 0 ;;
    esac
    return 0
}

RUNNING_BACKEND_REF="ghcr.io/nukehub-dev/nukelab-backend:2.4.1"
RUNNING_FRONTEND_REF="ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"
RUNNING_WORKER_REF="$RUNNING_BACKEND_REF"
RUNNING_BEAT_REF="$RUNNING_BACKEND_REF"
RUNNING_BACKEND_APP_VERSION="2.4.1"

test_image_id_for_ref() {
    printf 'sha256:img-%s\n' "$(printf '%s' "$1" | tr -c 'a-zA-Z0-9' '-')"
}

_running_ref_for_service() {
    case "$1" in
        backend) printf '%s\n' "$RUNNING_BACKEND_REF" ;;
        frontend) printf '%s\n' "$RUNNING_FRONTEND_REF" ;;
        celery-worker) printf '%s\n' "$RUNNING_WORKER_REF" ;;
        celery-beat) printf '%s\n' "$RUNNING_BEAT_REF" ;;
        *) printf 'ref-%s\n' "$1" ;;
    esac
}

testengine() {
    printf 'engine:%s\n' "$*" >> "$ENGINE_LOG"
    case "${1:-}" in
        image)
            [ "${2:-}" = "inspect" ] || return 1
            shift 2
            local ref="" format=""
            while [ $# -gt 0 ]; do
                case "$1" in
                    --format)
                        format="${2:-}"
                        shift 2
                        ;;
                    --format=*)
                        format="${1#*=}"
                        shift
                        ;;
                    *)
                        [ -n "$ref" ] || ref="$1"
                        shift
                        ;;
                esac
            done
            [ -n "$ref" ] || return 1
            if [ -n "$MISSING_IMAGE_REF" ] && [ "$ref" = "$MISSING_IMAGE_REF" ]; then
                return 1
            fi
            case "$format" in
                *Config.Env*)
                    printf 'APP_VERSION=%s\n' "$RUNNING_BACKEND_APP_VERSION"
                    ;;
                *RepoDigests*)
                    ;;
                *Id* | "")
                    test_image_id_for_ref "$ref"
                    ;;
                *)
                    test_image_id_for_ref "$ref"
                    ;;
            esac
            ;;
        inspect)
            local cid="${2:-}" fmt="" arg
            shift 2
            while [ $# -gt 0 ]; do
                case "$1" in
                    --format)
                        fmt="${2:-}"
                        shift 2
                        ;;
                    --format=*)
                        fmt="${1#*=}"
                        shift
                        ;;
                    *) shift ;;
                esac
            done
            case "$fmt" in
                *StartedAt*) echo "2026-01-01T00:00:00Z" ;;
                *State.Health*) echo "healthy" ;;
                *'Config.Image'* | *'.Image'*)
                    local svc="${cid#cid-}"
                    svc="${svc%-1}"
                    local ref
                    ref="$(_running_ref_for_service "$svc")"
                    printf '%s|%s\n' "$(test_image_id_for_ref "$ref")" "$ref"
                    ;;
                *Config.Env*)
                    printf 'APP_VERSION=%s\n' "$RUNNING_BACKEND_APP_VERSION"
                    ;;
                *) echo "$cid" ;;
            esac
            ;;
        *) return 0 ;;
    esac
}

# shellcheck source=../manage.d/upgrade.sh
source "$ROOT/scripts/manage.d/upgrade.sh"

_upgrade_timeout_cmd() {
    shift
    "$@"
}

_upgrade_ctl() {
    local seconds="$1"
    shift
    printf 'ctl:%s\n' "$*" >> "$CTL_LOG"
    case " $* " in
        *" doctor --pre-upgrade "*)
            if $DOCTOR_PRE_BUSY; then
                printf 'Pre-upgrade probe summary: live_work=busy\n'
                return 1
            fi
            printf 'Pre-upgrade probe summary: live_work=pass\n'
            return "$DOCTOR_PRE_RC"
            ;;
        *" doctor --post-upgrade "*)
            return "$DOCTOR_POST_RC"
            ;;
        *" update "*)
            return 0
            ;;
        *" db-migrate --no-backup "*)
            return 0
            ;;
        *) return 0 ;;
    esac
}

# Stub only the engine identity probe (the stub container IDs are not
# 64-char hex); the heartbeat wait loop itself runs for real against the
# stubbed Compose count query above.
_upgrade_worker_identity() {
    printf 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa|2026-01-01T00:00:00Z\n'
}

reset_case() {
    : > "$COMPOSE_LOG"
    : > "$CTL_LOG"
    : > "$ENGINE_LOG"
    : > "$MAINT_LOG"
    printf 'postgres\nredis\npgbouncer\nbackend\ncelery-worker\ncelery-beat\nfrontend\ntraefik\n' > "$RUNNING_FILE"
    MAINT_VALUE="false"
    CURRENT_REV="rev-shared-1"
    PG_CID="cid-postgres-1"
    DOCTOR_PRE_RC=0
    DOCTOR_PRE_BUSY=false
    DOCTOR_POST_RC=0
    COMPOSE_ARGS=(-f "$ROOT/compose.yml")
    unset COMPOSE_OVERLAYS
    RUNNING_BACKEND_REF="ghcr.io/nukehub-dev/nukelab-backend:2.4.1"
    RUNNING_FRONTEND_REF="ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"
    RUNNING_WORKER_REF="$RUNNING_BACKEND_REF"
    RUNNING_BEAT_REF="$RUNNING_BACKEND_REF"
    RUNNING_BACKEND_APP_VERSION="2.4.1"
    unset AUTO_CREATE_TABLES
}

# ─── Case 1: dry-run prints the plan and mutates nothing ───────────────────

reset_case
dry_record="$WORK/records-dry/record1"
dry_out="$WORK/dry-run.out"
(
    TARGET="all"
    EXTRA_ARGS=(--dry-run --record-dir "$dry_record" --target-version 2.5.0 --previous-version 2.4.1)
    parse_upgrade_args
    cmd_upgrade
) > "$dry_out" 2>&1 || {
    cat "$dry_out" >&2
    fail "dry-run must succeed when preflight+stage verification pass"
}
for phase in preflight stage drain barrier checkpoint migrate readiness open; do
    assert_contains "$dry_out" "$phase"
done
assert_contains "$CTL_LOG" "doctor --pre-upgrade --expected-version 2.5.0"
assert_not_contains "$CTL_LOG" "update --skip-port-check"
assert_not_contains "$CTL_LOG" "db-migrate"
assert_not_contains "$COMPOSE_LOG" " stop "
assert_not_contains "$COMPOSE_LOG" " up "
[ ! -e "$dry_record" ] || fail "dry-run must not create a record directory"
assert_contains "$REPO/.env" "NUKELAB_VERSION=2.4.1"

# ─── Case 2: full forward foreground sequencing ────────────────────────────

reset_case
REC1="$WORK/records-fwd/record1"
fwd_out="$WORK/forward.out"
(
    TARGET="all"
    EXTRA_ARGS=(--foreground --record-dir "$REC1" --target-version 2.5.0 --previous-version 2.4.1 --drain-timeout 5 --drain-poll 0)
    parse_upgrade_args
    cmd_upgrade
) > "$fwd_out" 2>&1 || {
    cat "$fwd_out" >&2
    fail "forward upgrade run must succeed with stubbed dependencies"
}
assert_contains "$fwd_out" "Upgrade complete"
assert_order "$CTL_LOG" \
    "doctor --pre-upgrade --expected-version 2.5.0" \
    "update --skip-port-check" \
    "db-migrate --no-backup" \
    "doctor --post-upgrade --allow-maintenance --expected-version 2.5.0" \
    "doctor --post-upgrade --expected-version 2.5.0"
assert_order "$COMPOSE_LOG" \
    "stop -t 30 traefik" \
    "stop -t 60 backend" \
    "up -d --wait --wait-timeout 180" \
    "force-recreate frontend" \
    "force-recreate traefik"
assert_order "$MAINT_LOG" "persist:Deployment maintenance" "clear"
assert_contains "$COMPOSE_LOG" "AUTO_CREATE_TABLES=false"
cp "$REC1/state.env" "$WORK/forward-state.env"
assert_contains "$REC1/state.env" "PHASE=complete"
assert_contains "$REC1/state.env" "STATUS=complete"
assert_contains "$REC1/state.env" "TARGET_RELEASE=2.5.0"
assert_contains "$REC1/state.env" "PREVIOUS_RELEASE=2.4.1"
assert_contains "$REC1/state.env" "PREVIOUS_NUKELAB_VERSION=2.4.1"
assert_contains "$REC1/state.env" "PRE_REVISION=rev-shared-1"
assert_contains "$REC1/state.env" "POST_MIGRATE_REVISION=rev-shared-1"
assert_contains "$REC1/state.env" "MAINTENANCE_ORIGINAL=false"
assert_contains "$REC1/state.env" "DATA_POSTGRES_CONTAINER_ID=cid-postgres-1"
assert_contains "$REC1/state.env" "DATA_REDIS_CONTAINER_ID=cid-redis-1"
expected_sha=$(sha256sum "$REC1"/checkpoint-*.dump | awk '{print $1}')
assert_contains "$REC1/state.env" "CHECKPOINT_SHA256=${expected_sha}"
assert_contains "$REPO/.env" "NUKELAB_VERSION=2.5.0"
grep -qx postgres "$RUNNING_FILE" || fail "postgres must still be running after upgrade"
grep -qx redis "$RUNNING_FILE" || fail "redis must still be running after upgrade"
grep -qx traefik "$RUNNING_FILE" || fail "traefik must be running after open"

# ─── Case 3: record contains no secret values ──────────────────────────────

assert_not_contains "$REC1/state.env" "super-secret-sentinel-value"
assert_not_contains "$REC1/state.env" "JWT_SECRET"

# ─── Case 4: lock contention ───────────────────────────────────────────────

reset_case
sibling="$WORK/records-fwd/sibling-active"
mkdir -p "$sibling"
printf 'PHASE=preflight\nSTATUS=running\n' > "$sibling/state.env"
(
    _UPGRADE_RECORD_DIR="$sibling"
    _upgrade_acquire_lock "$sibling"
    while :; do
        command sleep 1
    done
) &
holder_pid=$!
lock_wait=0
while ! _upgrade_lock_held_at "$sibling/.upgrade.lock"; do
    lock_wait=$((lock_wait + 1))
    [ "$lock_wait" -lt 50 ] || fail "lock holder did not acquire the sibling lock"
    command sleep 0.1
done
lock_out="$WORK/lock.out"
if (
    TARGET="all"
    EXTRA_ARGS=(--foreground --record-dir "$WORK/records-fwd/record-new" --target-version 2.5.0 --previous-version 2.4.1)
    parse_upgrade_args
    cmd_upgrade
) > "$lock_out" 2>&1; then
    kill "$holder_pid" 2> /dev/null || true
    fail "fresh upgrade must refuse to start beside another active record"
fi
assert_contains "$lock_out" "another active upgrade record exists"
assert_contains "$lock_out" "$sibling"
kill "$holder_pid" 2> /dev/null || true
wait "$holder_pid" 2> /dev/null || true

# ─── Case 5: resume mismatch refusals, then a positive resume ──────────────

reset_case
RECM="$WORK/records-resume/recm"
mkdir -p "$RECM"
printf 'ckpt-data\n' > "$RECM/checkpoint-rev-shared-1-test.dump"
good_sha=$(sha256sum "$RECM/checkpoint-rev-shared-1-test.dump" | awk '{print $1}')
write_resume_state() {
    local sha="$1"
    cat > "$RECM/state.env" << EOF
PHASE=checkpoint
STATUS=running
MODE=forward
PREVIOUS_RELEASE=2.4.1
TARGET_RELEASE=2.5.0
PREVIOUS_NUKELAB_VERSION=2.4.1
PREVIOUS_NUKELAB_IMAGE_TAG=2.4.1
TARGET_NUKELAB_VERSION=2.5.0
TARGET_NUKELAB_IMAGE_TAG=2.5.0
PRE_REVISION=rev-shared-1
MAINTENANCE_ORIGINAL=false
CHECKPOINT_PATH=$RECM/checkpoint-rev-shared-1-test.dump
CHECKPOINT_SHA256=$sha
DATA_POSTGRES_CONTAINER_ID=cid-postgres-1
DATA_REDIS_CONTAINER_ID=cid-redis-1
DATA_PGBOUNCER_CONTAINER_ID=cid-pgbouncer-1
CREATED_UTC=20261214T000000Z
EOF
}

run_resume() {
    local out="$1"
    (
        TARGET="all"
        EXTRA_ARGS=(--resume --foreground --record-dir "$RECM")
        parse_upgrade_args
        cmd_upgrade
    ) > "$out" 2>&1
}

write_resume_state "deadbeefdeadbeef"
reset_case
printf 'postgres\nredis\npgbouncer\n' > "$RUNNING_FILE"
if run_resume "$WORK/resume-sha.out"; then
    fail "resume must refuse a checkpoint sha mismatch"
fi
assert_contains "$WORK/resume-sha.out" "CHECKPOINT_SHA256"
assert_not_contains "$CTL_LOG" "db-migrate"

write_resume_state "$good_sha"
CURRENT_REV="rev-other"
reset_case_current() { CURRENT_REV="rev-other"; }
reset_case
CURRENT_REV="rev-other"
printf 'postgres\nredis\npgbouncer\n' > "$RUNNING_FILE"
if run_resume "$WORK/resume-rev.out"; then
    fail "resume must refuse a revision mismatch"
fi
assert_contains "$WORK/resume-rev.out" "PRE_REVISION"

write_resume_state "$good_sha"
reset_case
PG_CID="cid-postgres-OTHER"
printf 'postgres\nredis\npgbouncer\n' > "$RUNNING_FILE"
if run_resume "$WORK/resume-pg.out"; then
    fail "resume must refuse a data-container ID mismatch"
fi
assert_contains "$WORK/resume-pg.out" "DATA_POSTGRES_CONTAINER_ID"

write_resume_state "$good_sha"
reset_case
printf 'postgres\nredis\npgbouncer\n' > "$RUNNING_FILE"
run_resume "$WORK/resume-ok.out" || {
    cat "$WORK/resume-ok.out" >&2
    fail "resume with agreeing record must complete the remaining phases"
}
assert_contains "$RECM/state.env" "PHASE=complete"
assert_order "$CTL_LOG" "db-migrate --no-backup" "doctor --post-upgrade --allow-maintenance --expected-version 2.5.0"

# ─── Case 6: image-only rollback from the completed record ─────────────────

reset_case
: > "$CTL_LOG"
: > "$MAINT_LOG"
rb_out="$WORK/rollback.out"
(
    TARGET="all"
    EXTRA_ARGS=(--rollback --foreground --record-dir "$REC1")
    parse_upgrade_args
    cmd_upgrade
) > "$rb_out" 2>&1 || {
    cat "$rb_out" >&2
    fail "rollback must succeed with stubbed dependencies"
}
assert_contains "$CTL_LOG" "doctor --pre-upgrade --expected-version 2.4.1"
assert_contains "$CTL_LOG" "doctor --post-upgrade --allow-maintenance --expected-version 2.4.1"
assert_contains "$CTL_LOG" "doctor --post-upgrade --expected-version 2.4.1"
assert_not_contains "$CTL_LOG" "db-migrate"
assert_contains "$REC1/state.env" "PHASE=rolled-back"
assert_contains "$REPO/.env" "NUKELAB_VERSION=2.4.1"
assert_contains "$REPO/.env" "NUKELAB_IMAGE_TAG=2.4.1"
assert_order "$MAINT_LOG" "persist" "clear"

# ─── Case 7: detached-launch shape ─────────────────────────────────────────

reset_case
grep -q 'setsid' "$ROOT/scripts/manage.d/upgrade.sh" || fail "detached launch must use setsid"
grep -qE '< +/dev/null' "$ROOT/scripts/manage.d/upgrade.sh" || fail "detached launch must detach stdin from /dev/null"
grep -q '_nukelab_resolve_home' "$ROOT/scripts/manage.d/upgrade.sh" || fail "detached launch must resolve HOME via _nukelab_resolve_home"
grep -q "trap '' HUP" "$ROOT/scripts/manage.d/upgrade.sh" || fail "worker must ignore SIGHUP"
SETSID_LOG="$WORK/setsid.log"
: > "$SETSID_LOG"
setsid() {
    printf '%s\n' "$*" >> "$SETSID_LOG"
}
REC_DET="$WORK/records-det/record1"
det_out="$WORK/detached.out"
(
    TARGET="all"
    export NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true
    EXTRA_ARGS=(--record-dir "$REC_DET" --target-version 2.5.0 --previous-version 2.4.1)
    parse_upgrade_args
    cmd_upgrade
) > "$det_out" 2>&1 || {
    cat "$det_out" >&2
    fail "detached launch must succeed with a stubbed setsid"
}
command sleep 0.3
assert_contains "$SETSID_LOG" "NUKELAB_UPGRADE_INTERNAL=1"
assert_contains "$SETSID_LOG" "NUKELAB_UPGRADE_RECORD_DIR=${REC_DET}"
assert_contains "$SETSID_LOG" "NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true"
assert_contains "$SETSID_LOG" "upgrade --internal --foreground"
assert_contains "$REC_DET/state.env" "PHASE=preflight"
[ ! -s "$CTL_LOG" ] || fail "stubbed setsid must not actually run the job"

# ─── Case 8: canonical lib maintenance helpers ─────────────────────────────

LIBRUN="$WORK/lib-run.sh"
cat > "$LIBRUN" << 'EOS'
set -euo pipefail
ROOT="$1"
WORK="$2"

DIR="$WORK"
COMPOSE="libcompose"
CONTAINER_ENGINE="libengine"
COMPOSE_ARGS=(-f "$ROOT/compose.yml")
DATABASE_USER="nukelab"
DATABASE_NAME="nukelab"
MAINT_STATE_FILE="$WORK/lib-maint-state"
LIB_LOG="$WORK/lib-compose.log"
printf 'false' > "$MAINT_STATE_FILE"
: > "$LIB_LOG"

libcompose() {
    printf '%s\n' "$*" >> "$LIB_LOG"
    case " $* " in
        *"NUKELAB_MAINTENANCE_ENABLED=true"*)
            printf 'true' > "$MAINT_STATE_FILE"
            ;;
        *"NUKELAB_MAINTENANCE_ENABLED=false"*)
            printf 'false' > "$MAINT_STATE_FILE"
            ;;
        *"maintenance_mode"*)
            cat "$MAINT_STATE_FILE"
            ;;
        *) return 0 ;;
    esac
    return 0
}

# shellcheck source=/dev/null
source "$ROOT/scripts/lib.sh"
_nukelab_timeout() {
    shift
    "$@"
}

_nukelab_maintenance_persist "Deployment maintenance"
[ "$(cat "$MAINT_STATE_FILE")" = "true" ] || { echo "persist did not store true" >&2; exit 11; }

_nukelab_maintenance_clear
[ "$(cat "$MAINT_STATE_FILE")" = "false" ] || { echo "clear did not store false" >&2; exit 12; }

grep -q 'save_maintenance' "$LIB_LOG" || { echo "snippet must call save_maintenance" >&2; exit 13; }
grep -q 'NUKELAB_MAINTENANCE_ENABLED=false' "$LIB_LOG" || { echo "clear must disable maintenance" >&2; exit 14; }
grep -q 'force-recreate backend' "$LIB_LOG" || { echo "clear must bounded-recreate backend" >&2; exit 15; }
grep -q 'healthy' "$LIB_LOG" || { echo "clear must wait for healthy backend" >&2; exit 16; }
EOS
bash "$LIBRUN" "$ROOT" "$WORK" || fail "lib maintenance helpers must persist, clear, recreate, and verify"

# ─── Case 9: stage-skip seam still verifies locally staged images ──────────

reset_case
REC_SKIP="$WORK/records-skip/record1"
skip_out="$WORK/skip-stage.out"
(
    TARGET="all"
    export NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true
    EXTRA_ARGS=(--foreground --record-dir "$REC_SKIP" --target-version 2.5.0 --previous-version 2.4.1 --drain-timeout 5 --drain-poll 0)
    parse_upgrade_args
    cmd_upgrade
) > "$skip_out" 2>&1 || {
    cat "$skip_out" >&2
    fail "forward with the stage-skip seam must succeed when images are staged locally"
}
assert_contains "$skip_out" "Skipping image pull/build"
assert_not_contains "$CTL_LOG" "update --skip-port-check"
assert_contains "$CTL_LOG" "db-migrate --no-backup"
assert_contains "$REC_SKIP/state.env" "PHASE=complete"

reset_case
REC_SKIP_MISSING="$WORK/records-skip-missing/record1"
MISSING_IMAGE_REF="ghcr.io/nukehub-dev/nukelab-backend:2.5.0"
skip_missing_out="$WORK/skip-stage-missing.out"
if (
    TARGET="all"
    export NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true
    EXTRA_ARGS=(--foreground --record-dir "$REC_SKIP_MISSING" --target-version 2.5.0 --previous-version 2.4.1 --drain-timeout 5 --drain-poll 0)
    parse_upgrade_args
    cmd_upgrade
) > "$skip_missing_out" 2>&1; then
    fail "stage-skip must still fail when a pinned candidate image is missing locally"
fi
assert_contains "$skip_missing_out" "pinned candidate image(s) are missing locally"
assert_not_contains "$CTL_LOG" "db-migrate"
MISSING_IMAGE_REF=""

# ─── Case 9b: digest overlay prepare capture, resume, and rollback restore ──

reset_case
OLD_BACKEND="ghcr.io/nukehub-dev/nukelab-backend@sha256:$(printf 'a%.0s' {1..64})"
OLD_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend@sha256:$(printf 'b%.0s' {1..64})"
NEW_BACKEND="ghcr.io/nukehub-dev/nukelab-backend@sha256:$(printf 'c%.0s' {1..64})"
NEW_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend@sha256:$(printf 'd%.0s' {1..64})"
SITE_OVERLAY="$WORK/site-images.yml"
cat > "$SITE_OVERLAY" << EOF
services:
  backend:
    image: ${OLD_BACKEND}
  celery-worker:
    image: ${OLD_BACKEND}
  celery-beat:
    image: ${OLD_BACKEND}
  frontend:
    image: ${OLD_FRONTEND}
EOF
cat > "$REPO/.env" << 'EOF'
APP_ENV=production
NUKELAB_VERSION=2.5.0
NUKELAB_IMAGE_TAG=2.5.0
JWT_SECRET=super-secret-sentinel-value
DATABASE_USER=nukelab
DATABASE_NAME=nukelab
AUTO_CREATE_TABLES=true
EOF
COMPOSE_ARGS=(-f "$ROOT/compose.yml" -f "$SITE_OVERLAY")
export COMPOSE_OVERLAYS="$SITE_OVERLAY"
RUNNING_BACKEND_REF="$OLD_BACKEND"
RUNNING_FRONTEND_REF="$OLD_FRONTEND"
RUNNING_WORKER_REF="$OLD_BACKEND"
RUNNING_BEAT_REF="$OLD_BACKEND"
RUNNING_BACKEND_APP_VERSION="2.4.1"
CURRENT_REV="rev-shared-1"
PREP_REC="$WORK/records-prep/record1"
prep_out="$WORK/prepare-digest.out"
(
    TARGET="all"
    EXTRA_ARGS=(--prepare --record-dir "$PREP_REC" --target-version 2.5.0 --previous-version 2.4.1 --expected-revision rev-shared-1)
    parse_upgrade_args
    cmd_upgrade
) > "$prep_out" 2>&1 || {
    cat "$prep_out" >&2
    fail "upgrade --prepare must capture the running previous release and overlay snapshot"
}
assert_contains "$prep_out" "Upgrade record prepared"
assert_contains "$PREP_REC/state.env" "PHASE=prepared"
assert_contains "$PREP_REC/state.env" "PREVIOUS_CAPTURED=true"
assert_contains "$PREP_REC/state.env" "PREVIOUS_RELEASE=2.4.1"
assert_contains "$PREP_REC/state.env" "PREVIOUS_VERSION_SOURCE=running-backend"
assert_contains "$PREP_REC/state.env" "PREVIOUS_ENV_PIN_VERSION=2.5.0"
assert_contains "$PREP_REC/state.env" "PREVIOUS_ENV_PIN_IMAGE_TAG=2.5.0"
assert_contains "$PREP_REC/state.env" "PREVIOUS_ENV_PINS_AGREE=false"
assert_contains "$PREP_REC/state.env" "PREVIOUS_BACKEND_APP_VERSION=2.4.1"
assert_contains "$PREP_REC/state.env" "PREV_BACKEND_REF=${OLD_BACKEND}"
assert_contains "$PREP_REC/state.env" "PREV_FRONTEND_REF=${OLD_FRONTEND}"
assert_contains "$PREP_REC/state.env" "PREVIOUS_NUKELAB_VERSION=2.4.1"
assert_contains "$PREP_REC/state.env" "PREVIOUS_NUKELAB_IMAGE_TAG=2.4.1"
assert_contains "$PREP_REC/state.env" "OVERLAY_MANIFEST_PATH=overlays/manifest.env"
assert_contains "$PREP_REC/overlays/manifest.env" "OVERLAY_0_SOURCE=${SITE_OVERLAY}"
assert_contains "$PREP_REC/overlays/manifest.env" "OVERLAY_0_REDACTED=false"
assert_contains "$PREP_REC/config-manifest.env" "CONFIG_1_PATH=${SITE_OVERLAY}"
PREP_SNAPSHOT="$(find "$PREP_REC/overlays" -type f ! -name manifest.env | head -n 1)"
[ -n "$PREP_SNAPSHOT" ] || fail "prepare must write an overlay snapshot copy"
assert_contains "$PREP_SNAPSHOT" "$OLD_BACKEND"
assert_contains "$PREP_SNAPSHOT" "$OLD_FRONTEND"
assert_not_contains "$PREP_SNAPSHOT" "$NEW_BACKEND"
assert_not_contains "$PREP_SNAPSHOT" "super-secret-sentinel-value"
if grep -R -F -q "super-secret-sentinel-value" "$PREP_REC"; then
    fail "upgrade record must not contain env secrets"
fi
assert_contains "$SITE_OVERLAY" "$OLD_BACKEND"

# Operator edits the site overlay to the candidate digests after capture.
cat > "$SITE_OVERLAY" << EOF
services:
  backend:
    image: ${NEW_BACKEND}
  celery-worker:
    image: ${NEW_BACKEND}
  celery-beat:
    image: ${NEW_BACKEND}
  frontend:
    image: ${NEW_FRONTEND}
EOF
CURRENT_REV="rev-shared-1"
resume_prep_out="$WORK/resume-prepared.out"
(
    TARGET="all"
    export NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true
    EXTRA_ARGS=(--resume --foreground --record-dir "$PREP_REC" --target-version 2.5.0 --previous-version 2.4.1 --expected-revision rev-shared-1 --drain-timeout 5 --drain-poll 0)
    parse_upgrade_args
    cmd_upgrade
) > "$resume_prep_out" 2>&1 || {
    cat "$resume_prep_out" >&2
    fail "resume from a prepared record must complete the forward upgrade"
}
assert_contains "$resume_prep_out" "Upgrade complete"
assert_contains "$PREP_REC/state.env" "PHASE=complete"
assert_contains "$PREP_REC/state.env" "PREVIOUS_RELEASE=2.4.1"
assert_contains "$PREP_REC/state.env" "PREVIOUS_VERSION_SOURCE=running-backend"
assert_contains "$PREP_REC/state.env" "PREVIOUS_ENV_PINS_AGREE=false"
assert_contains "$PREP_REC/state.env" "CANDIDATE_BACKEND_REF=${NEW_BACKEND}"
assert_contains "$PREP_REC/state.env" "CANDIDATE_FRONTEND_REF=${NEW_FRONTEND}"
assert_contains "$SITE_OVERLAY" "$NEW_BACKEND"
assert_contains "$REPO/.env" "NUKELAB_VERSION=2.5.0"

reset_case
COMPOSE_ARGS=(-f "$ROOT/compose.yml" -f "$SITE_OVERLAY")
export COMPOSE_OVERLAYS="$SITE_OVERLAY"
CURRENT_REV="rev-shared-1"
rollback_prep_out="$WORK/rollback-prepared.out"
(
    TARGET="all"
    EXTRA_ARGS=(--rollback --foreground --record-dir "$PREP_REC")
    parse_upgrade_args
    cmd_upgrade
) > "$rollback_prep_out" 2>&1 || {
    cat "$rollback_prep_out" >&2
    fail "image-only rollback must restore the recorded previous overlay and pins"
}
assert_contains "$rollback_prep_out" "Rollback complete"
assert_contains "$SITE_OVERLAY" "$OLD_BACKEND"
assert_contains "$SITE_OVERLAY" "$OLD_FRONTEND"
assert_not_contains "$SITE_OVERLAY" "$NEW_BACKEND"
assert_contains "$REPO/.env" "NUKELAB_VERSION=2.4.1"
assert_contains "$REPO/.env" "NUKELAB_IMAGE_TAG=2.4.1"
assert_contains "$PREP_REC/state.env" "PHASE=rolled-back"
assert_contains "$PREP_REC/state.env" "ROLLBACK_OVERLAYS_RESTORED=true"
assert_contains "$PREP_REC/state.env" "ROLLBACK_REFERENCE_VERIFIED=true"
assert_contains "$CTL_LOG" "doctor --pre-upgrade --expected-version 2.4.1"
if grep -R -F -q "super-secret-sentinel-value" "$PREP_REC"; then
    fail "upgrade record must remain free of env secrets after rollback"
fi

# ─── Case 9c: rollback refuses an active candidate-digest overlay ──────────

reset_case
BAD_REC="$WORK/records-bad-candidate/record1"
BAD_SITE="$WORK/site-bad-candidate.yml"
cat > "$BAD_SITE" << EOF
services:
  backend:
    image: ${NEW_BACKEND}
  celery-worker:
    image: ${NEW_BACKEND}
  celery-beat:
    image: ${NEW_BACKEND}
  frontend:
    image: ${NEW_FRONTEND}
EOF
cat > "$REPO/.env" << 'EOF'
APP_ENV=production
NUKELAB_VERSION=2.5.0
NUKELAB_IMAGE_TAG=2.5.0
JWT_SECRET=super-secret-sentinel-value
DATABASE_USER=nukelab
DATABASE_NAME=nukelab
AUTO_CREATE_TABLES=true
EOF
COMPOSE_ARGS=(-f "$ROOT/compose.yml" -f "$BAD_SITE")
export COMPOSE_OVERLAYS="$BAD_SITE"
RUNNING_BACKEND_REF="$OLD_BACKEND"
RUNNING_FRONTEND_REF="$OLD_FRONTEND"
RUNNING_WORKER_REF="$OLD_BACKEND"
RUNNING_BEAT_REF="$OLD_BACKEND"
RUNNING_BACKEND_APP_VERSION="2.4.1"
CURRENT_REV="rev-shared-1"
(
    TARGET="all"
    EXTRA_ARGS=(--prepare --record-dir "$BAD_REC" --target-version 2.5.0 --previous-version 2.4.1 --expected-revision rev-shared-1)
    parse_upgrade_args
    cmd_upgrade
) > "$WORK/prepare-bad.out" 2>&1 || fail "prepare with candidate overlay should be captured for the refusal test"
(
    TARGET="all"
    export NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true
    EXTRA_ARGS=(--resume --foreground --record-dir "$BAD_REC" --target-version 2.5.0 --previous-version 2.4.1 --expected-revision rev-shared-1 --drain-timeout 5 --drain-poll 0)
    parse_upgrade_args
    cmd_upgrade
) > "$WORK/forward-bad.out" 2>&1 || fail "forward with candidate overlay should complete for the refusal test"
reset_case
COMPOSE_ARGS=(-f "$ROOT/compose.yml" -f "$BAD_SITE")
export COMPOSE_OVERLAYS="$BAD_SITE"
CURRENT_REV="rev-shared-1"
bad_rollback_out="$WORK/rollback-bad.out"
if (
    TARGET="all"
    EXTRA_ARGS=(--rollback --foreground --record-dir "$BAD_REC")
    parse_upgrade_args
    cmd_upgrade
) > "$bad_rollback_out" 2>&1; then
    fail "rollback must refuse when the recorded/active overlay still pins candidate digests"
fi
assert_contains "$bad_rollback_out" "still pins candidate digest"
assert_contains "$bad_rollback_out" "$BAD_SITE"
assert_not_contains "$COMPOSE_LOG" " stop "

# ─── Case 9d: overlay secret redaction and explicit rollback refusal ───────

reset_case
SECRET_REC="$WORK/records-secret/record1"
SECRET_OVERLAY="$WORK/site-secret.yml"
cat > "$SECRET_OVERLAY" << 'EOF'
services:
  backend:
    image: ghcr.io/nukehub-dev/nukelab-backend:2.4.1
  celery-worker:
    environment:
      SESSION_SECRET: literal-overlay-secret-sentinel
      SESSION_SECURE: false
EOF
cat > "$REPO/.env" << 'EOF'
APP_ENV=production
NUKELAB_VERSION=2.4.1
NUKELAB_IMAGE_TAG=2.4.1
JWT_SECRET=super-secret-sentinel-value
DATABASE_USER=nukelab
DATABASE_NAME=nukelab
AUTO_CREATE_TABLES=true
EOF
COMPOSE_ARGS=(-f "$ROOT/compose.yml" -f "$SECRET_OVERLAY")
export COMPOSE_OVERLAYS="$SECRET_OVERLAY"
RUNNING_BACKEND_REF="ghcr.io/nukehub-dev/nukelab-backend:2.4.1"
RUNNING_FRONTEND_REF="ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"
RUNNING_WORKER_REF="$RUNNING_BACKEND_REF"
RUNNING_BEAT_REF="$RUNNING_BACKEND_REF"
RUNNING_BACKEND_APP_VERSION="2.4.1"
CURRENT_REV="rev-shared-1"
(
    TARGET="all"
    EXTRA_ARGS=(--prepare --record-dir "$SECRET_REC" --target-version 2.5.0 --previous-version 2.4.1 --expected-revision rev-shared-1)
    parse_upgrade_args
    cmd_upgrade
) > "$WORK/prepare-secret.out" 2>&1 || fail "prepare must succeed for an overlay with literal secret values"
SECRET_SNAPSHOT="$(find "$SECRET_REC/overlays" -type f ! -name manifest.env | head -n 1)"
[ -n "$SECRET_SNAPSHOT" ] || fail "redacted overlay snapshot was not written"
assert_contains "$SECRET_SNAPSHOT" "SESSION_SECRET: __REDACTED__"
assert_contains "$SECRET_SNAPSHOT" "SESSION_SECURE: false"
assert_not_contains "$SECRET_SNAPSHOT" "literal-overlay-secret-sentinel"
assert_contains "$SECRET_REC/overlays/manifest.env" "OVERLAY_0_REDACTED=true"
assert_contains "$SECRET_OVERLAY" "literal-overlay-secret-sentinel"
if grep -R -F -q "literal-overlay-secret-sentinel" "$SECRET_REC"; then
    fail "redacted overlay snapshot/record must not contain the literal secret"
fi
secret_rollback_out="$WORK/rollback-secret.out"
if (
    TARGET="all"
    EXTRA_ARGS=(--rollback --foreground --record-dir "$SECRET_REC")
    parse_upgrade_args
    cmd_upgrade
) > "$secret_rollback_out" 2>&1; then
    fail "rollback must refuse restoring a redacted overlay snapshot"
fi
assert_contains "$secret_rollback_out" "redacted"
assert_not_contains "$COMPOSE_LOG" " stop "

# ─── Case 9e: rollback refuses when schema requires checkpoint restore ─────

reset_case
SCHEMA_REC="$WORK/records-schema/record1"
mkdir -p "$(dirname "$SCHEMA_REC")"
cp -R "$PREP_REC" "$SCHEMA_REC"
sed -i \
    -e 's/^PRE_REVISION=.*/PRE_REVISION=rev-old-head/' \
    -e 's/^POST_MIGRATE_REVISION=.*/POST_MIGRATE_REVISION=rev-new-head/' \
    -e 's/^EXPECTED_REVISION=.*/EXPECTED_REVISION=rev-shared-1/' \
    "$SCHEMA_REC/state.env"
COMPOSE_ARGS=(-f "$ROOT/compose.yml" -f "$SITE_OVERLAY")
export COMPOSE_OVERLAYS="$SITE_OVERLAY"
CURRENT_REV="rev-new-head"
schema_rollback_out="$WORK/rollback-schema.out"
if (
    TARGET="all"
    EXTRA_ARGS=(--rollback --foreground --record-dir "$SCHEMA_REC")
    parse_upgrade_args
    cmd_upgrade
) > "$schema_rollback_out" 2>&1; then
    fail "image-only rollback must refuse when the schema changed during the upgrade"
fi
assert_contains "$schema_rollback_out" "image-only rollback refused"
assert_contains "$schema_rollback_out" "schema changed"
assert_contains "$schema_rollback_out" "restore the recorded checkpoint"
assert_not_contains "$COMPOSE_LOG" " stop "

# Restore the baseline env fixture for the remaining cases.
cat > "$REPO/.env" << 'EOF'
APP_ENV=production
NUKELAB_VERSION=2.4.1
NUKELAB_IMAGE_TAG=2.4.1
JWT_SECRET=super-secret-sentinel-value
DATABASE_USER=nukelab
DATABASE_NAME=nukelab
AUTO_CREATE_TABLES=true
EOF
unset COMPOSE_OVERLAYS
COMPOSE_ARGS=(-f "$ROOT/compose.yml")

# ─── Case 10: worker heartbeat wait succeeds and times out ─────────────────

reset_case
_upgrade_wait_worker_heartbeat 10 || fail "heartbeat wait must succeed when the stubbed count query reports a fresh row"

_upgrade_compose() {
    printf '0\n'
}
hb_out="$WORK/heartbeat-timeout.out"
if _upgrade_wait_worker_heartbeat 1 > "$hb_out" 2>&1; then
    fail "heartbeat wait must fail when no fresh row is ever reported"
fi
assert_contains "$hb_out" "did not publish a fresh heartbeat"

echo "test_upgrade_controller.sh: all assertions passed"
