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

render_config() {
    cat << 'EOF'
name: nukelab
services:
  backend:
    image: ghcr.io/nukehub-dev/nukelab-backend:2.5.0
    environment:
      AUTO_CREATE_TABLES: "false"
  frontend:
    image: ghcr.io/nukehub-dev/nukelab-frontend:2.5.0
  celery-worker:
    image: ghcr.io/nukehub-dev/nukelab-backend:2.5.0
  celery-beat:
    image: ghcr.io/nukehub-dev/nukelab-backend:2.5.0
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

testengine() {
    printf 'engine:%s\n' "$*" >> "$ENGINE_LOG"
    case "${1:-}" in
        image)
            local ref="${3:-}"
            [ -n "$ref" ] || return 1
            if [ -n "$MISSING_IMAGE_REF" ] && [ "$ref" = "$MISSING_IMAGE_REF" ]; then
                return 1
            fi
            printf 'sha256:img-%s\n' "$(printf '%s' "$ref" | tr -c 'a-zA-Z0-9' '-')"
            ;;
        inspect)
            local cid="${2:-}" fmt="${4:-}"
            case "$fmt" in
                *StartedAt*) echo "2026-01-01T00:00:00Z" ;;
                *State.Health*) echo "healthy" ;;
                *'.Image'*)
                    local svc="${cid#cid-}"
                    svc="${svc%-1}"
                    printf 'imgid-%s|ref-%s\n' "$svc" "$svc"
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
