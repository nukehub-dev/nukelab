#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Shipped deployment upgrade controller (`./nukelabctl upgrade`).
#
# Runs the documented pinned-upgrade cutover as resumable phases:
#   preflight -> stage -> drain -> barrier -> checkpoint -> migrate
#   -> readiness -> open
# State lives in a private record directory (state.env + job.log, no
# secrets) so an interrupted run can be inspected with --status and
# continued with --resume after agreement checks pass. A long-running job
# is launched detached (setsid, stdin from /dev/null, sanitized env) and
# holds a flock on the record-dir lockfile for its whole lifetime.
#
# The controller never reimplements doctor checks: every gate shells out
# to the shipped `doctor --pre-upgrade` / `doctor --post-upgrade` paths,
# `update`, and `db-migrate --no-backup`. Maintenance is persisted and
# cleared through the canonical lib helpers (_nukelab_maintenance_persist /
# _nukelab_maintenance_clear in scripts/lib.sh).

# ─── Option defaults ───────────────────────────────────────────────────────

UPGRADE_DRY_RUN=false
UPGRADE_STATUS=false
UPGRADE_RESUME=false
UPGRADE_ROLLBACK=false
UPGRADE_PREPARE=false
UPGRADE_FOREGROUND=false
UPGRADE_INTERNAL=false
UPGRADE_RECORD_DIR_OPT=""
UPGRADE_TARGET_VERSION_OPT=""
UPGRADE_PREVIOUS_VERSION_OPT=""
UPGRADE_TARGET_IMAGE_TAG_OPT=""
UPGRADE_EXPECTED_REVISION_OPT=""
UPGRADE_MODE_OPT=""
UPGRADE_DRAIN_TIMEOUT_OPT=""
UPGRADE_DRAIN_POLL_OPT=""

_UPGRADE_PHASES=(preflight stage drain barrier checkpoint migrate readiness open)

# Recorded state (persisted in state.env by _upgrade_write_state).
_UPGRADE_PHASE=""
_UPGRADE_STATUS=""
_UPGRADE_MODE="forward"
_UPGRADE_PREVIOUS_RELEASE=""
_UPGRADE_TARGET_RELEASE=""
_UPGRADE_PREVIOUS_NUKELAB_VERSION=""
_UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG=""
_UPGRADE_PREVIOUS_ENV_PIN_VERSION=""
_UPGRADE_PREVIOUS_ENV_PIN_IMAGE_TAG=""
_UPGRADE_PREVIOUS_ENV_PINS_AGREE=""
_UPGRADE_PREVIOUS_VERSION_SOURCE=""
_UPGRADE_PREVIOUS_CAPTURED=false
_UPGRADE_PREVIOUS_BACKEND_APP_VERSION=""
_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS=""
_UPGRADE_PREVIOUS_CONFIG_FILES=""
_UPGRADE_PREVIOUS_CONFIG_COUNT=""
_UPGRADE_OVERLAY_MANIFEST_PATH=""
_UPGRADE_OVERLAY_MANIFEST_SHA256=""
_UPGRADE_CONFIG_MANIFEST_PATH=""
_UPGRADE_CONFIG_MANIFEST_SHA256=""
_UPGRADE_LEGACY_WORKER_SESSION_OVERLAY=""
_UPGRADE_ROLLBACK_OVERLAYS_RESTORED=""
_UPGRADE_ROLLBACK_REFERENCE_VERIFIED=""
_UPGRADE_TARGET_NUKELAB_VERSION=""
_UPGRADE_TARGET_NUKELAB_IMAGE_TAG=""
_UPGRADE_EXPECTED_REVISION=""
_UPGRADE_PRE_REVISION=""
_UPGRADE_POST_MIGRATE_REVISION=""
_UPGRADE_MAINTENANCE_ORIGINAL=""
_UPGRADE_CHECKPOINT_PATH=""
_UPGRADE_CHECKPOINT_SHA256=""
_UPGRADE_PREV_BACKEND_CONTAINER_ID=""
_UPGRADE_PREV_BACKEND_IMAGE_ID=""
_UPGRADE_PREV_BACKEND_REF=""
_UPGRADE_PREV_FRONTEND_CONTAINER_ID=""
_UPGRADE_PREV_FRONTEND_IMAGE_ID=""
_UPGRADE_PREV_FRONTEND_REF=""
_UPGRADE_PREV_WORKER_CONTAINER_ID=""
_UPGRADE_PREV_WORKER_IMAGE_ID=""
_UPGRADE_PREV_WORKER_REF=""
_UPGRADE_PREV_WORKER_DIGEST=""
_UPGRADE_PREV_BEAT_CONTAINER_ID=""
_UPGRADE_PREV_BEAT_IMAGE_ID=""
_UPGRADE_PREV_BEAT_REF=""
_UPGRADE_PREV_BEAT_DIGEST=""
_UPGRADE_PREV_BACKEND_DIGEST=""
_UPGRADE_PREV_FRONTEND_DIGEST=""
_UPGRADE_PREV_RENDERED_BACKEND_REF=""
_UPGRADE_PREV_RENDERED_FRONTEND_REF=""
_UPGRADE_PREV_RENDERED_WORKER_REF=""
_UPGRADE_PREV_RENDERED_BEAT_REF=""
_UPGRADE_CANDIDATE_BACKEND_IMAGE_ID=""
_UPGRADE_CANDIDATE_BACKEND_REF=""
_UPGRADE_CANDIDATE_FRONTEND_IMAGE_ID=""
_UPGRADE_CANDIDATE_FRONTEND_REF=""
_UPGRADE_DATA_POSTGRES_CONTAINER_ID=""
_UPGRADE_DATA_REDIS_CONTAINER_ID=""
_UPGRADE_DATA_PGBOUNCER_CONTAINER_ID=""
_UPGRADE_CREATED_UTC=""
_UPGRADE_UPDATED_UTC=""
_UPGRADE_PID=""

_UPGRADE_RECORD_DIR=""
_UPGRADE_RENDERED_CONFIG=""
_UPGRADE_INGRESS_OPENED=false
_UPGRADE_LOCK_FD=""
_UPGRADE_LOCK_FILE=""
_UPGRADE_LOCK_METHOD=""
_UPGRADE_LIVE_WORK_STATE=""
_UPGRADE_DOCTOR_TMP=""
_UPGRADE_PREV_CONFIG_FILES=()
_UPGRADE_PREV_OVERLAY_FILES=()
_UPGRADE_PREV_OVERLAY_SOURCES=()

# ─── Small wrappers (per-external-call timeouts) ───────────────────────────

_upgrade_timeout_cmd() {
    local seconds="$1"
    shift
    if command -v timeout > /dev/null 2>&1; then
        timeout "$seconds" "$@"
    else
        "$@"
    fi
}

# The value may be a multi-word command ("docker compose"); splitting the
# unquoted expansion is intentional, matching the rest of lib.sh.
_upgrade_compose() {
    local seconds="$1"
    shift
    # shellcheck disable=SC2086
    _upgrade_timeout_cmd "$seconds" $COMPOSE "${COMPOSE_ARGS[@]}" "$@"
}

_upgrade_engine() {
    local seconds="$1"
    shift
    _upgrade_timeout_cmd "$seconds" "$CONTAINER_ENGINE" "$@"
}

_upgrade_ctl() {
    local seconds="$1"
    shift
    (
        cd "$DIR" || exit 1
        _upgrade_timeout_cmd "$seconds" "$DIR/nukelabctl" "$@"
    )
}

_upgrade_log() {
    printf '[upgrade] %s\n' "$*"
}

_upgrade_now_utc() {
    date -u +%Y%m%dT%H%M%SZ 2> /dev/null || printf 'unknown'
}

_upgrade_checkout_version() {
    local version=""
    if type -t _nukelab_version | grep -q function; then
        version=$(_nukelab_version 2> /dev/null || true)
    fi
    [ -n "$version" ] || version="${NUKELAB_VERSION:-0.0.0-dev}"
    printf '%s\n' "${version#v}"
}

_upgrade_resolve_home() {
    if type -t _nukelab_resolve_home | grep -q function; then
        _nukelab_resolve_home
    else
        printf '%s\n' "${HOME:-/tmp}"
    fi
}

# ─── Record directory and state.env ────────────────────────────────────────

_upgrade_records_root() {
    if [ -n "${NUKELAB_UPGRADE_RECORD_ROOT:-}" ]; then
        printf '%s\n' "$NUKELAB_UPGRADE_RECORD_ROOT"
    elif [ -n "$UPGRADE_RECORD_DIR_OPT" ]; then
        dirname "$UPGRADE_RECORD_DIR_OPT"
    elif [ -n "${NUKELAB_UPGRADE_RECORD_DIR:-}" ]; then
        dirname "$NUKELAB_UPGRADE_RECORD_DIR"
    else
        printf '%s\n' "/var/backups/nukelab/upgrades"
    fi
}

_upgrade_resolve_new_record_dir() {
    if [ -n "$UPGRADE_RECORD_DIR_OPT" ]; then
        printf '%s\n' "$UPGRADE_RECORD_DIR_OPT"
    elif [ -n "${NUKELAB_UPGRADE_RECORD_DIR:-}" ]; then
        printf '%s\n' "$NUKELAB_UPGRADE_RECORD_DIR"
    else
        printf '%s/%s-%s\n' "$(_upgrade_records_root)" "$(_upgrade_now_utc)" "${_UPGRADE_TARGET_RELEASE:-target}"
    fi
}

_upgrade_state_value() {
    printf '%s' "$1" | tr '\n\r' '  '
}

_upgrade_write_state() {
    [ -n "$_UPGRADE_RECORD_DIR" ] || return 0
    [ -d "$_UPGRADE_RECORD_DIR" ] || return 0
    _UPGRADE_UPDATED_UTC="$(_upgrade_now_utc)"
    local tmp="$_UPGRADE_RECORD_DIR/state.env.tmp.$$"
    {
        printf 'PHASE=%s\n' "$(_upgrade_state_value "$_UPGRADE_PHASE")"
        printf 'STATUS=%s\n' "$(_upgrade_state_value "$_UPGRADE_STATUS")"
        printf 'MODE=%s\n' "$(_upgrade_state_value "$_UPGRADE_MODE")"
        printf 'PREVIOUS_RELEASE=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_RELEASE")"
        printf 'TARGET_RELEASE=%s\n' "$(_upgrade_state_value "$_UPGRADE_TARGET_RELEASE")"
        printf 'PREVIOUS_NUKELAB_VERSION=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_NUKELAB_VERSION")"
        printf 'PREVIOUS_NUKELAB_IMAGE_TAG=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG")"
        printf 'PREVIOUS_ENV_PIN_VERSION=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_ENV_PIN_VERSION")"
        printf 'PREVIOUS_ENV_PIN_IMAGE_TAG=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_ENV_PIN_IMAGE_TAG")"
        printf 'PREVIOUS_ENV_PINS_AGREE=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_ENV_PINS_AGREE")"
        printf 'PREVIOUS_VERSION_SOURCE=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_VERSION_SOURCE")"
        printf 'PREVIOUS_CAPTURED=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_CAPTURED")"
        printf 'PREVIOUS_BACKEND_APP_VERSION=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_BACKEND_APP_VERSION")"
        printf 'PREVIOUS_RENDERED_BACKEND_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_RENDERED_BACKEND_REF")"
        printf 'PREVIOUS_RENDERED_FRONTEND_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_RENDERED_FRONTEND_REF")"
        printf 'PREVIOUS_RENDERED_WORKER_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_RENDERED_WORKER_REF")"
        printf 'PREVIOUS_RENDERED_BEAT_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_RENDERED_BEAT_REF")"
        printf 'PREVIOUS_COMPOSE_OVERLAYS=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS")"
        printf 'PREVIOUS_CONFIG_FILES=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_CONFIG_FILES")"
        printf 'PREVIOUS_CONFIG_COUNT=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREVIOUS_CONFIG_COUNT")"
        printf 'OVERLAY_MANIFEST_PATH=%s\n' "$(_upgrade_state_value "$_UPGRADE_OVERLAY_MANIFEST_PATH")"
        printf 'OVERLAY_MANIFEST_SHA256=%s\n' "$(_upgrade_state_value "$_UPGRADE_OVERLAY_MANIFEST_SHA256")"
        printf 'CONFIG_MANIFEST_PATH=%s\n' "$(_upgrade_state_value "$_UPGRADE_CONFIG_MANIFEST_PATH")"
        printf 'CONFIG_MANIFEST_SHA256=%s\n' "$(_upgrade_state_value "$_UPGRADE_CONFIG_MANIFEST_SHA256")"
        printf 'LEGACY_WORKER_SESSION_OVERLAY=%s\n' "$(_upgrade_state_value "$_UPGRADE_LEGACY_WORKER_SESSION_OVERLAY")"
        printf 'ROLLBACK_OVERLAYS_RESTORED=%s\n' "$(_upgrade_state_value "$_UPGRADE_ROLLBACK_OVERLAYS_RESTORED")"
        printf 'ROLLBACK_REFERENCE_VERIFIED=%s\n' "$(_upgrade_state_value "$_UPGRADE_ROLLBACK_REFERENCE_VERIFIED")"
        printf 'TARGET_NUKELAB_VERSION=%s\n' "$(_upgrade_state_value "$_UPGRADE_TARGET_NUKELAB_VERSION")"
        printf 'TARGET_NUKELAB_IMAGE_TAG=%s\n' "$(_upgrade_state_value "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG")"
        printf 'EXPECTED_REVISION=%s\n' "$(_upgrade_state_value "$_UPGRADE_EXPECTED_REVISION")"
        printf 'PRE_REVISION=%s\n' "$(_upgrade_state_value "$_UPGRADE_PRE_REVISION")"
        printf 'POST_MIGRATE_REVISION=%s\n' "$(_upgrade_state_value "$_UPGRADE_POST_MIGRATE_REVISION")"
        printf 'MAINTENANCE_ORIGINAL=%s\n' "$(_upgrade_state_value "$_UPGRADE_MAINTENANCE_ORIGINAL")"
        printf 'CHECKPOINT_PATH=%s\n' "$(_upgrade_state_value "$_UPGRADE_CHECKPOINT_PATH")"
        printf 'CHECKPOINT_SHA256=%s\n' "$(_upgrade_state_value "$_UPGRADE_CHECKPOINT_SHA256")"
        printf 'PREV_BACKEND_CONTAINER_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_BACKEND_CONTAINER_ID")"
        printf 'PREV_BACKEND_IMAGE_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_BACKEND_IMAGE_ID")"
        printf 'PREV_BACKEND_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_BACKEND_REF")"
        printf 'PREV_BACKEND_DIGEST=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_BACKEND_DIGEST")"
        printf 'PREV_FRONTEND_CONTAINER_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_FRONTEND_CONTAINER_ID")"
        printf 'PREV_FRONTEND_IMAGE_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_FRONTEND_IMAGE_ID")"
        printf 'PREV_FRONTEND_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_FRONTEND_REF")"
        printf 'PREV_FRONTEND_DIGEST=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_FRONTEND_DIGEST")"
        printf 'PREV_WORKER_CONTAINER_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_WORKER_CONTAINER_ID")"
        printf 'PREV_WORKER_IMAGE_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_WORKER_IMAGE_ID")"
        printf 'PREV_WORKER_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_WORKER_REF")"
        printf 'PREV_WORKER_DIGEST=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_WORKER_DIGEST")"
        printf 'PREV_BEAT_CONTAINER_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_BEAT_CONTAINER_ID")"
        printf 'PREV_BEAT_IMAGE_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_BEAT_IMAGE_ID")"
        printf 'PREV_BEAT_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_BEAT_REF")"
        printf 'PREV_BEAT_DIGEST=%s\n' "$(_upgrade_state_value "$_UPGRADE_PREV_BEAT_DIGEST")"
        printf 'CANDIDATE_BACKEND_IMAGE_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_CANDIDATE_BACKEND_IMAGE_ID")"
        printf 'CANDIDATE_BACKEND_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_CANDIDATE_BACKEND_REF")"
        printf 'CANDIDATE_FRONTEND_IMAGE_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_CANDIDATE_FRONTEND_IMAGE_ID")"
        printf 'CANDIDATE_FRONTEND_REF=%s\n' "$(_upgrade_state_value "$_UPGRADE_CANDIDATE_FRONTEND_REF")"
        printf 'DATA_POSTGRES_CONTAINER_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_DATA_POSTGRES_CONTAINER_ID")"
        printf 'DATA_REDIS_CONTAINER_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_DATA_REDIS_CONTAINER_ID")"
        printf 'DATA_PGBOUNCER_CONTAINER_ID=%s\n' "$(_upgrade_state_value "$_UPGRADE_DATA_PGBOUNCER_CONTAINER_ID")"
        printf 'CREATED_UTC=%s\n' "$(_upgrade_state_value "$_UPGRADE_CREATED_UTC")"
        printf 'UPDATED_UTC=%s\n' "$(_upgrade_state_value "$_UPGRADE_UPDATED_UTC")"
        printf 'PID=%s\n' "$(_upgrade_state_value "$_UPGRADE_PID")"
    } > "$tmp" || return 1
    chmod 600 "$tmp" 2> /dev/null || true
    mv "$tmp" "$_UPGRADE_RECORD_DIR/state.env" || return 1
    chmod 600 "$_UPGRADE_RECORD_DIR/state.env" 2> /dev/null || true
    return 0
}

# Parse state.env with a key whitelist (never source it as shell code).
_upgrade_load_state() {
    local file="$1"
    [ -f "$file" ] || return 1
    local key value
    while IFS='=' read -r key value || [ -n "$key" ]; do
        case "$key" in
            PHASE) _UPGRADE_PHASE="$value" ;;
            STATUS) _UPGRADE_STATUS="$value" ;;
            MODE) _UPGRADE_MODE="$value" ;;
            PREVIOUS_RELEASE) _UPGRADE_PREVIOUS_RELEASE="$value" ;;
            TARGET_RELEASE) _UPGRADE_TARGET_RELEASE="$value" ;;
            PREVIOUS_NUKELAB_VERSION) _UPGRADE_PREVIOUS_NUKELAB_VERSION="$value" ;;
            PREVIOUS_NUKELAB_IMAGE_TAG) _UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG="$value" ;;
            PREVIOUS_ENV_PIN_VERSION) _UPGRADE_PREVIOUS_ENV_PIN_VERSION="$value" ;;
            PREVIOUS_ENV_PIN_IMAGE_TAG) _UPGRADE_PREVIOUS_ENV_PIN_IMAGE_TAG="$value" ;;
            PREVIOUS_ENV_PINS_AGREE) _UPGRADE_PREVIOUS_ENV_PINS_AGREE="$value" ;;
            PREVIOUS_VERSION_SOURCE) _UPGRADE_PREVIOUS_VERSION_SOURCE="$value" ;;
            PREVIOUS_CAPTURED) _UPGRADE_PREVIOUS_CAPTURED="$value" ;;
            PREVIOUS_BACKEND_APP_VERSION) _UPGRADE_PREVIOUS_BACKEND_APP_VERSION="$value" ;;
            PREVIOUS_RENDERED_BACKEND_REF) _UPGRADE_PREV_RENDERED_BACKEND_REF="$value" ;;
            PREVIOUS_RENDERED_FRONTEND_REF) _UPGRADE_PREV_RENDERED_FRONTEND_REF="$value" ;;
            PREVIOUS_RENDERED_WORKER_REF) _UPGRADE_PREV_RENDERED_WORKER_REF="$value" ;;
            PREVIOUS_RENDERED_BEAT_REF) _UPGRADE_PREV_RENDERED_BEAT_REF="$value" ;;
            PREVIOUS_COMPOSE_OVERLAYS) _UPGRADE_PREVIOUS_COMPOSE_OVERLAYS="$value" ;;
            PREVIOUS_CONFIG_FILES) _UPGRADE_PREVIOUS_CONFIG_FILES="$value" ;;
            PREVIOUS_CONFIG_COUNT) _UPGRADE_PREVIOUS_CONFIG_COUNT="$value" ;;
            OVERLAY_MANIFEST_PATH) _UPGRADE_OVERLAY_MANIFEST_PATH="$value" ;;
            OVERLAY_MANIFEST_SHA256) _UPGRADE_OVERLAY_MANIFEST_SHA256="$value" ;;
            CONFIG_MANIFEST_PATH) _UPGRADE_CONFIG_MANIFEST_PATH="$value" ;;
            CONFIG_MANIFEST_SHA256) _UPGRADE_CONFIG_MANIFEST_SHA256="$value" ;;
            LEGACY_WORKER_SESSION_OVERLAY) _UPGRADE_LEGACY_WORKER_SESSION_OVERLAY="$value" ;;
            ROLLBACK_OVERLAYS_RESTORED) _UPGRADE_ROLLBACK_OVERLAYS_RESTORED="$value" ;;
            ROLLBACK_REFERENCE_VERIFIED) _UPGRADE_ROLLBACK_REFERENCE_VERIFIED="$value" ;;
            TARGET_NUKELAB_VERSION) _UPGRADE_TARGET_NUKELAB_VERSION="$value" ;;
            TARGET_NUKELAB_IMAGE_TAG) _UPGRADE_TARGET_NUKELAB_IMAGE_TAG="$value" ;;
            EXPECTED_REVISION) _UPGRADE_EXPECTED_REVISION="$value" ;;
            PRE_REVISION) _UPGRADE_PRE_REVISION="$value" ;;
            POST_MIGRATE_REVISION) _UPGRADE_POST_MIGRATE_REVISION="$value" ;;
            MAINTENANCE_ORIGINAL) _UPGRADE_MAINTENANCE_ORIGINAL="$value" ;;
            CHECKPOINT_PATH) _UPGRADE_CHECKPOINT_PATH="$value" ;;
            CHECKPOINT_SHA256) _UPGRADE_CHECKPOINT_SHA256="$value" ;;
            PREV_BACKEND_CONTAINER_ID) _UPGRADE_PREV_BACKEND_CONTAINER_ID="$value" ;;
            PREV_BACKEND_IMAGE_ID) _UPGRADE_PREV_BACKEND_IMAGE_ID="$value" ;;
            PREV_BACKEND_REF) _UPGRADE_PREV_BACKEND_REF="$value" ;;
            PREV_BACKEND_DIGEST) _UPGRADE_PREV_BACKEND_DIGEST="$value" ;;
            PREV_FRONTEND_CONTAINER_ID) _UPGRADE_PREV_FRONTEND_CONTAINER_ID="$value" ;;
            PREV_FRONTEND_IMAGE_ID) _UPGRADE_PREV_FRONTEND_IMAGE_ID="$value" ;;
            PREV_FRONTEND_REF) _UPGRADE_PREV_FRONTEND_REF="$value" ;;
            PREV_FRONTEND_DIGEST) _UPGRADE_PREV_FRONTEND_DIGEST="$value" ;;
            PREV_WORKER_CONTAINER_ID) _UPGRADE_PREV_WORKER_CONTAINER_ID="$value" ;;
            PREV_WORKER_IMAGE_ID) _UPGRADE_PREV_WORKER_IMAGE_ID="$value" ;;
            PREV_WORKER_REF) _UPGRADE_PREV_WORKER_REF="$value" ;;
            PREV_WORKER_DIGEST) _UPGRADE_PREV_WORKER_DIGEST="$value" ;;
            PREV_BEAT_CONTAINER_ID) _UPGRADE_PREV_BEAT_CONTAINER_ID="$value" ;;
            PREV_BEAT_IMAGE_ID) _UPGRADE_PREV_BEAT_IMAGE_ID="$value" ;;
            PREV_BEAT_REF) _UPGRADE_PREV_BEAT_REF="$value" ;;
            PREV_BEAT_DIGEST) _UPGRADE_PREV_BEAT_DIGEST="$value" ;;
            CANDIDATE_BACKEND_IMAGE_ID) _UPGRADE_CANDIDATE_BACKEND_IMAGE_ID="$value" ;;
            CANDIDATE_BACKEND_REF) _UPGRADE_CANDIDATE_BACKEND_REF="$value" ;;
            CANDIDATE_FRONTEND_IMAGE_ID) _UPGRADE_CANDIDATE_FRONTEND_IMAGE_ID="$value" ;;
            CANDIDATE_FRONTEND_REF) _UPGRADE_CANDIDATE_FRONTEND_REF="$value" ;;
            DATA_POSTGRES_CONTAINER_ID) _UPGRADE_DATA_POSTGRES_CONTAINER_ID="$value" ;;
            DATA_REDIS_CONTAINER_ID) _UPGRADE_DATA_REDIS_CONTAINER_ID="$value" ;;
            DATA_PGBOUNCER_CONTAINER_ID) _UPGRADE_DATA_PGBOUNCER_CONTAINER_ID="$value" ;;
            CREATED_UTC) _UPGRADE_CREATED_UTC="$value" ;;
            UPDATED_UTC) _UPGRADE_UPDATED_UTC="$value" ;;
            PID) _UPGRADE_PID="$value" ;;
        esac
    done < "$file"
    return 0
}

_upgrade_phase_is_terminal() {
    case "$1" in
        complete | rolled-back) return 0 ;;
        *) return 1 ;;
    esac
}

# Print the newest record directory under the records root. With $1=true,
# prefer the newest non-terminal record.
_upgrade_find_record() {
    local prefer_active="${1:-false}"
    local root
    root="$(_upgrade_records_root)"
    local direct=""
    if [ -n "$UPGRADE_RECORD_DIR_OPT" ]; then
        direct="$UPGRADE_RECORD_DIR_OPT"
    elif [ -n "${NUKELAB_UPGRADE_RECORD_DIR:-}" ]; then
        direct="$NUKELAB_UPGRADE_RECORD_DIR"
    fi
    if [ -n "$direct" ] && [ -f "$direct/state.env" ]; then
        printf '%s\n' "$direct"
        return 0
    fi
    [ -d "$root" ] || return 1
    local candidate="" candidate_phase="" candidate_status=""
    local dir
    # Directory names start with a UTC stamp; glob order is lexical, so the
    # last matching record is the newest.
    for dir in "$root"/*/; do
        [ -d "$dir" ] || continue
        [ -f "$dir/state.env" ] || continue
        if $prefer_active; then
            candidate_phase=$(sed -n 's/^PHASE=//p' "$dir/state.env" | head -n 1)
            candidate_status=$(sed -n 's/^STATUS=//p' "$dir/state.env" | head -n 1)
            if _upgrade_phase_is_terminal "$candidate_phase" || [ "$candidate_status" = "complete" ] || [ "$candidate_status" = "rolled-back" ]; then
                continue
            fi
        fi
        candidate="$dir"
    done
    [ -n "$candidate" ] || return 1
    printf '%s\n' "${candidate%/}"
}

_upgrade_ensure_record_dir() {
    local dir="$1"
    mkdir -p "$dir" || return 1
    chmod 700 "$dir" 2> /dev/null || true
    (
        umask 077
        : >> "$dir/job.log"
    ) || return 1
    chmod 600 "$dir/job.log" 2> /dev/null || true
    return 0
}

# ─── Cross-phase lock (flock on the record-dir lockfile) ───────────────────

_upgrade_acquire_lock() {
    local record_dir="$1"
    _UPGRADE_LOCK_FILE="$record_dir/.upgrade.lock"
    if command -v flock > /dev/null 2>&1; then
        exec {_UPGRADE_LOCK_FD}>> "$_UPGRADE_LOCK_FILE"
        if ! flock -n "$_UPGRADE_LOCK_FD"; then
            local other_pid=""
            other_pid=$(awk 'NR==1' "$_UPGRADE_LOCK_FILE" 2> /dev/null || true)
            exec {_UPGRADE_LOCK_FD}>&- || true
            _UPGRADE_LOCK_FD=""
            _upgrade_log "ERROR: upgrade lock is already held for $record_dir (recorded PID ${other_pid:-unknown}); refusing to start a second upgrade job."
            return 1
        fi
        printf '%s\n%s\n' "$$" "${_UPGRADE_PHASE:-starting}" > "$_UPGRADE_LOCK_FILE"
        _UPGRADE_LOCK_METHOD="flock"
        return 0
    fi
    # Fallback without flock: atomic pidfile creation via noclobber.
    local pidfile="$_UPGRADE_LOCK_FILE.pid"
    if (
        set -o noclobber
        printf '%s\n' "$$" > "$pidfile"
    ) 2> /dev/null; then
        _UPGRADE_LOCK_METHOD="pidfile"
        _UPGRADE_LOCK_FILE="$pidfile"
        return 0
    fi
    local holder=""
    holder=$(awk 'NR==1' "$pidfile" 2> /dev/null || true)
    if [ -n "$holder" ] && kill -0 "$holder" 2> /dev/null; then
        _upgrade_log "ERROR: upgrade lock is already held for $record_dir (PID $holder); refusing to start a second upgrade job."
        return 1
    fi
    rm -f "$pidfile"
    if (
        set -o noclobber
        printf '%s\n' "$$" > "$pidfile"
    ) 2> /dev/null; then
        _UPGRADE_LOCK_METHOD="pidfile"
        _UPGRADE_LOCK_FILE="$pidfile"
        return 0
    fi
    _upgrade_log "ERROR: could not acquire upgrade lock for $record_dir."
    return 1
}

_upgrade_release_lock() {
    case "$_UPGRADE_LOCK_METHOD" in
        flock)
            if [ -n "$_UPGRADE_LOCK_FD" ]; then
                flock -u "$_UPGRADE_LOCK_FD" 2> /dev/null || true
                exec {_UPGRADE_LOCK_FD}>&- || true
                _UPGRADE_LOCK_FD=""
            fi
            ;;
        pidfile)
            rm -f "$_UPGRADE_LOCK_FILE"
            ;;
    esac
    _UPGRADE_LOCK_METHOD=""
}

# Return 0 when another process holds the flock at the given lockfile.
_upgrade_lock_held_at() {
    local lockfile="$1"
    [ -f "$lockfile" ] || return 1
    command -v flock > /dev/null 2>&1 || return 1
    (
        exec 9>> "$lockfile"
        ! flock -n 9
    )
}

# Refuse to start when a sibling record under the same root is active.
_upgrade_refuse_other_active() {
    local root="$1"
    [ -d "$root" ] || return 0
    local dir phase status
    for dir in "$root"/*/; do
        [ -d "$dir" ] || continue
        dir="${dir%/}"
        [ "$dir" = "$_UPGRADE_RECORD_DIR" ] && continue
        [ -f "$dir/state.env" ] || continue
        phase=$(sed -n 's/^PHASE=//p' "$dir/state.env" | head -n 1)
        status=$(sed -n 's/^STATUS=//p' "$dir/state.env" | head -n 1)
        if _upgrade_phase_is_terminal "$phase" || [ "$status" = "complete" ] || [ "$status" = "rolled-back" ]; then
            continue
        fi
        if _upgrade_lock_held_at "$dir/.upgrade.lock"; then
            _upgrade_log "ERROR: another active upgrade record exists: $dir (phase=${phase:-unknown}); refusing to start. Inspect it with './nukelabctl upgrade --status --record-dir $dir'."
            return 1
        fi
        if [ "$_UPGRADE_LOCK_METHOD" = "pidfile" ] && [ -f "$dir/.upgrade.lock.pid" ]; then
            local holder=""
            holder=$(awk 'NR==1' "$dir/.upgrade.lock.pid" 2> /dev/null || true)
            if [ -n "$holder" ] && kill -0 "$holder" 2> /dev/null; then
                _upgrade_log "ERROR: another active upgrade record exists: $dir (phase=${phase:-unknown}, PID $holder); refusing to start."
                return 1
            fi
        fi
    done
    return 0
}

# ─── Env-file pins ─────────────────────────────────────────────────────────

_upgrade_active_env_file() {
    if [ -n "${NUKELAB_ENV_FILE:-}" ]; then
        printf '%s\n' "$NUKELAB_ENV_FILE"
    elif [ -f "$DIR/.env" ]; then
        printf '%s\n' "$DIR/.env"
    elif [ -f "$DIR/.env.development" ]; then
        printf '%s\n' "$DIR/.env.development"
    else
        printf '%s\n' "$DIR/.env"
    fi
}

_upgrade_read_env_pin() {
    local key="$1" file="$2"
    [ -f "$file" ] || return 0
    sed -n "s/^${key}=//p" "$file" | head -n 1
}

_upgrade_edit_env_pins() {
    local version="$1" tag="$2"
    local file
    file="$(_upgrade_active_env_file)"
    [ -f "$file" ] || return 0
    local tmp=""
    tmp=$(mktemp "$(dirname "$file")/.nukelab-env-pin.XXXXXX") || return 1
    if ! NUKELAB_UPGRADE_PIN_VERSION="$version" NUKELAB_UPGRADE_PIN_TAG="$tag" \
        awk '
            BEGIN {
                ver = ENVIRON["NUKELAB_UPGRADE_PIN_VERSION"]
                tag = ENVIRON["NUKELAB_UPGRADE_PIN_TAG"]
            }
            /^NUKELAB_VERSION=/ {
                if (ver != "__UNSET__") print "NUKELAB_VERSION=" ver
                seen_ver = 1
                next
            }
            /^NUKELAB_IMAGE_TAG=/ {
                if (tag != "__UNSET__") print "NUKELAB_IMAGE_TAG=" tag
                seen_tag = 1
                next
            }
            { print }
            END {
                if (ver != "__UNSET__" && !seen_ver) print "NUKELAB_VERSION=" ver
                if (tag != "__UNSET__" && !seen_tag) print "NUKELAB_IMAGE_TAG=" tag
            }
        ' "$file" > "$tmp"; then
        rm -f "$tmp"
        return 1
    fi
    chmod --reference="$file" "$tmp" 2> /dev/null || chmod 600 "$tmp" 2> /dev/null || true
    mv "$tmp" "$file"
}

# Apply image pins to this process (compose + nukelabctl subprocesses read
# them first) and, when $3 is true, durably rewrite the two pin lines in
# the active env file. The value __UNSET__ unexports the variable and
# removes the env-file line.
_upgrade_apply_pins() {
    local version="$1" tag="$2" edit_file="${3:-false}"
    case "$version" in
        __UNSET__ | "") unset NUKELAB_VERSION ;;
        *) export NUKELAB_VERSION="$version" ;;
    esac
    case "$tag" in
        __UNSET__ | "") unset NUKELAB_IMAGE_TAG ;;
        *) export NUKELAB_IMAGE_TAG="$tag" ;;
    esac
    if [ -n "${NUKELAB_VERSION:-}" ] || [ -n "${NUKELAB_IMAGE_TAG:-}" ]; then
        export NUKELAB_PULL_DEPLOY=true
    fi
    _UPGRADE_RENDERED_CONFIG=""
    if $edit_file && [ "${NUKELAB_UPGRADE_SKIP_ENV_EDIT:-}" != "true" ]; then
        _upgrade_edit_env_pins "$version" "$tag" || return 1
    fi
    return 0
}

# Replace an existing KEY=VALUE line in the active env file, preserving all
# other lines and file permissions. Used to restore the recorded overlay list.
_upgrade_edit_env_overlays() {
    local value="$1"
    local file
    file="$(_upgrade_active_env_file)"
    [ -f "$file" ] || return 0
    grep -q '^COMPOSE_OVERLAYS=' "$file" 2> /dev/null || return 0
    local tmp=""
    tmp=$(mktemp "$(dirname "$file")/.nukelab-env-overlays.XXXXXX") || return 1
    if ! NUKELAB_UPGRADE_OVERLAYS="$value" awk '
            BEGIN { value = ENVIRON["NUKELAB_UPGRADE_OVERLAYS"] }
            /^COMPOSE_OVERLAYS=/ {
                if (value != "__UNSET__") print "COMPOSE_OVERLAYS=" value
                next
            }
            { print }
        ' "$file" > "$tmp"; then
        rm -f "$tmp"
        return 1
    fi
    chmod --reference="$file" "$tmp" 2> /dev/null || chmod 600 "$tmp" 2> /dev/null || true
    mv "$tmp" "$file"
}

_upgrade_resolve_path() {
    local path="$1"
    case "$path" in
        /*) printf '%s\n' "$path" ;;
        *) printf '%s/%s\n' "$DIR" "$path" ;;
    esac
}

_upgrade_path_relative_to_record() {
    local path="$1"
    case "$path" in
        "$_UPGRADE_RECORD_DIR"/*) printf '%s\n' "${path#"$_UPGRADE_RECORD_DIR"/}" ;;
        *) return 1 ;;
    esac
}

_upgrade_config_files_from_compose() {
    local -a files=()
    local i entry resolved
    if [ ${#COMPOSE_ARGS[@]} -gt 0 ]; then
        for ((i = 0; i < ${#COMPOSE_ARGS[@]}; i++)); do
            entry="${COMPOSE_ARGS[$i]}"
            case "$entry" in
                -f | --file)
                    if [ $((i + 1)) -lt ${#COMPOSE_ARGS[@]} ]; then
                        resolved=$(_upgrade_resolve_path "${COMPOSE_ARGS[$((i + 1))]}")
                        files+=("$resolved")
                        i=$((i + 1))
                    fi
                    ;;
                --file=*)
                    resolved=$(_upgrade_resolve_path "${entry#*=}")
                    files+=("$resolved")
                    ;;
            esac
        done
    fi
    if [ ${#files[@]} -eq 0 ] && [ -n "${COMPOSE_FILE:-}" ]; then
        files+=("$(_upgrade_resolve_path "$COMPOSE_FILE")")
    fi
    [ ${#files[@]} -gt 0 ] || files+=("$(_upgrade_resolve_path "compose.yml")")
    local seen=" " file
    for file in "${files[@]}"; do
        case "$seen" in
            *" ${file} "*) continue ;;
        esac
        seen="${seen}${file} "
        printf '%s\n' "$file"
    done
}

_upgrade_builtin_config_file() {
    local base
    base="$(basename "$1")"
    case "$base" in
        compose.yml | compose.pgbouncer.yml | compose.monitoring.yml | \
            compose.monitoring-pgbouncer.yml | compose.alertmanager.yml | \
            compose.tracing.yml | .nukelab-dev-compose.yml)
            return 0
            ;;
    esac
    return 1
}

_upgrade_overlay_files_from_compose() {
    local -a files=()
    local -a _overlay_tokens=()
    local raw="${COMPOSE_OVERLAYS:-}"
    local token resolved
    if [ -n "$raw" ]; then
        read -ra _overlay_tokens <<< "$raw"
        for token in "${_overlay_tokens[@]}"; do
            [ -n "$token" ] || continue
            resolved=$(_upgrade_resolve_path "$token")
            files+=("$resolved")
        done
    fi
    local file
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        _upgrade_builtin_config_file "$file" && continue
        files+=("$file")
    done < <(_upgrade_config_files_from_compose)
    local seen=" " entry
    for entry in "${files[@]}"; do
        case "$seen" in
            *" ${entry} "*) continue ;;
        esac
        seen="${seen}${entry} "
        printf '%s\n' "$entry"
    done
}

_upgrade_image_digest() {
    local image_id="$1" ref="$2" digests="" line repo=""
    case "$ref" in
        *"@sha256:"*)
            printf '%s\n' "${ref#*@}"
            return 0
            ;;
    esac
    if [ -n "$image_id" ]; then
        digests=$(_upgrade_engine 15 image inspect "$image_id" \
            --format '{{range .RepoDigests}}{{println .}}{{end}}' 2> /dev/null < /dev/null || true)
    fi
    if [ -n "$digests" ]; then
        case "$ref" in
            */*) repo="${ref%:*}" ;;
        esac
        while IFS= read -r line; do
            line="${line#"${line%%[![:space:]]*}"}"
            line="${line%"${line##*[![:space:]]}"}"
            case "$line" in
                *"@sha256:"*)
                    if [ -z "$repo" ] || [ "${line%@*}" = "$repo" ]; then
                        printf '%s\n' "${line#*@}"
                        return 0
                    fi
                    ;;
            esac
        done <<< "$digests"
        while IFS= read -r line; do
            case "$line" in
                *"@sha256:"*)
                    printf '%s\n' "${line#*@}"
                    return 0
                    ;;
            esac
        done <<< "$digests"
    fi
    return 1
}

# Read the baked APP_VERSION from a running backend image/container.
_upgrade_running_image_app_version() {
    local image_id="$1" container_id="$2" envs=""
    if [ -n "$image_id" ]; then
        envs=$(_upgrade_engine 15 image inspect "$image_id" \
            --format '{{range .Config.Env}}{{println .}}{{end}}' 2> /dev/null < /dev/null || true)
    fi
    if [ -z "$envs" ] && [ -n "$container_id" ]; then
        envs=$(_upgrade_engine 15 inspect "$container_id" \
            --format '{{range .Config.Env}}{{println .}}{{end}}' 2> /dev/null < /dev/null || true)
    fi
    [ -n "$envs" ] || return 0
    awk -F= '
        $1 == "APP_VERSION" {
            value = substr($0, index($0, "=") + 1)
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            if (value != "") {
                print value
                exit
            }
        }
    ' <<< "$envs"
}

# Capture the active Compose file list, overlay bundle inputs, and hashes.
_upgrade_capture_previous_config() {
    _UPGRADE_PREV_CONFIG_FILES=()
    _UPGRADE_PREV_OVERLAY_FILES=()
    local file
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        _UPGRADE_PREV_CONFIG_FILES+=("$file")
    done < <(_upgrade_config_files_from_compose)
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        _UPGRADE_PREV_OVERLAY_FILES+=("$file")
    done < <(_upgrade_overlay_files_from_compose)

    if [ -z "${COMPOSE_OVERLAYS:-}" ]; then
        local active_env=""
        active_env=$(_upgrade_active_env_file)
        if [ -f "$active_env" ]; then
            _UPGRADE_PREVIOUS_COMPOSE_OVERLAYS=$(_upgrade_read_env_pin COMPOSE_OVERLAYS "$active_env")
        else
            _UPGRADE_PREVIOUS_COMPOSE_OVERLAYS=""
        fi
    else
        _UPGRADE_PREVIOUS_COMPOSE_OVERLAYS="$COMPOSE_OVERLAYS"
    fi
    _UPGRADE_PREVIOUS_CONFIG_COUNT=${#_UPGRADE_PREV_CONFIG_FILES[@]}
    _UPGRADE_PREVIOUS_CONFIG_FILES="${_UPGRADE_PREV_CONFIG_FILES[*]:-}"
    _UPGRADE_LEGACY_WORKER_SESSION_OVERLAY=""
    local overlay base
    for overlay in "${_UPGRADE_PREV_OVERLAY_FILES[@]}"; do
        base="$(basename "$overlay")"
        case "$base" in
            *worker-session*)
                _UPGRADE_LEGACY_WORKER_SESSION_OVERLAY="$overlay"
                ;;
        esac
    done
}

# Redact literal secret-like values when copying an overlay into the record.
# Environment references (${VAR}) are kept so the snapshot remains useful.
_upgrade_redact_overlay() {
    local src="$1" dst="$2"
    local line out prefix key value sensitive
    local redacted=false
    local tmp="${dst}.tmp.$$"
    : > "$tmp" || return 1
    while IFS= read -r line || [ -n "$line" ]; do
        out="$line"
        if [[ "$line" =~ ^([[:space:]]*(-[[:space:]]*)?)([A-Za-z_][A-Za-z0-9_]*)([[:space:]]*[:=][[:space:]]*)(.*)$ ]]; then
            prefix="${BASH_REMATCH[1]}${BASH_REMATCH[3]}${BASH_REMATCH[4]}"
            key="${BASH_REMATCH[3]}"
            value="${BASH_REMATCH[5]}"
            sensitive=false
            case "${key^^}" in
                *SECRET* | *PASSWORD* | *PASSWD* | *TOKEN* | *CREDENTIAL* | *PRIVATE_KEY* | *API_KEY*)
                    sensitive=true
                    ;;
            esac
            case "${key^^}" in
                *DIR | *PATH | *FILE | *URL | *NAME | *ENABLED | *POLICY | *TAG | *VERSION)
                    sensitive=false
                    ;;
            esac
            if $sensitive && [ -n "$value" ]; then
                case "$value" in
                    *'$'*)
                        ;;
                    true | false | null | "~" | '""' | "''")
                        ;;
                    *)
                        out="${prefix}__REDACTED__"
                        redacted=true
                        ;;
                esac
            fi
        fi
        printf '%s\n' "$out" >> "$tmp" || return 1
    done < "$src"
    chmod 600 "$tmp" 2> /dev/null || true
    mv "$tmp" "$dst" || return 1
    chmod 600 "$dst" 2> /dev/null || true
    if $redacted; then
        printf 'true\n'
    else
        printf 'false\n'
    fi
}

_upgrade_sha256_string() {
    printf '%s' "$1" | sha256sum | awk '{print $1}'
}

# Snapshot active overlays, config hashes, and previous identities into the
# private record directory. Never stores secret values.
_upgrade_snapshot_previous_bundle() {
    [ -n "$_UPGRADE_RECORD_DIR" ] && [ -d "$_UPGRADE_RECORD_DIR" ] || return 0
    local overlay_dir="$_UPGRADE_RECORD_DIR/overlays"
    mkdir -p "$overlay_dir" || return 1
    chmod 700 "$overlay_dir" 2> /dev/null || true

    local manifest="$overlay_dir/manifest.env"
    local tmp_manifest="${manifest}.tmp.$$"
    local config_manifest="$_UPGRADE_RECORD_DIR/config-manifest.env"
    local tmp_config="${config_manifest}.tmp.$$"
    local count=0 source rel snapshot original_sha snapshot_sha redacted mode index=0
    : > "$tmp_manifest" || return 1
    chmod 600 "$tmp_manifest" 2> /dev/null || true

    for source in "${_UPGRADE_PREV_OVERLAY_FILES[@]:-}"; do
        [ -n "$source" ] || continue
        if [ ! -f "$source" ]; then
            {
                printf 'OVERLAY_%d_SOURCE=%s\n' "$index" "$source"
                printf 'OVERLAY_%d_MISSING=true\n' "$index"
            } >> "$tmp_manifest" || return 1
            index=$((index + 1))
            count=$((count + 1))
            continue
        fi
        original_sha=$(sha256sum "$source" 2> /dev/null | awk '{print $1}')
        local base
        base="$(basename "$source")"
        base="${base//[^A-Za-z0-9._-]/_}"
        snapshot="$overlay_dir/$(printf '%02d' "$index")-${base}"
        redacted=$(_upgrade_redact_overlay "$source" "$snapshot") || return 1
        snapshot_sha=$(sha256sum "$snapshot" 2> /dev/null | awk '{print $1}')
        mode=$(stat -c '%a' "$source" 2> /dev/null || printf '600')
        rel=$(_upgrade_path_relative_to_record "$snapshot" || printf '%s' "$snapshot")
        {
            printf 'OVERLAY_%d_SOURCE=%s\n' "$index" "$source"
            printf 'OVERLAY_%d_SNAPSHOT=%s\n' "$index" "$rel"
            printf 'OVERLAY_%d_SHA256=%s\n' "$index" "$original_sha"
            printf 'OVERLAY_%d_SNAPSHOT_SHA256=%s\n' "$index" "$snapshot_sha"
            printf 'OVERLAY_%d_REDACTED=%s\n' "$index" "$redacted"
            printf 'OVERLAY_%d_MODE=%s\n' "$index" "$mode"
        } >> "$tmp_manifest" || return 1
        index=$((index + 1))
        count=$((count + 1))
    done
    {
        printf 'OVERLAY_COUNT=%s\n' "$count"
        cat "$tmp_manifest"
    } > "${tmp_manifest}.final" || return 1
    rm -f "$tmp_manifest"
    chmod 600 "${tmp_manifest}.final" 2> /dev/null || true
    mv "${tmp_manifest}.final" "$manifest" || return 1

    {
        printf 'CONFIG_COUNT=%s\n' "${#_UPGRADE_PREV_CONFIG_FILES[@]}"
        local ci=0 cfile csha coverlay
        for cfile in "${_UPGRADE_PREV_CONFIG_FILES[@]:-}"; do
            [ -n "$cfile" ] || continue
            csha=$(sha256sum "$cfile" 2> /dev/null | awk '{print $1}')
            [ -n "$csha" ] || csha="missing"
            coverlay=false
            local over
            for over in "${_UPGRADE_PREV_OVERLAY_FILES[@]:-}"; do
                if [ "$over" = "$cfile" ]; then
                    coverlay=true
                    break
                fi
            done
            printf 'CONFIG_%d_PATH=%s\n' "$ci" "$cfile"
            printf 'CONFIG_%d_SHA256=%s\n' "$ci" "$csha"
            printf 'CONFIG_%d_OVERLAY=%s\n' "$ci" "$coverlay"
            ci=$((ci + 1))
        done
    } > "$tmp_config" || return 1
    chmod 600 "$tmp_config" 2> /dev/null || true
    mv "$tmp_config" "$config_manifest" || return 1

    _UPGRADE_OVERLAY_MANIFEST_PATH="overlays/manifest.env"
    _UPGRADE_OVERLAY_MANIFEST_SHA256=$(sha256sum "$manifest" 2> /dev/null | awk '{print $1}')
    _UPGRADE_CONFIG_MANIFEST_PATH="config-manifest.env"
    _UPGRADE_CONFIG_MANIFEST_SHA256=$(sha256sum "$config_manifest" 2> /dev/null | awk '{print $1}')
    return 0
}

# Read-only capture of previous-release identity from running containers,
# rendered/effective config, and env pins. Records pin disagreements.
_upgrade_capture_previous_state() {
    _upgrade_capture_identities
    _UPGRADE_PREVIOUS_BACKEND_APP_VERSION=$(_upgrade_running_image_app_version "$_UPGRADE_PREV_BACKEND_IMAGE_ID" "$_UPGRADE_PREV_BACKEND_CONTAINER_ID")
    _UPGRADE_PREV_BACKEND_DIGEST=$(_upgrade_image_digest "$_UPGRADE_PREV_BACKEND_IMAGE_ID" "$_UPGRADE_PREV_BACKEND_REF" || true)
    _UPGRADE_PREV_FRONTEND_DIGEST=$(_upgrade_image_digest "$_UPGRADE_PREV_FRONTEND_IMAGE_ID" "$_UPGRADE_PREV_FRONTEND_REF" || true)
    _UPGRADE_PREV_WORKER_DIGEST=$(_upgrade_image_digest "$_UPGRADE_PREV_WORKER_IMAGE_ID" "$_UPGRADE_PREV_WORKER_REF" || true)
    _UPGRADE_PREV_BEAT_DIGEST=$(_upgrade_image_digest "$_UPGRADE_PREV_BEAT_IMAGE_ID" "$_UPGRADE_PREV_BEAT_REF" || true)
    _UPGRADE_PREV_RENDERED_BACKEND_REF=$(_upgrade_service_image backend 2> /dev/null || true)
    _UPGRADE_PREV_RENDERED_FRONTEND_REF=$(_upgrade_service_image frontend 2> /dev/null || true)
    _UPGRADE_PREV_RENDERED_WORKER_REF=$(_upgrade_service_image celery-worker 2> /dev/null || true)
    _UPGRADE_PREV_RENDERED_BEAT_REF=$(_upgrade_service_image celery-beat 2> /dev/null || true)
    if [ -n "$_UPGRADE_PREV_RENDERED_BACKEND_REF" ] && [ -n "$_UPGRADE_PREV_BACKEND_REF" ] \
        && [ "$_UPGRADE_PREV_RENDERED_BACKEND_REF" != "$_UPGRADE_PREV_BACKEND_REF" ]; then
        _upgrade_log "WARNING: rendered backend image ${_UPGRADE_PREV_RENDERED_BACKEND_REF} differs from the running container ref ${_UPGRADE_PREV_BACKEND_REF}; recording the running identity as previous."
    fi

    local file
    file="$(_upgrade_active_env_file)"
    local from_file_version from_file_tag
    from_file_version=$(_upgrade_read_env_pin NUKELAB_VERSION "$file")
    from_file_tag=$(_upgrade_read_env_pin NUKELAB_IMAGE_TAG "$file")
    if [ -n "$from_file_version" ]; then
        _UPGRADE_PREVIOUS_ENV_PIN_VERSION="$from_file_version"
    elif [ -n "${NUKELAB_VERSION:-}" ]; then
        _UPGRADE_PREVIOUS_ENV_PIN_VERSION="$NUKELAB_VERSION"
    else
        _UPGRADE_PREVIOUS_ENV_PIN_VERSION="__UNSET__"
    fi
    if [ -n "$from_file_tag" ]; then
        _UPGRADE_PREVIOUS_ENV_PIN_IMAGE_TAG="$from_file_tag"
    elif [ -n "${NUKELAB_IMAGE_TAG:-}" ]; then
        _UPGRADE_PREVIOUS_ENV_PIN_IMAGE_TAG="$NUKELAB_IMAGE_TAG"
    else
        _UPGRADE_PREVIOUS_ENV_PIN_IMAGE_TAG="__UNSET__"
    fi

    local running_ref="$_UPGRADE_PREV_BACKEND_REF"
    local running_tag=""
    if [ -n "$running_ref" ]; then
        case "$running_ref" in
            *@*) ;;
            *)
                local last="${running_ref##*/}"
                if [[ "$last" == *:* ]]; then
                    running_tag="${last##*:}"
                fi
                ;;
        esac
    fi
    local running_version="${_UPGRADE_PREVIOUS_BACKEND_APP_VERSION#v}"
    if [ -z "$running_version" ] && [[ "$running_tag" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+ ]]; then
        running_version="${running_tag#v}"
    fi

    local pin_version="${_UPGRADE_PREVIOUS_ENV_PIN_VERSION}"
    local pin_tag="${_UPGRADE_PREVIOUS_ENV_PIN_IMAGE_TAG}"
    local agree=true
    local prev_version="$pin_version"
    local prev_tag="$pin_tag"
    if [ -n "$running_version" ]; then
        _UPGRADE_PREVIOUS_VERSION_SOURCE="running-backend"
        if [ "$pin_version" != "__UNSET__" ] && [ "${pin_version#v}" != "$running_version" ]; then
            agree=false
        fi
        if [ "$pin_tag" != "__UNSET__" ] && [ "$pin_tag" != "$running_version" ] \
            && [ "${pin_tag#v}" != "$running_version" ] \
            && { [ -z "$running_tag" ] || [ "$pin_tag" != "$running_tag" ]; }; then
            agree=false
        fi
        prev_version="$running_version"
        if [ -n "$running_tag" ] && [ "$running_tag" != "latest" ]; then
            prev_tag="$running_tag"
        else
            prev_tag="$running_version"
        fi
    elif [ -n "$running_tag" ] && [ "$running_tag" != "latest" ]; then
        _UPGRADE_PREVIOUS_VERSION_SOURCE="running-ref"
        if [ "$pin_tag" != "__UNSET__" ] && [ "$pin_tag" != "$running_tag" ]; then
            agree=false
        fi
        prev_tag="$running_tag"
        if [ -n "$prev_version" ] && [ "$prev_version" != "__UNSET__" ] && [[ "$pin_version" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+ ]]; then
            agree=false
        fi
        if [ "$prev_version" = "__UNSET__" ] || [ -z "$prev_version" ]; then
            prev_version="$running_tag"
        fi
    else
        _UPGRADE_PREVIOUS_VERSION_SOURCE="env-pin"
    fi
    [ -n "$prev_version" ] || prev_version="__UNSET__"
    [ -n "$prev_tag" ] || prev_tag="__UNSET__"
    _UPGRADE_PREVIOUS_NUKELAB_VERSION="$prev_version"
    _UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG="$prev_tag"
    _UPGRADE_PREVIOUS_ENV_PINS_AGREE="$agree"
    if ! $agree; then
        _upgrade_log "WARNING: active env pins disagree with the running previous release (env_pin_version=${pin_version} env_pin_image_tag=${pin_tag} running_version=${running_version:-unknown} running_ref=${running_ref:-unknown}); recording the running identity as previous."
    fi
    if [ -n "$_UPGRADE_PREVIOUS_BACKEND_APP_VERSION" ]; then
        _upgrade_log "Captured running previous backend APP_VERSION=${_UPGRADE_PREVIOUS_BACKEND_APP_VERSION} ref=${running_ref:-unknown} source=${_UPGRADE_PREVIOUS_VERSION_SOURCE}."
    fi
    _upgrade_capture_previous_config
    if [ -n "$_UPGRADE_LEGACY_WORKER_SESSION_OVERLAY" ]; then
        _upgrade_log "WARNING: legacy worker-session overlay is active: ${_UPGRADE_LEGACY_WORKER_SESSION_OVERLAY}; release Compose already supplies SESSION_SECRET to backend/worker/Beat. Remove it manually after worker heartbeat and Beat verification."
    fi
    _UPGRADE_PREVIOUS_CAPTURED=true
}

_upgrade_capture_previous_pins() {
    _upgrade_capture_previous_state
}

_upgrade_manifest_path() {
    local path="$1"
    case "$path" in
        "") return 1 ;;
        /*) printf '%s\n' "$path" ;;
        *) printf '%s/%s\n' "$_UPGRADE_RECORD_DIR" "$path" ;;
    esac
}

_upgrade_verify_manifest_file() {
    local label="$1" path="$2" expected="$3"
    local resolved
    resolved=$(_upgrade_manifest_path "$path") || {
        _upgrade_log "ERROR: recorded ${label} manifest path is missing."
        return 1
    }
    if [ ! -f "$resolved" ]; then
        _upgrade_log "ERROR: recorded ${label} manifest is missing: ${resolved}."
        return 1
    fi
    if [ -n "$expected" ]; then
        local observed
        observed=$(sha256sum "$resolved" 2> /dev/null | awk '{print $1}')
        if [ "$observed" != "$expected" ]; then
            _upgrade_log "ERROR: recorded ${label} manifest hash mismatch (recorded=${expected} observed=${observed:-none})."
            return 1
        fi
    fi
    return 0
}

_upgrade_verify_record_snapshot() {
    local rc=0
    if [ -n "$_UPGRADE_OVERLAY_MANIFEST_PATH" ]; then
        if ! _upgrade_verify_manifest_file overlay "$_UPGRADE_OVERLAY_MANIFEST_PATH" "$_UPGRADE_OVERLAY_MANIFEST_SHA256"; then
            rc=1
        else
            local manifest
            manifest=$(_upgrade_manifest_path "$_UPGRADE_OVERLAY_MANIFEST_PATH")
            local count i source snapshot snap_path expected observed
            count=$(sed -n 's/^OVERLAY_COUNT=//p' "$manifest" | head -n 1)
            [[ "$count" =~ ^[0-9]+$ ]] || count=0
            for ((i = 0; i < count; i++)); do
                source=$(sed -n "s/^OVERLAY_${i}_SOURCE=//p" "$manifest" | head -n 1)
                snapshot=$(sed -n "s/^OVERLAY_${i}_SNAPSHOT=//p" "$manifest" | head -n 1)
                expected=$(sed -n "s/^OVERLAY_${i}_SNAPSHOT_SHA256=//p" "$manifest" | head -n 1)
                local missing
                missing=$(sed -n "s/^OVERLAY_${i}_MISSING=//p" "$manifest" | head -n 1)
                if [ "$missing" = "true" ]; then
                    continue
                fi
                snap_path=$(_upgrade_manifest_path "$snapshot") || snap_path=""
                if [ -z "$snap_path" ] || [ ! -f "$snap_path" ]; then
                    _upgrade_log "ERROR: recorded overlay snapshot for ${source:-index $i} is missing."
                    rc=1
                    continue
                fi
                observed=$(sha256sum "$snap_path" 2> /dev/null | awk '{print $1}')
                if [ "$observed" != "$expected" ]; then
                    _upgrade_log "ERROR: recorded overlay snapshot hash mismatch for ${source:-index $i} (recorded=${expected:-none} observed=${observed:-none})."
                    rc=1
                fi
            done
        fi
    fi
    if [ -n "$_UPGRADE_CONFIG_MANIFEST_PATH" ]; then
        if ! _upgrade_verify_manifest_file config "$_UPGRADE_CONFIG_MANIFEST_PATH" "$_UPGRADE_CONFIG_MANIFEST_SHA256"; then
            rc=1
        fi
    fi
    return "$rc"
}

_upgrade_restore_previous_bundle() {
    if ! _upgrade_verify_record_snapshot; then
        _upgrade_log "ERROR: recorded previous overlay/config snapshot failed verification; refusing rollback."
        return 1
    fi
    local restored=0
    if [ -n "$_UPGRADE_OVERLAY_MANIFEST_PATH" ]; then
        local manifest
        manifest=$(_upgrade_manifest_path "$_UPGRADE_OVERLAY_MANIFEST_PATH")
        local count i source snapshot expected redacted missing mode snap_path current_sha tmp
        count=$(sed -n 's/^OVERLAY_COUNT=//p' "$manifest" | head -n 1)
        [[ "$count" =~ ^[0-9]+$ ]] || count=0
        # Validate every snapshot before mutating any active overlay file.
        for ((i = 0; i < count; i++)); do
            source=$(sed -n "s/^OVERLAY_${i}_SOURCE=//p" "$manifest" | head -n 1)
            snapshot=$(sed -n "s/^OVERLAY_${i}_SNAPSHOT=//p" "$manifest" | head -n 1)
            redacted=$(sed -n "s/^OVERLAY_${i}_REDACTED=//p" "$manifest" | head -n 1)
            missing=$(sed -n "s/^OVERLAY_${i}_MISSING=//p" "$manifest" | head -n 1)
            if [ "$missing" = "true" ] || [ -z "$source" ]; then
                continue
            fi
            if [ "$redacted" = "true" ]; then
                _upgrade_log "ERROR: recorded overlay snapshot for ${source} is redacted; restore its secret value manually before rollback."
                return 1
            fi
            snap_path=$(_upgrade_manifest_path "$snapshot") || snap_path=""
            [ -n "$snap_path" ] && [ -f "$snap_path" ] || {
                _upgrade_log "ERROR: recorded overlay snapshot for ${source} is unavailable."
                return 1
            }
        done
        for ((i = 0; i < count; i++)); do
            source=$(sed -n "s/^OVERLAY_${i}_SOURCE=//p" "$manifest" | head -n 1)
            snapshot=$(sed -n "s/^OVERLAY_${i}_SNAPSHOT=//p" "$manifest" | head -n 1)
            expected=$(sed -n "s/^OVERLAY_${i}_SHA256=//p" "$manifest" | head -n 1)
            redacted=$(sed -n "s/^OVERLAY_${i}_REDACTED=//p" "$manifest" | head -n 1)
            missing=$(sed -n "s/^OVERLAY_${i}_MISSING=//p" "$manifest" | head -n 1)
            mode=$(sed -n "s/^OVERLAY_${i}_MODE=//p" "$manifest" | head -n 1)
            if [ "$missing" = "true" ] || [ -z "$source" ]; then
                continue
            fi
            if [ "$redacted" = "true" ]; then
                _upgrade_log "ERROR: recorded overlay snapshot for ${source} is redacted; restore its secret value manually before rollback."
                return 1
            fi
            snap_path=$(_upgrade_manifest_path "$snapshot") || snap_path=""
            current_sha=""
            [ -f "$source" ] && current_sha=$(sha256sum "$source" 2> /dev/null | awk '{print $1}')
            if [ "$current_sha" = "$expected" ]; then
                continue
            fi
            local dir
            dir=$(dirname "$source")
            tmp=$(mktemp "${dir}/.nukelab-overlay-restore.XXXXXX") || {
                _upgrade_log "ERROR: could not prepare restore for overlay ${source}."
                return 1
            }
            if ! cp "$snap_path" "$tmp"; then
                rm -f "$tmp"
                _upgrade_log "ERROR: could not restore overlay ${source}."
                return 1
            fi
            chmod "${mode:-600}" "$tmp" 2> /dev/null || chmod 600 "$tmp" 2> /dev/null || true
            if ! mv "$tmp" "$source"; then
                rm -f "$tmp"
                _upgrade_log "ERROR: could not replace overlay ${source} during restore."
                return 1
            fi
            _upgrade_log "Restored previous overlay file: ${source}"
            restored=$((restored + 1))
        done
    fi
    if ! _upgrade_apply_pins "$_UPGRADE_PREVIOUS_NUKELAB_VERSION" "$_UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG" true; then
        _upgrade_log "ERROR: could not restore previous env pins from the record."
        return 1
    fi
    if [ -n "$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS" ] && [ "$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS" != "__UNSET__" ]; then
        export COMPOSE_OVERLAYS="$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS"
        _upgrade_edit_env_overlays "$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS" || return 1
    elif [ "$_UPGRADE_PREVIOUS_CAPTURED" = "true" ] || [ "$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS" = "__UNSET__" ]; then
        unset COMPOSE_OVERLAYS
        _upgrade_edit_env_overlays "__UNSET__" || return 1
    fi
    if [ -n "$_UPGRADE_CONFIG_MANIFEST_PATH" ]; then
        local config_manifest
        config_manifest=$(_upgrade_manifest_path "$_UPGRADE_CONFIG_MANIFEST_PATH") || config_manifest=""
        if [ -f "$config_manifest" ]; then
            local ccount ci cpath
            ccount=$(sed -n 's/^CONFIG_COUNT=//p' "$config_manifest" | head -n 1)
            [[ "$ccount" =~ ^[0-9]+$ ]] || ccount=0
            local -a restored_args=()
            for ((ci = 0; ci < ccount; ci++)); do
                cpath=$(sed -n "s/^CONFIG_${ci}_PATH=//p" "$config_manifest" | head -n 1)
                if [ -n "$cpath" ]; then
                    restored_args+=(-f "$cpath")
                fi
            done
            if [ ${#restored_args[@]} -gt 0 ]; then
                COMPOSE_ARGS=("${restored_args[@]}")
            fi
        fi
    fi
    _UPGRADE_RENDERED_CONFIG=""
    _UPGRADE_ROLLBACK_OVERLAYS_RESTORED=true
    _upgrade_log "Restored recorded previous overlay/config state (${restored} file(s) rewritten)."
    return 0
}

_upgrade_file_service_image() {
    local file="$1" service="$2"
    [ -f "$file" ] || return 1
    awk -v svc="$service" '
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
            if (current == svc) {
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
                            print value
                            exit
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

_upgrade_service_image_source() {
    local service="$1" file last=""
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        if [ -n "$(_upgrade_file_service_image "$file" "$service" 2> /dev/null)" ]; then
            last="$file"
        fi
    done < <(_upgrade_config_files_from_compose)
    [ -n "$last" ] || return 1
    printf '%s\n' "$last"
}

_upgrade_rollback_check_schema() {
    local live=""
    live=$(_upgrade_current_revision)
    if [ -n "$_UPGRADE_PRE_REVISION" ] && [ -n "$_UPGRADE_POST_MIGRATE_REVISION" ] \
        && [ "$_UPGRADE_PRE_REVISION" != "$_UPGRADE_POST_MIGRATE_REVISION" ]; then
        _upgrade_log "ERROR: image-only rollback refused: schema changed during the upgrade (PRE_REVISION=${_UPGRADE_PRE_REVISION} POST_MIGRATE_REVISION=${_UPGRADE_POST_MIGRATE_REVISION}); restore the recorded checkpoint with './nukelabctl restore --yes --stamp ${_UPGRADE_PRE_REVISION} ${_UPGRADE_CHECKPOINT_PATH:-<checkpoint>}' instead."
        return 1
    fi
    if [ -n "$_UPGRADE_PRE_REVISION" ] && [ -n "$live" ] && [ "$live" != "$_UPGRADE_PRE_REVISION" ]; then
        _upgrade_log "ERROR: image-only rollback refused: live schema revision ${live} does not match recorded previous PRE_REVISION=${_UPGRADE_PRE_REVISION}; restore the recorded checkpoint instead."
        return 1
    fi
    return 0
}

_upgrade_check_rollback_candidate_overlays() {
    local -a tokens=()
    local ref
    for ref in "$_UPGRADE_CANDIDATE_BACKEND_REF" "$_UPGRADE_CANDIDATE_FRONTEND_REF"; do
        case "$ref" in
            *"@sha256:"*) tokens+=("${ref#*@}") ;;
            sha256:*) tokens+=("$ref") ;;
        esac
    done
    [ ${#tokens[@]} -gt 0 ] || return 0
    local file token
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        _upgrade_builtin_config_file "$file" && continue
        [ -f "$file" ] || continue
        for token in "${tokens[@]}"; do
            if grep -Fq -- "$token" "$file"; then
                _upgrade_log "ERROR: image-only rollback refused: overlay ${file} still pins candidate digest ${token}; restore the previous overlay from the record before rollback."
                return 1
            fi
        done
    done < <(_upgrade_config_files_from_compose)
    return 0
}

_upgrade_rollback_verify_effective_images() {
    if ! _upgrade_check_rollback_candidate_overlays; then
        return 1
    fi
    local -a services=(backend frontend celery-worker celery-beat)
    local -A prev_refs=(
        ["backend"]="$_UPGRADE_PREV_BACKEND_REF"
        ["frontend"]="$_UPGRADE_PREV_FRONTEND_REF"
        ["celery-worker"]="$_UPGRADE_PREV_WORKER_REF"
        ["celery-beat"]="$_UPGRADE_PREV_BEAT_REF"
    )
    local -A prev_ids=(
        ["backend"]="$_UPGRADE_PREV_BACKEND_IMAGE_ID"
        ["frontend"]="$_UPGRADE_PREV_FRONTEND_IMAGE_ID"
        ["celery-worker"]="$_UPGRADE_PREV_WORKER_IMAGE_ID"
        ["celery-beat"]="$_UPGRADE_PREV_BEAT_IMAGE_ID"
    )
    local service ref source prev_ref prev_id eff_id failed=false
    for service in "${services[@]}"; do
        ref=$(_upgrade_service_image "$service" || true)
        source=$(_upgrade_service_image_source "$service" || true)
        prev_ref="${prev_refs[$service]:-}"
        prev_id="${prev_ids[$service]:-}"
        if [ -z "$ref" ]; then
            _upgrade_log "ERROR: image-only rollback refused: effective image reference for ${service} is unavailable after restoring the recorded previous configuration."
            failed=true
            continue
        fi
        if [ -n "$prev_ref" ] && [ "$ref" != "$prev_ref" ]; then
            _upgrade_log "ERROR: image-only rollback refused: effective ${service} image ${ref} from ${source:-unknown} does not match recorded previous ${prev_ref}; an overlay still pins candidate digests or the configuration changed after capture."
            failed=true
            continue
        fi
        if [ -n "$prev_id" ]; then
            eff_id=$(_upgrade_engine 15 image inspect "$ref" --format '{{.Id}}' 2> /dev/null < /dev/null || true)
            if [ -n "$eff_id" ] && [ "$eff_id" != "$prev_id" ]; then
                _upgrade_log "ERROR: image-only rollback refused: effective ${service} image ${ref} from ${source:-unknown} resolves to ${eff_id}, recorded previous image ID is ${prev_id}; an overlay still pins candidate digests or the image tag moved."
                failed=true
            fi
        fi
    done
    if $failed; then
        return 1
    fi
    _UPGRADE_ROLLBACK_REFERENCE_VERIFIED=true
    _upgrade_log "Rollback image agreement verified: effective backend/frontend/worker/Beat references match the recorded previous images."
    return 0
}

_upgrade_resolve_releases() {
    if [ -n "$UPGRADE_TARGET_VERSION_OPT" ]; then
        _UPGRADE_TARGET_RELEASE="$UPGRADE_TARGET_VERSION_OPT"
    elif [ -n "${_UPGRADE_TARGET_RELEASE:-}" ]; then
        :
    else
        _UPGRADE_TARGET_RELEASE="$(_upgrade_checkout_version)"
    fi
    if [ -z "${_UPGRADE_TARGET_NUKELAB_VERSION:-}" ]; then
        _UPGRADE_TARGET_NUKELAB_VERSION="$_UPGRADE_TARGET_RELEASE"
    fi
    if [ -z "${_UPGRADE_TARGET_NUKELAB_IMAGE_TAG:-}" ]; then
        if [ -n "$UPGRADE_TARGET_IMAGE_TAG_OPT" ]; then
            _UPGRADE_TARGET_NUKELAB_IMAGE_TAG="$UPGRADE_TARGET_IMAGE_TAG_OPT"
        else
            _UPGRADE_TARGET_NUKELAB_IMAGE_TAG="$_UPGRADE_TARGET_RELEASE"
        fi
    fi
    if [ -n "$UPGRADE_EXPECTED_REVISION_OPT" ]; then
        _UPGRADE_EXPECTED_REVISION="$UPGRADE_EXPECTED_REVISION_OPT"
    fi
    if [ -n "$UPGRADE_PREVIOUS_VERSION_OPT" ]; then
        _UPGRADE_PREVIOUS_RELEASE="$UPGRADE_PREVIOUS_VERSION_OPT"
    elif [ -z "${_UPGRADE_PREVIOUS_RELEASE:-}" ]; then
        if [[ "${_UPGRADE_PREVIOUS_NUKELAB_VERSION:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]]; then
            _UPGRADE_PREVIOUS_RELEASE="$_UPGRADE_PREVIOUS_NUKELAB_VERSION"
        elif [[ "${_UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG:-}" =~ ^[0-9]+\.[0-9]+\.[0-9]+ ]]; then
            _UPGRADE_PREVIOUS_RELEASE="$_UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG"
        else
            _UPGRADE_PREVIOUS_RELEASE="$(_upgrade_checkout_version)"
        fi
    fi
}

# ─── Read-only probes (revision, maintenance, identities) ──────────────────

_upgrade_current_revision() {
    local rev=""
    rev=$(_upgrade_compose 30 exec -T postgres \
        psql -U "${DATABASE_USER:-nukelab}" -d "${DATABASE_NAME:-nukelab}" \
        -t -A -v ON_ERROR_STOP=1 \
        -c "SELECT version_num FROM alembic_version LIMIT 1" 2> /dev/null < /dev/null | tr -d '[:space:]' || true)
    printf '%s\n' "$rev"
}

_upgrade_maintenance_value() {
    local value=""
    value=$(_upgrade_compose 30 exec -T postgres \
        psql -U "${DATABASE_USER:-nukelab}" -d "${DATABASE_NAME:-nukelab}" \
        -t -A -v ON_ERROR_STOP=1 \
        -c "SELECT value FROM system_settings WHERE key = 'maintenance_mode' LIMIT 1" 2> /dev/null < /dev/null | tr -d '[:space:]' || true)
    printf '%s\n' "$value"
}

_upgrade_service_container_id() {
    local service="$1" cid=""
    cid=$(_upgrade_compose 30 ps -q "$service" 2> /dev/null < /dev/null | head -n 1 || true)
    printf '%s\n' "$cid"
}

# Capture container ID / image ID / image ref for one service into the
# three variables named by the remaining arguments (namerefs).
_upgrade_capture_identity() {
    local service="$1"
    local -n _cid_ref="$2"
    local -n _image_ref="$3"
    local -n _ref_ref="$4"
    _cid_ref=""
    _image_ref=""
    _ref_ref=""
    local cid=""
    cid=$(_upgrade_service_container_id "$service")
    [ -n "$cid" ] || return 0
    _cid_ref="$cid"
    local inspected=""
    inspected=$(_upgrade_engine 30 inspect "$cid" \
        --format '{{.Image}}|{{.Config.Image}}' 2> /dev/null < /dev/null || true)
    local image_id="" ref=""
    IFS='|' read -r image_id ref <<< "$inspected"
    _image_ref="${image_id:-}"
    _ref_ref="${ref:-}"
    return 0
}

_upgrade_config_services() {
    _upgrade_compose 30 config --services 2> /dev/null < /dev/null || true
}

_upgrade_has_pgbouncer() {
    _upgrade_config_services | grep -qx pgbouncer
}

_upgrade_capture_identities() {
    _upgrade_capture_identity backend _UPGRADE_PREV_BACKEND_CONTAINER_ID _UPGRADE_PREV_BACKEND_IMAGE_ID _UPGRADE_PREV_BACKEND_REF
    _upgrade_capture_identity frontend _UPGRADE_PREV_FRONTEND_CONTAINER_ID _UPGRADE_PREV_FRONTEND_IMAGE_ID _UPGRADE_PREV_FRONTEND_REF
    _upgrade_capture_identity celery-worker _UPGRADE_PREV_WORKER_CONTAINER_ID _UPGRADE_PREV_WORKER_IMAGE_ID _UPGRADE_PREV_WORKER_REF
    _upgrade_capture_identity celery-beat _UPGRADE_PREV_BEAT_CONTAINER_ID _UPGRADE_PREV_BEAT_IMAGE_ID _UPGRADE_PREV_BEAT_REF
    _upgrade_capture_identity postgres _UPGRADE_DATA_POSTGRES_CONTAINER_ID _tmp_image _tmp_ref
    _upgrade_capture_identity redis _UPGRADE_DATA_REDIS_CONTAINER_ID _tmp_image _tmp_ref
    if _upgrade_has_pgbouncer; then
        _upgrade_capture_identity pgbouncer _UPGRADE_DATA_PGBOUNCER_CONTAINER_ID _tmp_image _tmp_ref
    fi
}

# ─── Rendered config helpers + candidate verification ──────────────────────

_upgrade_render_config() {
    if [ -n "$_UPGRADE_RENDERED_CONFIG" ]; then
        return 0
    fi
    local rendered=""
    if ! rendered=$(_upgrade_compose 30 config 2> /dev/null < /dev/null); then
        return 1
    fi
    [ -n "$rendered" ] || return 1
    _UPGRADE_RENDERED_CONFIG="$rendered"
    return 0
}

_upgrade_service_block() {
    local service="$1"
    _upgrade_render_config || return 1
    awk -v svc="$service" '
        index($0, "  " svc ":") == 1 { found = 1; next }
        found && /^  [A-Za-z0-9_.-]+:/ { exit }
        found { print }
    ' <<< "$_UPGRADE_RENDERED_CONFIG"
}

_upgrade_service_image() {
    local service="$1" block=""
    block=$(_upgrade_service_block "$service") || return 1
    [ -n "$block" ] || return 1
    awk '
        /^    image:[[:space:]]*/ {
            sub(/^    image:[[:space:]]*/, "")
            print
            exit
        }
    ' <<< "$block"
}

_upgrade_service_env_value() {
    local service="$1" key="$2" block=""
    block=$(_upgrade_service_block "$service") || return 1
    awk -v key="$key" '
        index($0, "      " key ":") == 1 {
            value = substr($0, length("      " key ":") + 1)
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            if (value ~ /^".*"$/) value = substr(value, 2, length(value) - 2)
            print value
            exit
        }
    ' <<< "$block"
}

_upgrade_ref_is_pinned() {
    local ref="$1" last=""
    case "$ref" in
        *"@sha256:"*) return 0 ;;
    esac
    last="${ref##*/}"
    [[ "$last" == *:* ]] || return 1
    [ "${last##*:}" != "latest" ]
}

# Verify the effective config renders and every pinned candidate image is
# present locally. Read-only; records candidate backend/frontend identity.
_upgrade_verify_candidate() {
    if ! _upgrade_compose 30 config --quiet > /dev/null 2>&1 < /dev/null; then
        _upgrade_log "ERROR: candidate configuration does not render; refusing to continue."
        return 1
    fi
    local -a services=(backend frontend celery-worker celery-beat)
    local -a missing=()
    local service ref image_id
    for service in "${services[@]}"; do
        if ! ref=$(_upgrade_service_image "$service") || [ -z "$ref" ]; then
            _upgrade_log "ERROR: could not read the effective image reference for ${service}."
            return 1
        fi
        image_id=""
        if _upgrade_ref_is_pinned "$ref"; then
            if ! image_id=$(_upgrade_engine 15 image inspect "$ref" --format '{{.Id}}' 2> /dev/null < /dev/null); then
                missing+=("${service} (${ref})")
                continue
            fi
        fi
        case "$service" in
            backend)
                _UPGRADE_CANDIDATE_BACKEND_REF="$ref"
                _UPGRADE_CANDIDATE_BACKEND_IMAGE_ID="${image_id:-}"
                ;;
            frontend)
                _UPGRADE_CANDIDATE_FRONTEND_REF="$ref"
                _UPGRADE_CANDIDATE_FRONTEND_IMAGE_ID="${image_id:-}"
                ;;
        esac
    done
    if [ ${#missing[@]} -gt 0 ]; then
        _upgrade_log "ERROR: pinned candidate image(s) are missing locally: ${missing[*]}. Stage them with './nukelabctl update' before downtime."
        return 1
    fi
    return 0
}

# ─── Doctor wrappers ───────────────────────────────────────────────────────

# Run shipped pre-upgrade verification, echo its output, and classify the
# live-work guard from the summary line. Returns the doctor exit code;
# _UPGRADE_LIVE_WORK_STATE holds busy|unavailable|pass|unknown.
_upgrade_doctor_pre() {
    local version="$1"
    _UPGRADE_DOCTOR_TMP=$(mktemp "${TMPDIR:-/tmp}/nukelab-upgrade-doctor.XXXXXX")
    local rc=0
    _upgrade_ctl 300 doctor --pre-upgrade --expected-version "$version" \
        > "$_UPGRADE_DOCTOR_TMP" 2>&1 || rc=$?
    cat "$_UPGRADE_DOCTOR_TMP"
    _UPGRADE_LIVE_WORK_STATE=$(grep -o 'live_work=[A-Za-z]*' "$_UPGRADE_DOCTOR_TMP" 2> /dev/null | head -n 1 | cut -d= -f2 || true)
    [ -n "$_UPGRADE_LIVE_WORK_STATE" ] || _UPGRADE_LIVE_WORK_STATE="unknown"
    rm -f "$_UPGRADE_DOCTOR_TMP"
    _UPGRADE_DOCTOR_TMP=""
    return "$rc"
}

_upgrade_doctor_post_local() {
    local version="$1" allow="${2:-false}"
    local -a args=(doctor --post-upgrade)
    if $allow; then
        args+=(--allow-maintenance)
    fi
    args+=(--expected-version "$version")
    (
        export DOCTOR_API_PROBE=local
        _upgrade_ctl 300 "${args[@]}"
    )
}

_upgrade_doctor_post_public() {
    local version="$1"
    _upgrade_ctl 300 doctor --post-upgrade --expected-version "$version"
}

# ─── Compose service operations ────────────────────────────────────────────

_upgrade_running_services() {
    _upgrade_compose 30 ps --status running --services 2> /dev/null < /dev/null || true
}

_upgrade_assert_stopped() {
    local running=""
    running=$(_upgrade_running_services)
    local service
    for service in "$@"; do
        if printf '%s\n' "$running" | grep -qx "$service"; then
            _upgrade_log "ERROR: required stop failed: $service is still running."
            return 1
        fi
    done
    return 0
}

_upgrade_assert_data_running() {
    local running=""
    running=$(_upgrade_running_services)
    local service
    for service in postgres redis; do
        if ! printf '%s\n' "$running" | grep -qx "$service"; then
            _upgrade_log "ERROR: required data service is not running: $service."
            return 1
        fi
    done
    if _upgrade_has_pgbouncer; then
        if ! printf '%s\n' "$running" | grep -qx pgbouncer; then
            _upgrade_log "ERROR: required data service is not running: pgbouncer."
            return 1
        fi
    fi
    return 0
}

_upgrade_stop_service() {
    local grace="$1"
    shift
    _upgrade_compose 120 stop -t "$grace" "$@" > /dev/null 2>&1 < /dev/null
}

_upgrade_close_ingress() {
    if ! _upgrade_stop_service 30 traefik; then
        _upgrade_log "ERROR: could not stop Traefik; ingress state is unknown."
        return 1
    fi
    if ! _upgrade_assert_stopped traefik; then
        _upgrade_log "ERROR: could not confirm ingress is closed. Check Traefik and close ingress before continuing."
        return 1
    fi
    _UPGRADE_INGRESS_OPENED=false
    return 0
}

_upgrade_backend_running() {
    local cid=""
    cid=$(_upgrade_service_container_id backend)
    [ -n "$cid" ]
}

# Bounded targeted recreate of explicit services from local images.
_upgrade_up_services() {
    _upgrade_compose 240 up -d --no-deps --no-build --pull never --force-recreate "$@"
}

_upgrade_wait_service_healthy() {
    local service="$1" seconds="${2:-120}"
    local deadline=$(($(date +%s) + seconds))
    local cid="" status=""
    cid=$(_upgrade_service_container_id "$service")
    [ -n "$cid" ] || return 1
    while :; do
        status=$(_upgrade_engine 15 inspect "$cid" \
            --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
            2> /dev/null < /dev/null || true)
        # The frontend must report healthy (its release evidence depends
        # on it); other services only need to be running.
        if [ "$status" = "healthy" ]; then
            return 0
        fi
        if [ "$status" = "running" ] && [ "$service" != "frontend" ]; then
            return 0
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            _upgrade_log "ERROR: $service is not healthy: ${status:-unavailable}."
            return 1
        fi
        sleep 2
    done
}

# Wait until the current celery-worker incarnation publishes a fresh
# heartbeat. The shipped doctor check is single-shot and bound to the exact
# container ID/start time, so readiness must give a just-started worker a
# bounded registration window before invoking it; the doctor remains the
# authoritative verification.
_upgrade_worker_identity() {
    local cid=""
    cid=$(_upgrade_service_container_id celery-worker)
    [ -n "$cid" ] || return 1
    local raw id started running rest
    raw=$(_upgrade_engine 15 inspect "$cid" \
        --format '{{.Id}}|{{.State.StartedAt}}|{{.State.Running}}' \
        2> /dev/null < /dev/null | tr -d '\r\n' || true)
    IFS='|' read -r id started running rest <<< "$raw"
    [ -z "${rest:-}" ] || return 1
    [ "$running" = "true" ] || return 1
    id="${id#sha256:}"
    [[ "$id" =~ ^[0-9a-f]{64}$ ]] || return 1
    [[ "$started" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(\.[0-9]{1,9})?(Z|[+-][0-9]{2}:[0-9]{2})$ ]] || return 1
    case "$started" in
        0001-01-01T00:00:00*) return 1 ;;
    esac
    printf '%s|%s\n' "$id" "$started"
}

_upgrade_wait_worker_heartbeat() {
    local seconds="${1:-${NUKELAB_UPGRADE_WORKER_WAIT_SECONDS:-120}}"
    [[ "$seconds" =~ ^[0-9]+$ ]] || seconds=120
    local stale="${WORKER_HEARTBEAT_STALE_SECONDS:-20}"
    [[ "$stale" =~ ^[0-9]+$ ]] || stale=20
    local deadline=$(($(date +%s) + seconds))
    local identity cid started count
    while :; do
        identity=$(_upgrade_worker_identity || true)
        if [ -n "$identity" ]; then
            IFS='|' read -r cid started <<< "$identity"
            count=$(_upgrade_compose 30 exec -T postgres \
                psql -U "${DATABASE_USER:-nukelab}" -d "${DATABASE_NAME:-nukelab}" \
                -t -A -v ON_ERROR_STOP=1 \
                -c "SELECT count(*) FROM worker_heartbeats WHERE state = 'running' AND single_process_container AND container_id = '${cid}' AND container_started_at = '${started}' AND heartbeat_at >= (now() AT TIME ZONE 'UTC') - interval '${stale} seconds'" \
                2> /dev/null < /dev/null | tr -d '[:space:]' || true)
            if [ "${count:-0}" -gt 0 ] 2> /dev/null; then
                return 0
            fi
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            _upgrade_log "ERROR: celery-worker did not publish a fresh heartbeat for the current container within ${seconds}s (WORKER_HEARTBEAT_STALE_SECONDS=${stale})."
            return 1
        fi
        sleep 2
    done
}

_upgrade_maintenance_persist() {
    if type -t _nukelab_maintenance_persist | grep -q function; then
        _nukelab_maintenance_persist "${1:-Deployment maintenance}"
    else
        _upgrade_log "ERROR: _nukelab_maintenance_persist is unavailable (scripts/lib.sh not loaded)."
        return 1
    fi
}

_upgrade_maintenance_clear() {
    if type -t _nukelab_maintenance_clear | grep -q function; then
        _nukelab_maintenance_clear
    else
        _upgrade_log "ERROR: _nukelab_maintenance_clear is unavailable (scripts/lib.sh not loaded)."
        return 1
    fi
}

# ─── Phases ────────────────────────────────────────────────────────────────
# Each phase returns 0 on success, 1 on failure. Preflight may return 10
# when only the live-work guard is busy (the runner continues to stage,
# then drain polls). Drain may return 11 on timeout (resumable).

_upgrade_phase_preflight() {
    step "Upgrade preflight: capturing record and verifying candidate"
    if [ "${_UPGRADE_PREVIOUS_CAPTURED:-false}" != "true" ]; then
        _upgrade_capture_previous_state
        if ! _upgrade_snapshot_previous_bundle; then
            _upgrade_log "ERROR: could not snapshot the previous release overlay/config state into the record."
            return 1
        fi
    elif [ -n "$_UPGRADE_OVERLAY_MANIFEST_PATH" ] || [ -n "$_UPGRADE_CONFIG_MANIFEST_PATH" ]; then
        if ! _upgrade_verify_record_snapshot; then
            _upgrade_log "ERROR: recorded previous overlay/config snapshot failed verification; refusing preflight."
            return 1
        fi
    fi
    _upgrade_resolve_releases
    if [ -z "$_UPGRADE_PREV_BACKEND_CONTAINER_ID" ] && [ -z "$_UPGRADE_PREV_BACKEND_REF" ]; then
        _upgrade_capture_identities
    fi
    local current_rev=""
    current_rev=$(_upgrade_current_revision)
    if [ -n "$current_rev" ]; then
        _UPGRADE_PRE_REVISION="$current_rev"
    fi
    local maint=""
    maint=$(_upgrade_maintenance_value)
    if [ -n "$maint" ]; then
        _UPGRADE_MAINTENANCE_ORIGINAL="$maint"
    elif [ -z "${_UPGRADE_MAINTENANCE_ORIGINAL:-}" ]; then
        _UPGRADE_MAINTENANCE_ORIGINAL="unknown"
    fi
    _upgrade_write_state
    # Doctor must evaluate the candidate: export target pins for this
    # process and its subprocesses. The durable env-file edit is stage's job.
    _upgrade_apply_pins "$_UPGRADE_TARGET_NUKELAB_VERSION" "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG" false || return 1
    local rc=0
    _upgrade_doctor_pre "$_UPGRADE_TARGET_RELEASE" || rc=$?
    if [ "$rc" -eq 0 ]; then
        ok "Pre-upgrade preflight passed"
        return 0
    fi
    if [ "$_UPGRADE_LIVE_WORK_STATE" = "busy" ]; then
        warn "Live-work guard is busy; staging continues and the drain phase will poll until the guard clears"
        return 10
    fi
    _upgrade_log "ERROR: pre-upgrade preflight failed (live_work=${_UPGRADE_LIVE_WORK_STATE}); fix the failures above before downtime."
    return 1
}

_upgrade_phase_stage() {
    step "Staging candidate images"
    _upgrade_apply_pins "$_UPGRADE_TARGET_NUKELAB_VERSION" "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG" true || return 1
    if [ "${NUKELAB_UPGRADE_SKIP_STAGE_UPDATE:-}" = "true" ]; then
        # Disposable rehearsals pre-stage pinned local images (for example a
        # locally built candidate retagged to the rehearsal tag) where a
        # registry pull would target a tag that does not exist yet. The
        # local presence/render verification below still runs and fails the
        # phase when a pinned candidate image is missing. Production
        # upgrades leave this unset and run the shipped `update` pull/build.
        _upgrade_log "Skipping image pull/build (NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true); verifying locally staged candidate images."
    elif ! _upgrade_ctl 1800 update --skip-port-check; then
        _upgrade_log "ERROR: candidate staging (nukelabctl update) failed; nothing was restarted."
        return 1
    fi
    if ! _upgrade_verify_candidate; then
        return 1
    fi
    _upgrade_write_state
    ok "Candidate staged and verified locally"
    return 0
}

_upgrade_drain_timeout() {
    if [ -n "$UPGRADE_DRAIN_TIMEOUT_OPT" ]; then
        printf '%s\n' "$UPGRADE_DRAIN_TIMEOUT_OPT"
    elif [ -n "${NUKELAB_UPGRADE_DRAIN_TIMEOUT_SECONDS:-}" ]; then
        printf '%s\n' "$NUKELAB_UPGRADE_DRAIN_TIMEOUT_SECONDS"
    else
        printf '%s\n' "1800"
    fi
}

_upgrade_drain_poll() {
    if [ -n "$UPGRADE_DRAIN_POLL_OPT" ]; then
        printf '%s\n' "$UPGRADE_DRAIN_POLL_OPT"
    elif [ -n "${NUKELAB_UPGRADE_DRAIN_POLL_SECONDS:-}" ]; then
        printf '%s\n' "$NUKELAB_UPGRADE_DRAIN_POLL_SECONDS"
    else
        printf '%s\n' "15"
    fi
}

_upgrade_phase_drain() {
    step "Draining live work"
    _upgrade_apply_pins "$_UPGRADE_TARGET_NUKELAB_VERSION" "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG" false || return 1
    local timeout_s poll_s
    timeout_s=$(_upgrade_drain_timeout)
    poll_s=$(_upgrade_drain_poll)
    local deadline=$(($(date +%s) + timeout_s))
    local rc=0
    while :; do
        rc=0
        _upgrade_doctor_pre "$_UPGRADE_TARGET_RELEASE" || rc=$?
        if [ "$rc" -eq 0 ]; then
            ok "Live-work guard is clear"
            return 0
        fi
        case "$_UPGRADE_LIVE_WORK_STATE" in
            busy | unavailable)
                if [ "$(date +%s)" -ge "$deadline" ]; then
                    _upgrade_log "ERROR: drain timed out after ${timeout_s}s (live_work=${_UPGRADE_LIVE_WORK_STATE}); ingress is still open and no cutover step has run. Drain the work, then resume with './nukelabctl upgrade --resume --record-dir $_UPGRADE_RECORD_DIR'."
                    return 11
                fi
                _upgrade_log "Live work remains (live_work=${_UPGRADE_LIVE_WORK_STATE}); polling again in ${poll_s}s..."
                sleep "$poll_s"
                ;;
            *)
                _upgrade_log "ERROR: pre-upgrade preflight failed during drain for a reason other than live work (live_work=${_UPGRADE_LIVE_WORK_STATE}); aborting safely before downtime."
                return 1
                ;;
        esac
    done
}

_upgrade_phase_barrier() {
    step "Entering maintenance and stopping old application services"
    _upgrade_apply_pins "$_UPGRADE_PREVIOUS_NUKELAB_VERSION" "$_UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG" false || return 1
    if _upgrade_backend_running; then
        if ! _upgrade_maintenance_persist "Deployment maintenance"; then
            _upgrade_log "ERROR: could not persist maintenance on the old backend; refusing to stop services."
            return 1
        fi
    else
        local value=""
        value=$(_upgrade_maintenance_value)
        if [ "$value" != "true" ]; then
            _upgrade_log "ERROR: old backend is stopped and maintenance is not persisted (observed: ${value:-unavailable}); refusing to continue."
            return 1
        fi
    fi
    if ! _upgrade_close_ingress; then
        return 1
    fi
    _upgrade_stop_service 30 frontend || return 1
    _upgrade_stop_service 60 celery-beat celery-worker || return 1
    _upgrade_stop_service 60 backend || return 1
    if ! _upgrade_assert_stopped backend celery-worker celery-beat frontend traefik; then
        return 1
    fi
    if ! _upgrade_assert_data_running; then
        return 1
    fi
    _upgrade_apply_pins "$_UPGRADE_TARGET_NUKELAB_VERSION" "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG" false || return 1
    local rc=0
    _upgrade_doctor_pre "$_UPGRADE_TARGET_RELEASE" || rc=$?
    if [ "$rc" -ne 0 ]; then
        _upgrade_log "ERROR: pre-upgrade recheck failed after the admission barrier; ingress stays closed."
        return 1
    fi
    ok "Old application services stopped; data services retained"
    return 0
}

_upgrade_phase_checkpoint() {
    step "Capturing and verifying PostgreSQL checkpoint"
    local revision=""
    revision=$(_upgrade_current_revision)
    if [ -z "$revision" ]; then
        _upgrade_log "ERROR: current Alembic revision is unavailable; refusing checkpoint."
        return 1
    fi
    if [ -n "$_UPGRADE_PRE_REVISION" ] && [ "$revision" != "$_UPGRADE_PRE_REVISION" ]; then
        _upgrade_log "ERROR: schema revision is $revision, expected recorded PRE_REVISION=$_UPGRADE_PRE_REVISION; refusing checkpoint."
        return 1
    fi
    _UPGRADE_PRE_REVISION="$revision"

    if [ -n "$_UPGRADE_CHECKPOINT_SHA256" ] && [ -n "$_UPGRADE_CHECKPOINT_PATH" ] && [ -f "$_UPGRADE_CHECKPOINT_PATH" ]; then
        local observed=""
        observed=$(sha256sum "$_UPGRADE_CHECKPOINT_PATH" 2> /dev/null | awk '{print $1}' || true)
        if [ "$observed" = "$_UPGRADE_CHECKPOINT_SHA256" ]; then
            _upgrade_log "Checkpoint already recorded and verified: $_UPGRADE_CHECKPOINT_PATH"
            _upgrade_write_state
            return 0
        fi
        _upgrade_log "ERROR: recorded checkpoint hash mismatch (CHECKPOINT_SHA256); refusing to reuse or overwrite a divergent checkpoint."
        return 1
    fi

    local stamp=""
    stamp=$(_upgrade_now_utc)
    local path="$_UPGRADE_RECORD_DIR/checkpoint-${revision}-${stamp}.dump"
    if type -t _pg_dump_backup | grep -q function; then
        if ! _pg_dump_backup "$path"; then
            _upgrade_log "ERROR: checkpoint dump failed; refusing to create a candidate writer."
            return 1
        fi
    else
        _upgrade_log "ERROR: _pg_dump_backup is unavailable (scripts/lib.sh not loaded)."
        return 1
    fi
    if [ ! -s "$path" ]; then
        rm -f "$path"
        _upgrade_log "ERROR: checkpoint dump is empty; refusing to create a candidate writer."
        return 1
    fi
    local hash=""
    hash=$(sha256sum "$path" | awk '{print $1}')

    # Prove readability by loading into a throwaway database in the same
    # postgres container, without touching the production database.
    local verify_db="nukelab_checkpoint_verify_$$"
    local db_user="${DATABASE_USER:-nukelab}"
    local verify_ok=true
    if ! _upgrade_compose 60 exec -T postgres psql -U "$db_user" -d postgres \
        -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS ${verify_db}" > /dev/null 2>&1 \
        || ! _upgrade_compose 60 exec -T postgres psql -U "$db_user" -d postgres \
            -v ON_ERROR_STOP=1 -c "CREATE DATABASE ${verify_db}" > /dev/null 2>&1; then
        verify_ok=false
    fi
    if $verify_ok; then
        if ! _upgrade_compose 600 exec -T postgres psql -U "$db_user" -d "$verify_db" \
            -v ON_ERROR_STOP=1 -q -f - < "$path" > /dev/null 2>&1; then
            verify_ok=false
        fi
    fi
    _upgrade_compose 60 exec -T postgres psql -U "$db_user" -d postgres \
        -c "DROP DATABASE IF EXISTS ${verify_db}" > /dev/null 2>&1 || true
    if ! $verify_ok; then
        _upgrade_log "ERROR: checkpoint verification failed (scratch restore); refusing to create a candidate writer. Checkpoint kept at $path for inspection."
        return 1
    fi

    _UPGRADE_CHECKPOINT_PATH="$path"
    _UPGRADE_CHECKPOINT_SHA256="$hash"
    _upgrade_write_state
    ok "Checkpoint verified: $path (sha256 $hash)"
    return 0
}

_upgrade_phase_migrate() {
    step "Starting candidate backend and applying migrations"
    if [ -z "$_UPGRADE_CHECKPOINT_PATH" ] || [ ! -f "$_UPGRADE_CHECKPOINT_PATH" ]; then
        _upgrade_log "ERROR: checkpoint is missing (CHECKPOINT_PATH); refusing to start the candidate."
        return 1
    fi
    local observed=""
    observed=$(sha256sum "$_UPGRADE_CHECKPOINT_PATH" 2> /dev/null | awk '{print $1}' || true)
    if [ -n "$_UPGRADE_CHECKPOINT_SHA256" ] && [ "$observed" != "$_UPGRADE_CHECKPOINT_SHA256" ]; then
        _upgrade_log "ERROR: checkpoint hash mismatch (CHECKPOINT_SHA256 recorded=$_UPGRADE_CHECKPOINT_SHA256 observed=${observed:-none}); refusing to migrate."
        return 1
    fi
    export AUTO_CREATE_TABLES=false
    _upgrade_apply_pins "$_UPGRADE_TARGET_NUKELAB_VERSION" "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG" false || return 1
    _UPGRADE_RENDERED_CONFIG=""
    local auto_create=""
    auto_create=$(_upgrade_service_env_value backend AUTO_CREATE_TABLES)
    if [ "$auto_create" != "false" ]; then
        _upgrade_log "ERROR: rendered backend AUTO_CREATE_TABLES is '${auto_create:-unavailable}', expected false; refusing candidate startup."
        return 1
    fi
    if ! _upgrade_compose 240 up -d --wait --wait-timeout 180 --no-deps \
        --no-build --pull never --force-recreate backend; then
        _upgrade_log "ERROR: candidate backend recreate failed; worker/Beat were not started and ingress stays closed."
        return 1
    fi
    if ! _upgrade_ctl 1800 db-migrate --no-backup; then
        _upgrade_log "ERROR: candidate migration failed (checkpoint: $_UPGRADE_CHECKPOINT_PATH); worker/Beat were not started and ingress stays closed."
        return 1
    fi
    local revision=""
    revision=$(_upgrade_current_revision)
    if [ -z "$revision" ]; then
        _upgrade_log "ERROR: post-migration revision is unavailable."
        return 1
    fi
    if [ -n "$_UPGRADE_EXPECTED_REVISION" ] && [ "$revision" != "$_UPGRADE_EXPECTED_REVISION" ]; then
        _upgrade_log "ERROR: post-migration revision is $revision, expected EXPECTED_REVISION=$_UPGRADE_EXPECTED_REVISION."
        return 1
    fi
    _UPGRADE_POST_MIGRATE_REVISION="$revision"
    _upgrade_write_state
    ok "Candidate backend migrated (revision $revision)"
    return 0
}

_upgrade_phase_readiness() {
    step "Verifying local readiness with ingress closed"
    _upgrade_apply_pins "$_UPGRADE_TARGET_NUKELAB_VERSION" "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG" false || return 1
    if ! _upgrade_up_services celery-worker celery-beat; then
        _upgrade_log "ERROR: candidate worker/Beat failed to start."
        return 1
    fi
    if ! _upgrade_wait_worker_heartbeat; then
        _upgrade_log "ERROR: candidate worker heartbeat registration timed out; ingress stays closed."
        return 1
    fi
    if ! _upgrade_doctor_post_local "$_UPGRADE_TARGET_RELEASE" true; then
        _upgrade_log "ERROR: local verification failed in maintenance; ingress stays closed."
        return 1
    fi
    if ! _upgrade_maintenance_clear; then
        _upgrade_log "ERROR: private maintenance clear (with bounded backend recreate) failed; ingress stays closed."
        return 1
    fi
    if ! _upgrade_doctor_post_local "$_UPGRADE_TARGET_RELEASE" false; then
        _upgrade_log "ERROR: local verification failed after maintenance cleared; ingress stays closed."
        return 1
    fi
    ok "Local readiness gates passed"
    return 0
}

_upgrade_phase_open() {
    step "Opening ingress on the upgraded stack"
    _upgrade_apply_pins "$_UPGRADE_TARGET_NUKELAB_VERSION" "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG" false || return 1
    if ! _upgrade_up_services frontend; then
        _upgrade_log "ERROR: frontend failed to start; Traefik stays stopped."
        return 1
    fi
    if ! _upgrade_wait_service_healthy frontend 120; then
        return 1
    fi
    _UPGRADE_INGRESS_OPENED=true
    if ! _upgrade_up_services traefik; then
        _upgrade_log "ERROR: Traefik failed to start; closing ingress."
        _upgrade_close_ingress || true
        return 1
    fi
    if ! _upgrade_doctor_post_public "$_UPGRADE_TARGET_RELEASE"; then
        _upgrade_log "ERROR: public verification failed; closing ingress."
        _upgrade_close_ingress || true
        return 1
    fi
    _UPGRADE_INGRESS_OPENED=false
    ok "Public verification passed"
    return 0
}

# ─── Resume agreement checks ───────────────────────────────────────────────

_upgrade_resume_mismatch() {
    local field="$1" recorded="$2" observed="$3"
    _upgrade_log "ERROR: resume mismatch: ${field} recorded='${recorded}' observed='${observed:-none}'."
    return 1
}

_upgrade_resume_verify() {
    local failures=0
    if [ -n "$UPGRADE_TARGET_VERSION_OPT" ] && [ -n "$_UPGRADE_TARGET_RELEASE" ] \
        && [ "$UPGRADE_TARGET_VERSION_OPT" != "$_UPGRADE_TARGET_RELEASE" ]; then
        _upgrade_resume_mismatch TARGET_RELEASE "$_UPGRADE_TARGET_RELEASE" "$UPGRADE_TARGET_VERSION_OPT" || failures=$((failures + 1))
    fi

    local live=""
    live=$(_upgrade_current_revision)
    case "$_UPGRADE_PHASE" in
        prepared | preflight | stage | drain | barrier | checkpoint)
            if [ -n "$_UPGRADE_PRE_REVISION" ] && [ "$live" != "$_UPGRADE_PRE_REVISION" ]; then
                _upgrade_resume_mismatch PRE_REVISION "$_UPGRADE_PRE_REVISION" "$live" || failures=$((failures + 1))
            fi
            ;;
        migrate)
            if [ -n "$_UPGRADE_POST_MIGRATE_REVISION" ]; then
                if [ "$live" != "$_UPGRADE_POST_MIGRATE_REVISION" ] && [ "$live" != "$_UPGRADE_PRE_REVISION" ]; then
                    _upgrade_resume_mismatch POST_MIGRATE_REVISION "$_UPGRADE_POST_MIGRATE_REVISION" "$live" || failures=$((failures + 1))
                fi
            elif [ -n "$_UPGRADE_EXPECTED_REVISION" ]; then
                if [ "$live" != "$_UPGRADE_EXPECTED_REVISION" ] && [ "$live" != "$_UPGRADE_PRE_REVISION" ]; then
                    _upgrade_resume_mismatch EXPECTED_REVISION "$_UPGRADE_EXPECTED_REVISION" "$live" || failures=$((failures + 1))
                fi
            elif [ -n "$_UPGRADE_PRE_REVISION" ] && [ -z "$live" ]; then
                _upgrade_resume_mismatch PRE_REVISION "$_UPGRADE_PRE_REVISION" "$live" || failures=$((failures + 1))
            fi
            ;;
        readiness | open | complete | rollback | rolled-back)
            local expected="$_UPGRADE_POST_MIGRATE_REVISION"
            local field="POST_MIGRATE_REVISION"
            if [ -z "$expected" ]; then
                expected="$_UPGRADE_EXPECTED_REVISION"
                field="EXPECTED_REVISION"
            fi
            if [ -z "$expected" ]; then
                expected="$_UPGRADE_PRE_REVISION"
                field="PRE_REVISION"
            fi
            if [ -n "$expected" ] && [ "$live" != "$expected" ]; then
                _upgrade_resume_mismatch "$field" "$expected" "$live" || failures=$((failures + 1))
            fi
            ;;
        *)
            _upgrade_log "ERROR: resume mismatch: PHASE recorded='${_UPGRADE_PHASE:-none}' observed='unknown phase'."
            failures=$((failures + 1))
            ;;
    esac

    if [ -n "$_UPGRADE_CHECKPOINT_SHA256" ]; then
        if [ -z "$_UPGRADE_CHECKPOINT_PATH" ] || [ ! -f "$_UPGRADE_CHECKPOINT_PATH" ]; then
            _upgrade_resume_mismatch CHECKPOINT_PATH "$_UPGRADE_CHECKPOINT_PATH" "missing" || failures=$((failures + 1))
        else
            local observed=""
            observed=$(sha256sum "$_UPGRADE_CHECKPOINT_PATH" 2> /dev/null | awk '{print $1}' || true)
            if [ "$observed" != "$_UPGRADE_CHECKPOINT_SHA256" ]; then
                _upgrade_resume_mismatch CHECKPOINT_SHA256 "$_UPGRADE_CHECKPOINT_SHA256" "$observed" || failures=$((failures + 1))
            fi
        fi
    fi

    if [ -n "$_UPGRADE_OVERLAY_MANIFEST_PATH" ] || [ -n "$_UPGRADE_CONFIG_MANIFEST_PATH" ]; then
        if ! _upgrade_verify_record_snapshot; then
            _upgrade_log "ERROR: resume mismatch: recorded overlay/config snapshot failed verification."
            failures=$((failures + 1))
        fi
    fi

    local svc recorded_var observed_id
    local -a checks=(
        "postgres:_UPGRADE_DATA_POSTGRES_CONTAINER_ID:DATA_POSTGRES_CONTAINER_ID"
        "redis:_UPGRADE_DATA_REDIS_CONTAINER_ID:DATA_REDIS_CONTAINER_ID"
        "pgbouncer:_UPGRADE_DATA_PGBOUNCER_CONTAINER_ID:DATA_PGBOUNCER_CONTAINER_ID"
    )
    local entry
    for entry in "${checks[@]}"; do
        svc="${entry%%:*}"
        recorded_var="${entry#*:}"
        recorded_var="${recorded_var%%:*}"
        local field="${entry##*:}"
        recorded="${!recorded_var:-}"
        [ -n "$recorded" ] || continue
        observed_id=$(_upgrade_service_container_id "$svc")
        if [ "$observed_id" != "$recorded" ]; then
            _upgrade_resume_mismatch "$field" "$recorded" "$observed_id" || failures=$((failures + 1))
        fi
    done

    if [ "$failures" -gt 0 ]; then
        _upgrade_log "ERROR: resume refused: ${failures} recorded field(s) disagree with the live stack (see mismatch lines above). No phase was continued."
        return 1
    fi
    _upgrade_log "Resume agreement checks passed (phase=${_UPGRADE_PHASE})."
    return 0
}

# ─── Signal handling / safe abort ──────────────────────────────────────────

_upgrade_safe_abort() {
    # Close ingress first, then stop only application services. Data
    # services (postgres/redis/pgbouncer) and the record always survive.
    _upgrade_close_ingress || true
    _upgrade_stop_service 30 frontend || true
    _upgrade_stop_service 60 celery-beat celery-worker backend || true
    return 0
}

_upgrade_signal_handler() {
    local sig="$1"
    trap - INT TERM
    _upgrade_log "Received SIG${sig}; closing ingress if needed and stopping application services (data services and record retained)."
    _UPGRADE_STATUS="interrupted"
    _upgrade_write_state || true
    _upgrade_safe_abort || true
    _upgrade_release_lock || true
    if type -t _release_lock | grep -q function; then
        _release_lock || true
    fi
    if [ "$sig" = "TERM" ]; then
        exit 143
    fi
    exit 130
}

_upgrade_install_signal_traps() {
    # SIGHUP must never kill a detached upgrade job; the INT/TERM traps
    # route to the safe-abort handler above. This worker-only trap set
    # intentionally chains _release_lock instead of replacing the
    # dispatcher's cleanup for other commands.
    trap '' HUP
    trap '_upgrade_signal_handler INT' INT
    trap '_upgrade_signal_handler TERM' TERM
}

_upgrade_fail_job() {
    local message="$1"
    _upgrade_log "ERROR: $message"
    if $_UPGRADE_INGRESS_OPENED; then
        _upgrade_close_ingress || true
    fi
    _UPGRADE_STATUS="failed"
    _upgrade_write_state || true
    _upgrade_release_lock || true
    return 1
}

# ─── Runners ───────────────────────────────────────────────────────────────

_upgrade_run_phase() {
    case "$1" in
        preflight) _upgrade_phase_preflight ;;
        stage) _upgrade_phase_stage ;;
        drain) _upgrade_phase_drain ;;
        barrier) _upgrade_phase_barrier ;;
        checkpoint) _upgrade_phase_checkpoint ;;
        migrate) _upgrade_phase_migrate ;;
        readiness) _upgrade_phase_readiness ;;
        open) _upgrade_phase_open ;;
        *) return 1 ;;
    esac
}

_upgrade_phase_index() {
    local target="$1" i
    for i in "${!_UPGRADE_PHASES[@]}"; do
        if [ "${_UPGRADE_PHASES[$i]}" = "$target" ]; then
            printf '%s\n' "$i"
            return 0
        fi
    done
    return 1
}

_upgrade_run_forward_from() {
    local start_phase="$1"
    local start_index=""
    start_index=$(_upgrade_phase_index "$start_phase") || {
        _upgrade_log "ERROR: unknown recorded phase '${start_phase}'."
        return 1
    }
    local i phase rc
    for ((i = start_index; i < ${#_UPGRADE_PHASES[@]}; i++)); do
        phase="${_UPGRADE_PHASES[$i]}"
        _UPGRADE_PHASE="$phase"
        _UPGRADE_STATUS="running"
        _upgrade_write_state
        _upgrade_log "Phase $((i + 1))/${#_UPGRADE_PHASES[@]}: ${phase}"
        rc=0
        _upgrade_run_phase "$phase" || rc=$?
        case "$rc" in
            0) ;;
            10)
                # Preflight busy: stage still runs, then drain polls.
                _upgrade_log "Continuing to stage; drain will poll the live-work guard."
                ;;
            11)
                _UPGRADE_PHASE="drain"
                _UPGRADE_STATUS="running"
                _upgrade_write_state
                _upgrade_log "Upgrade paused at drain (resumable). Resume with './nukelabctl upgrade --resume --record-dir $_UPGRADE_RECORD_DIR'."
                return 11
                ;;
            *)
                return 1
                ;;
        esac
    done
    _UPGRADE_PHASE="complete"
    _UPGRADE_STATUS="complete"
    _UPGRADE_INGRESS_OPENED=false
    _upgrade_write_state
    ok "Upgrade complete: ${_UPGRADE_PREVIOUS_RELEASE:-?} -> ${_UPGRADE_TARGET_RELEASE:-?} (record: $_UPGRADE_RECORD_DIR)"
    return 0
}

_upgrade_run_rollback() {
    step "Image-only rollback to ${_UPGRADE_PREVIOUS_RELEASE:-unknown}"
    _UPGRADE_PHASE="rollback"
    _UPGRADE_STATUS="running"
    _upgrade_write_state

    if ! _upgrade_rollback_check_schema; then
        _UPGRADE_STATUS="failed"
        _upgrade_write_state
        return 1
    fi
    if ! _upgrade_restore_previous_bundle; then
        _UPGRADE_STATUS="failed"
        _upgrade_write_state
        return 1
    fi
    if ! _upgrade_rollback_verify_effective_images; then
        _UPGRADE_STATUS="failed"
        _upgrade_write_state
        return 1
    fi
    _upgrade_write_state

    if ! _upgrade_close_ingress; then
        return 1
    fi
    if _upgrade_backend_running; then
        if ! _upgrade_maintenance_persist "Deployment maintenance"; then
            _upgrade_log "ERROR: could not persist maintenance before rollback stops."
            return 1
        fi
    fi
    _upgrade_stop_service 30 frontend || return 1
    _upgrade_stop_service 60 celery-beat celery-worker || return 1
    _upgrade_stop_service 60 backend || return 1
    if ! _upgrade_assert_stopped backend celery-worker celery-beat frontend traefik; then
        return 1
    fi
    if ! _upgrade_assert_data_running; then
        return 1
    fi

    # Restore both previous pins from the record (image-only path: the
    # live database and volumes are kept, no migration/restore/stamp).
    if ! _upgrade_apply_pins "$_UPGRADE_PREVIOUS_NUKELAB_VERSION" "$_UPGRADE_PREVIOUS_NUKELAB_IMAGE_TAG" true; then
        _upgrade_log "ERROR: could not restore previous pins from the record."
        return 1
    fi
    if [ -n "$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS" ] && [ "$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS" != "__UNSET__" ]; then
        export COMPOSE_OVERLAYS="$_UPGRADE_PREVIOUS_COMPOSE_OVERLAYS"
    fi
    _UPGRADE_RENDERED_CONFIG=""
    local rc=0
    _upgrade_doctor_pre "$_UPGRADE_PREVIOUS_RELEASE" || rc=$?
    if [ "$rc" -ne 0 ]; then
        _upgrade_log "ERROR: previous-release preflight failed; ingress stays closed."
        return 1
    fi

    if ! _upgrade_compose 240 up -d --wait --wait-timeout 180 --no-deps \
        --no-build --pull never --force-recreate backend; then
        _upgrade_log "ERROR: previous backend failed to start."
        return 1
    fi
    local maint=""
    maint=$(_upgrade_maintenance_value)
    if [ "$maint" != "true" ]; then
        if ! _upgrade_maintenance_persist "Deployment maintenance"; then
            _upgrade_log "ERROR: could not persist maintenance on the previous backend."
            return 1
        fi
        if ! _upgrade_compose 240 up -d --no-deps --no-build --pull never --force-recreate backend; then
            _upgrade_log "ERROR: previous backend recreate after persist failed."
            return 1
        fi
    fi
    if ! _upgrade_up_services celery-worker celery-beat; then
        _upgrade_log "ERROR: previous worker/Beat failed to start."
        return 1
    fi
    if ! _upgrade_wait_worker_heartbeat; then
        _upgrade_log "ERROR: previous worker heartbeat registration timed out; ingress stays closed."
        return 1
    fi
    if ! _upgrade_doctor_post_local "$_UPGRADE_PREVIOUS_RELEASE" true; then
        _upgrade_log "ERROR: rollback local verification failed in maintenance; ingress stays closed."
        return 1
    fi
    if ! _upgrade_maintenance_clear; then
        _upgrade_log "ERROR: rollback private maintenance clear failed; ingress stays closed."
        return 1
    fi
    if ! _upgrade_doctor_post_local "$_UPGRADE_PREVIOUS_RELEASE" false; then
        _upgrade_log "ERROR: rollback local verification failed after maintenance cleared; ingress stays closed."
        return 1
    fi
    if ! _upgrade_up_services frontend; then
        _upgrade_log "ERROR: previous frontend failed to start; Traefik stays stopped."
        return 1
    fi
    if ! _upgrade_wait_service_healthy frontend 120; then
        return 1
    fi
    _UPGRADE_INGRESS_OPENED=true
    if ! _upgrade_up_services traefik; then
        _upgrade_log "ERROR: Traefik failed to start during rollback; closing ingress."
        _upgrade_close_ingress || true
        return 1
    fi
    if ! _upgrade_doctor_post_public "$_UPGRADE_PREVIOUS_RELEASE"; then
        _upgrade_log "ERROR: rollback public verification failed; closing ingress."
        _upgrade_close_ingress || true
        return 1
    fi
    _UPGRADE_INGRESS_OPENED=false
    _UPGRADE_PHASE="rolled-back"
    _UPGRADE_STATUS="rolled-back"
    _upgrade_write_state
    ok "Rollback complete: previous release ${_UPGRADE_PREVIOUS_RELEASE} is serving (record: $_UPGRADE_RECORD_DIR)"
    return 0
}

# Entry point for the (possibly detached) job process.
_upgrade_run_job() {
    local mode="${UPGRADE_MODE_OPT:-}"
    if [ -z "$mode" ] && [ -n "${NUKELAB_UPGRADE_MODE:-}" ]; then
        mode="$NUKELAB_UPGRADE_MODE"
    fi
    if [ -z "$mode" ]; then
        if $UPGRADE_ROLLBACK; then
            mode="rollback"
        elif $UPGRADE_RESUME; then
            mode="resume"
        else
            mode="fresh"
        fi
    fi

    # Resolve the record directory first: fresh jobs create it, resume and
    # rollback jobs load the recorded one.
    if [ "$mode" = "fresh" ]; then
        if [ -n "$UPGRADE_RECORD_DIR_OPT" ]; then
            _UPGRADE_RECORD_DIR="$UPGRADE_RECORD_DIR_OPT"
        elif [ -n "${NUKELAB_UPGRADE_RECORD_DIR:-}" ]; then
            _UPGRADE_RECORD_DIR="$NUKELAB_UPGRADE_RECORD_DIR"
        else
            _UPGRADE_TARGET_RELEASE="${UPGRADE_TARGET_VERSION_OPT:-$(_upgrade_checkout_version)}"
            _UPGRADE_RECORD_DIR="$(_upgrade_resolve_new_record_dir)"
        fi
    else
        local found=""
        found=$(_upgrade_find_record true) || found=""
        if [ -z "$found" ] && [ "$mode" = "rollback" ]; then
            # Rolling back a completed upgrade is the normal case: fall
            # back to the newest record overall.
            found=$(_upgrade_find_record false) || found=""
        fi
        if [ -n "$found" ]; then
            _UPGRADE_RECORD_DIR="$found"
        elif [ -n "$UPGRADE_RECORD_DIR_OPT" ]; then
            _UPGRADE_RECORD_DIR="$UPGRADE_RECORD_DIR_OPT"
        elif [ -n "${NUKELAB_UPGRADE_RECORD_DIR:-}" ]; then
            _UPGRADE_RECORD_DIR="$NUKELAB_UPGRADE_RECORD_DIR"
        fi
    fi
    if [ -z "$_UPGRADE_RECORD_DIR" ]; then
        _upgrade_log "ERROR: no upgrade record found to ${mode}; pass --record-dir <dir>."
        return 1
    fi
    if ! _upgrade_ensure_record_dir "$_UPGRADE_RECORD_DIR"; then
        _upgrade_log "ERROR: could not create record directory $_UPGRADE_RECORD_DIR."
        return 1
    fi

    # Load any pre-created/previous state, then fill in option defaults
    # without overwriting recorded evidence.
    if [ -f "$_UPGRADE_RECORD_DIR/state.env" ]; then
        _upgrade_load_state "$_UPGRADE_RECORD_DIR/state.env" || true
    fi
    if [ "$mode" != "rollback" ]; then
        _UPGRADE_MODE="forward"
    else
        _UPGRADE_MODE="rollback"
    fi
    _UPGRADE_PID="$$"
    printf '%s\n' "$$" > "$_UPGRADE_RECORD_DIR/job.pid" 2> /dev/null || true
    if [ -z "${_UPGRADE_CREATED_UTC:-}" ]; then
        _UPGRADE_CREATED_UTC="$(_upgrade_now_utc)"
    fi
    if [ "$mode" = "fresh" ]; then
        _UPGRADE_PHASE="preflight"
        _UPGRADE_STATUS="running"
        if [ "${_UPGRADE_PREVIOUS_CAPTURED:-false}" != "true" ]; then
            _upgrade_capture_previous_state
            if ! _upgrade_snapshot_previous_bundle; then
                _upgrade_log "ERROR: could not snapshot the previous release overlay/config state into the record."
                return 1
            fi
        fi
    fi
    _upgrade_resolve_releases
    _upgrade_write_state

    trap '' HUP
    if ! _upgrade_acquire_lock "$_UPGRADE_RECORD_DIR"; then
        return 1
    fi
    if ! _upgrade_refuse_other_active "$(_upgrade_records_root)"; then
        _upgrade_release_lock
        return 1
    fi
    _upgrade_install_signal_traps

    local rc=0
    if [ "$mode" = "rollback" ]; then
        if [ -z "$_UPGRADE_PREVIOUS_RELEASE" ]; then
            _upgrade_log "ERROR: record $_UPGRADE_RECORD_DIR has no PREVIOUS_RELEASE; cannot roll back."
            _upgrade_fail_job "rollback needs a recorded PREVIOUS_RELEASE"
            return 1
        fi
        if ! _upgrade_rollback_check_schema; then
            _UPGRADE_STATUS="failed"
            _upgrade_write_state
            _upgrade_release_lock
            return 1
        fi
        local saved_phase="$_UPGRADE_PHASE"
        _UPGRADE_PHASE="readiness"
        local verify_rc=0
        _upgrade_resume_verify || verify_rc=$?
        _UPGRADE_PHASE="$saved_phase"
        if [ "$verify_rc" -ne 0 ]; then
            _upgrade_fail_job "rollback agreement checks failed; see mismatch lines above"
            return 1
        fi
        _upgrade_run_rollback || rc=$?
    elif [ "$mode" = "resume" ]; then
        if _upgrade_phase_is_terminal "$_UPGRADE_PHASE"; then
            _upgrade_log "ERROR: recorded phase '${_UPGRADE_PHASE}' is terminal; nothing to resume."
            _upgrade_release_lock
            return 1
        fi
        if ! _upgrade_resume_verify; then
            _upgrade_fail_job "resume agreement checks failed; see mismatch lines above"
            return 1
        fi
        local start_phase="$_UPGRADE_PHASE"
        if [ -z "$start_phase" ] || [ "$start_phase" = "prepared" ]; then
            start_phase="preflight"
        fi
        _upgrade_run_forward_from "$start_phase" || rc=$?
        if [ "$rc" -ne 0 ] && [ "$rc" -ne 11 ]; then
            _upgrade_fail_job "upgrade job failed at phase ${_UPGRADE_PHASE}; resume with './nukelabctl upgrade --resume --record-dir $_UPGRADE_RECORD_DIR'"
            return 1
        fi
    else
        _upgrade_run_forward_from preflight || rc=$?
        if [ "$rc" -ne 0 ] && [ "$rc" -ne 11 ]; then
            _upgrade_fail_job "upgrade job failed at phase ${_UPGRADE_PHASE}; resume with './nukelabctl upgrade --resume --record-dir $_UPGRADE_RECORD_DIR'"
            return 1
        fi
    fi
    _upgrade_release_lock
    return "$rc"
}

# ─── Detached launch ───────────────────────────────────────────────────────

_upgrade_launch_detached() {
    local mode="$1" record_dir="$2"
    _UPGRADE_RECORD_DIR="$record_dir"
    if ! _upgrade_ensure_record_dir "$record_dir"; then
        die "Could not create upgrade record directory: $record_dir"
    fi
    # Refuse before launching when another active record exists; the job
    # re-checks under its own lock.
    if ! _upgrade_refuse_other_active "$(_upgrade_records_root)"; then
        die "Another active upgrade record exists; inspect it with './nukelabctl upgrade --status' before starting a new upgrade."
    fi
    if [ "$mode" = "fresh" ]; then
        if [ -f "$record_dir/state.env" ]; then
            _upgrade_load_state "$record_dir/state.env" || true
        fi
        _UPGRADE_PHASE="preflight"
        _UPGRADE_STATUS="running"
        [ -n "${_UPGRADE_CREATED_UTC:-}" ] || _UPGRADE_CREATED_UTC="$(_upgrade_now_utc)"
        if [ "${_UPGRADE_PREVIOUS_CAPTURED:-false}" != "true" ]; then
            _upgrade_capture_previous_state
            if ! _upgrade_snapshot_previous_bundle; then
                die "Could not snapshot the previous release overlay/config state into ${record_dir}."
            fi
        fi
        _upgrade_resolve_releases
        _upgrade_write_state
    fi

    local home=""
    home=$(_upgrade_resolve_home)
    local -a env_args=(
        "HOME=$home"
        "PATH=${PATH:-/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin}"
        "NUKELAB_UPGRADE_INTERNAL=1"
        "NUKELAB_UPGRADE_RECORD_DIR=$record_dir"
        "NUKELAB_UPGRADE_MODE=$mode"
    )
    if [ -n "$UPGRADE_TARGET_VERSION_OPT" ]; then
        env_args+=("NUKELAB_UPGRADE_TARGET_VERSION=$UPGRADE_TARGET_VERSION_OPT")
    fi
    if [ -n "$UPGRADE_PREVIOUS_VERSION_OPT" ]; then
        env_args+=("NUKELAB_UPGRADE_PREVIOUS_VERSION=$UPGRADE_PREVIOUS_VERSION_OPT")
    fi
    if [ -n "$UPGRADE_TARGET_IMAGE_TAG_OPT" ]; then
        env_args+=("NUKELAB_UPGRADE_TARGET_IMAGE_TAG=$UPGRADE_TARGET_IMAGE_TAG_OPT")
    fi
    if [ -n "$UPGRADE_EXPECTED_REVISION_OPT" ]; then
        env_args+=("NUKELAB_UPGRADE_EXPECTED_REVISION=$UPGRADE_EXPECTED_REVISION_OPT")
    fi
    if [ -n "$UPGRADE_DRAIN_TIMEOUT_OPT" ]; then
        env_args+=("NUKELAB_UPGRADE_DRAIN_TIMEOUT_SECONDS=$UPGRADE_DRAIN_TIMEOUT_OPT")
    fi
    local key
    for key in CONTAINER_ENGINE COMPOSE COMPOSE_PROJECT_NAME NUKELAB_ENV_FILE \
        NUKELAB_PROJECT_OVERRIDE NUKELAB_STATE_FILE_OVERRIDE \
        NUKELAB_DEV_PROJECT_OVERRIDE NUKELAB_DEV_STATE_FILE_OVERRIDE \
        NUKELAB_UPGRADE_RECORD_ROOT NUKELAB_UPGRADE_SKIP_ENV_EDIT \
        NUKELAB_UPGRADE_SKIP_STAGE_UPDATE NUKELAB_UPGRADE_WORKER_WAIT_SECONDS \
        NUKELAB_CONTAINER_PREFIX WORKER_HEARTBEAT_STALE_SECONDS \
        COMPOSE_OVERLAYS XDG_RUNTIME_DIR DOCKER_SOCKET \
        DOCTOR_API_BASE_URL DOCTOR_API_PROBE DOCTOR_CONTAINER_PREFIX \
        DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS DOCTOR_INGRESS_RETRIES \
        DOCTOR_INGRESS_RETRY_DELAY_SECONDS; do
        if [ -n "${!key:-}" ]; then
            env_args+=("${key}=${!key}")
        fi
    done

    (
        cd "$DIR" || exit 1
        setsid env "${env_args[@]}" "$DIR/nukelabctl" upgrade --internal --foreground < /dev/null >> "$record_dir/job.log" 2>&1 &
        printf '%s\n' "$!" > "$record_dir/launcher.pid" 2> /dev/null || true
    )
    ok "Upgrade job launched detached (record: $record_dir)"
    info "Watch it with: ./nukelabctl upgrade --status --record-dir $record_dir"
    info "SIGHUP will not kill the job; SIGINT/SIGTERM route to the safe-abort handler."
    return 0
}

# ─── Dry-run and status ────────────────────────────────────────────────────

_upgrade_print_plan() {
    cat << EOF
Upgrade phase plan (previous=${_UPGRADE_PREVIOUS_RELEASE:-?} target=${_UPGRADE_TARGET_RELEASE:-?}):
  1. preflight  doctor --pre-upgrade + record capture
  2. stage      nukelabctl update staging + candidate verification
  3. drain      poll pre-upgrade live-work guard until drained or timeout
  4. barrier    persist maintenance, close ingress, stop old app services
  5. checkpoint pg_dump to the private record dir, sha256, scratch restore
  6. migrate    recreate candidate backend (--pull never), db-migrate --no-backup
  7. readiness  worker/Beat, local doctor, private maintenance clear, local doctor
  8. open       frontend, Traefik, public doctor (close ingress on failure)
EOF
}

_upgrade_dry_run() {
    _UPGRADE_RECORD_DIR=""
    _upgrade_capture_previous_state
    _upgrade_resolve_releases
    _upgrade_print_plan
    # Export-only pins: doctor evaluates the candidate without editing the
    # env file, pulling/building, or writing any record (mutates nothing).
    _upgrade_apply_pins "$_UPGRADE_TARGET_NUKELAB_VERSION" "$_UPGRADE_TARGET_NUKELAB_IMAGE_TAG" false || return 1
    local rc=0
    _upgrade_doctor_pre "$_UPGRADE_TARGET_RELEASE" || rc=$?
    if [ "$rc" -ne 0 ]; then
        _upgrade_log "Dry-run preflight failed (live_work=${_UPGRADE_LIVE_WORK_STATE}); no changes were made."
        _upgrade_log "Hint: to stage without overwriting the previous-release record, run './nukelabctl upgrade --prepare --target-version ${_UPGRADE_TARGET_RELEASE}', stage candidate images with env-override pins/overlays, then './nukelabctl upgrade --resume --record-dir <record>'."
        return 1
    fi
    if ! _upgrade_verify_candidate; then
        _upgrade_log "Dry-run stage verification failed; no changes were made."
        _upgrade_log "Hint: to stage without overwriting the previous-release record, run './nukelabctl upgrade --prepare --target-version ${_UPGRADE_TARGET_RELEASE}', stage candidate images with env-override pins/overlays, then './nukelabctl upgrade --resume --record-dir <record>'."
        return 1
    fi
    ok "Dry-run complete: preflight and stage verification passed; no changes were made."
    return 0
}

_upgrade_prepare() {
    local record_dir=""
    if [ -n "$UPGRADE_RECORD_DIR_OPT" ]; then
        record_dir="$UPGRADE_RECORD_DIR_OPT"
    elif [ -n "${NUKELAB_UPGRADE_RECORD_DIR:-}" ]; then
        record_dir="$NUKELAB_UPGRADE_RECORD_DIR"
    else
        if [ -n "$UPGRADE_TARGET_VERSION_OPT" ]; then
            _UPGRADE_TARGET_RELEASE="$UPGRADE_TARGET_VERSION_OPT"
        else
            _UPGRADE_TARGET_RELEASE="$(_upgrade_checkout_version)"
        fi
        record_dir=$(_upgrade_resolve_new_record_dir)
    fi
    if [ -f "$record_dir/state.env" ]; then
        die "Upgrade record already exists: ${record_dir}; choose a new --record-dir."
    fi
    if ! _upgrade_ensure_record_dir "$record_dir"; then
        die "Could not create upgrade record directory: ${record_dir}"
    fi
    _UPGRADE_RECORD_DIR="$record_dir"
    if ! _upgrade_acquire_lock "$record_dir"; then
        return 1
    fi
    if ! _upgrade_refuse_other_active "$(_upgrade_records_root)"; then
        _upgrade_release_lock
        return 1
    fi
    _UPGRADE_PHASE="prepared"
    _UPGRADE_STATUS="prepared"
    _UPGRADE_MODE="forward"
    _UPGRADE_CREATED_UTC="$(_upgrade_now_utc)"
    _upgrade_capture_previous_state
    if ! _upgrade_snapshot_previous_bundle; then
        _upgrade_release_lock
        die "Could not snapshot the previous release overlay/config state into ${record_dir}."
    fi
    _upgrade_resolve_releases
    local rev=""
    rev=$(_upgrade_current_revision)
    if [ -n "$rev" ]; then
        _UPGRADE_PRE_REVISION="$rev"
    fi
    if ! _upgrade_write_state; then
        _upgrade_release_lock
        die "Could not write upgrade record state in ${record_dir}."
    fi
    _upgrade_release_lock
    ok "Upgrade record prepared: previous=${_UPGRADE_PREVIOUS_RELEASE:-unknown} target=${_UPGRADE_TARGET_RELEASE:-unknown} (record: ${record_dir})"
    info "Recorded previous release source=${_UPGRADE_PREVIOUS_VERSION_SOURCE:-unknown} env_pins_agree=${_UPGRADE_PREVIOUS_ENV_PINS_AGREE:-unknown} config_files=${_UPGRADE_PREVIOUS_CONFIG_COUNT:-0}"
    info "Stage the candidate without editing .env first: use process env pins or COMPOSE_OVERLAYS with ./nukelabctl --skip-port-check update, update site overlays only after this capture, then run './nukelabctl upgrade --resume --record-dir ${record_dir}'."
    return 0
}

_upgrade_status() {
    local found=""
    found=$(_upgrade_find_record false) || found=""
    if [ -z "$found" ]; then
        die "No upgrade record found under $(_upgrade_records_root); pass --record-dir <dir>."
    fi
    _UPGRADE_RECORD_DIR="$found"
    _upgrade_load_state "$found/state.env" || true
    printf 'Upgrade record: %s\n' "$found"
    printf 'Phase: %s\n' "${_UPGRADE_PHASE:-unknown}"
    printf 'Status: %s\n' "${_UPGRADE_STATUS:-unknown}"
    printf 'Mode: %s\n' "${_UPGRADE_MODE:-forward}"
    printf 'Previous release: %s\n' "${_UPGRADE_PREVIOUS_RELEASE:-unknown}"
    printf 'Previous version source: %s\n' "${_UPGRADE_PREVIOUS_VERSION_SOURCE:-unknown}"
    printf 'Previous env pins agree: %s\n' "${_UPGRADE_PREVIOUS_ENV_PINS_AGREE:-unknown}"
    printf 'Previous config files recorded: %s\n' "${_UPGRADE_PREVIOUS_CONFIG_COUNT:-0}"
    printf 'Target release: %s\n' "${_UPGRADE_TARGET_RELEASE:-unknown}"
    printf 'Pre-migration revision: %s\n' "${_UPGRADE_PRE_REVISION:-unknown}"
    printf 'Post-migration revision: %s\n' "${_UPGRADE_POST_MIGRATE_REVISION:-unknown}"
    printf 'Checkpoint: %s\n' "${_UPGRADE_CHECKPOINT_PATH:-none}"
    printf 'Checkpoint sha256: %s\n' "${_UPGRADE_CHECKPOINT_SHA256:-none}"
    printf 'Updated: %s\n' "${_UPGRADE_UPDATED_UTC:-unknown}"
    if _upgrade_lock_held_at "$found/.upgrade.lock"; then
        printf 'Lock: held by another upgrade job\n'
    else
        printf 'Lock: free\n'
    fi
    if [ -f "$found/job.log" ]; then
        printf '%s\n' "--- job.log (tail) ---"
        tail -n 50 "$found/job.log"
    fi
    return 0
}

# ─── Command contract ──────────────────────────────────────────────────────

parse_upgrade_args() {
    UPGRADE_DRY_RUN=false
    UPGRADE_STATUS=false
    UPGRADE_RESUME=false
    UPGRADE_ROLLBACK=false
    UPGRADE_PREPARE=false
    UPGRADE_FOREGROUND=false
    UPGRADE_INTERNAL=false
    UPGRADE_RECORD_DIR_OPT=""
    UPGRADE_TARGET_VERSION_OPT=""
    UPGRADE_PREVIOUS_VERSION_OPT=""
    UPGRADE_TARGET_IMAGE_TAG_OPT=""
    UPGRADE_EXPECTED_REVISION_OPT=""
    UPGRADE_MODE_OPT=""
    UPGRADE_DRAIN_TIMEOUT_OPT=""
    UPGRADE_DRAIN_POLL_OPT=""
    if [ "${NUKELAB_UPGRADE_INTERNAL:-}" = "1" ]; then
        UPGRADE_INTERNAL=true
        UPGRADE_FOREGROUND=true
    fi
    if [ -n "${NUKELAB_UPGRADE_TARGET_VERSION:-}" ]; then
        UPGRADE_TARGET_VERSION_OPT="$NUKELAB_UPGRADE_TARGET_VERSION"
    fi
    if [ -n "${NUKELAB_UPGRADE_PREVIOUS_VERSION:-}" ]; then
        UPGRADE_PREVIOUS_VERSION_OPT="$NUKELAB_UPGRADE_PREVIOUS_VERSION"
    fi
    if [ -n "${NUKELAB_UPGRADE_TARGET_IMAGE_TAG:-}" ]; then
        UPGRADE_TARGET_IMAGE_TAG_OPT="$NUKELAB_UPGRADE_TARGET_IMAGE_TAG"
    fi
    if [ -n "${NUKELAB_UPGRADE_EXPECTED_REVISION:-}" ]; then
        UPGRADE_EXPECTED_REVISION_OPT="$NUKELAB_UPGRADE_EXPECTED_REVISION"
    fi

    while [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; do
        case "${EXTRA_ARGS[0]}" in
            --dry-run)
                UPGRADE_DRY_RUN=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --status)
                UPGRADE_STATUS=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --resume)
                UPGRADE_RESUME=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --rollback)
                UPGRADE_ROLLBACK=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --prepare)
                UPGRADE_PREPARE=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --foreground)
                UPGRADE_FOREGROUND=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --detached)
                UPGRADE_FOREGROUND=false
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --internal)
                UPGRADE_INTERNAL=true
                UPGRADE_FOREGROUND=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --record-dir)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]] || [ -z "${EXTRA_ARGS[1]:-}" ]; then
                    die "Missing value for upgrade --record-dir"
                fi
                UPGRADE_RECORD_DIR_OPT="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --record-dir=*)
                UPGRADE_RECORD_DIR_OPT="${EXTRA_ARGS[0]#*=}"
                [ -n "$UPGRADE_RECORD_DIR_OPT" ] || die "Missing value for upgrade --record-dir"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --target-version)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]] || [ -z "${EXTRA_ARGS[1]:-}" ]; then
                    die "Missing value for upgrade --target-version"
                fi
                UPGRADE_TARGET_VERSION_OPT="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --target-version=*)
                UPGRADE_TARGET_VERSION_OPT="${EXTRA_ARGS[0]#*=}"
                [ -n "$UPGRADE_TARGET_VERSION_OPT" ] || die "Missing value for upgrade --target-version"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --previous-version)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]] || [ -z "${EXTRA_ARGS[1]:-}" ]; then
                    die "Missing value for upgrade --previous-version"
                fi
                UPGRADE_PREVIOUS_VERSION_OPT="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --previous-version=*)
                UPGRADE_PREVIOUS_VERSION_OPT="${EXTRA_ARGS[0]#*=}"
                [ -n "$UPGRADE_PREVIOUS_VERSION_OPT" ] || die "Missing value for upgrade --previous-version"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --target-image-tag)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]] || [ -z "${EXTRA_ARGS[1]:-}" ]; then
                    die "Missing value for upgrade --target-image-tag"
                fi
                UPGRADE_TARGET_IMAGE_TAG_OPT="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --target-image-tag=*)
                UPGRADE_TARGET_IMAGE_TAG_OPT="${EXTRA_ARGS[0]#*=}"
                [ -n "$UPGRADE_TARGET_IMAGE_TAG_OPT" ] || die "Missing value for upgrade --target-image-tag"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --expected-revision)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]] || [ -z "${EXTRA_ARGS[1]:-}" ]; then
                    die "Missing value for upgrade --expected-revision"
                fi
                UPGRADE_EXPECTED_REVISION_OPT="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --expected-revision=*)
                UPGRADE_EXPECTED_REVISION_OPT="${EXTRA_ARGS[0]#*=}"
                [ -n "$UPGRADE_EXPECTED_REVISION_OPT" ] || die "Missing value for upgrade --expected-revision"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --drain-timeout)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]] || [ -z "${EXTRA_ARGS[1]:-}" ]; then
                    die "Missing value for upgrade --drain-timeout"
                fi
                UPGRADE_DRAIN_TIMEOUT_OPT="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --drain-timeout=*)
                UPGRADE_DRAIN_TIMEOUT_OPT="${EXTRA_ARGS[0]#*=}"
                [ -n "$UPGRADE_DRAIN_TIMEOUT_OPT" ] || die "Missing value for upgrade --drain-timeout"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --drain-poll)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]] || [ -z "${EXTRA_ARGS[1]:-}" ]; then
                    die "Missing value for upgrade --drain-poll"
                fi
                UPGRADE_DRAIN_POLL_OPT="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --drain-poll=*)
                UPGRADE_DRAIN_POLL_OPT="${EXTRA_ARGS[0]#*=}"
                [ -n "$UPGRADE_DRAIN_POLL_OPT" ] || die "Missing value for upgrade --drain-poll"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --mode)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]] || [ -z "${EXTRA_ARGS[1]:-}" ]; then
                    die "Missing value for upgrade --mode"
                fi
                UPGRADE_MODE_OPT="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --mode=*)
                UPGRADE_MODE_OPT="${EXTRA_ARGS[0]#*=}"
                [ -n "$UPGRADE_MODE_OPT" ] || die "Missing value for upgrade --mode"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --help | -h)
                help_upgrade
                exit 0
                ;;
            --*)
                die "Unknown option for upgrade: ${EXTRA_ARGS[0]}"
                ;;
            *)
                die "Unexpected argument for upgrade: ${EXTRA_ARGS[0]}"
                ;;
        esac
    done

    # A bare positional (the dispatcher's TARGET) is a record directory for
    # --status/--resume/--rollback, or a target version for a fresh/prepare run.
    if [ -n "${TARGET:-}" ] && [ "$TARGET" != "all" ]; then
        if { $UPGRADE_STATUS || $UPGRADE_RESUME || $UPGRADE_ROLLBACK; } && [ -z "$UPGRADE_RECORD_DIR_OPT" ]; then
            UPGRADE_RECORD_DIR_OPT="$TARGET"
        elif [ -z "$UPGRADE_TARGET_VERSION_OPT" ] && ! $UPGRADE_STATUS && ! $UPGRADE_RESUME && ! $UPGRADE_ROLLBACK \
            && [[ "$TARGET" =~ ^[A-Za-z0-9._+-]{1,64}$ ]]; then
            UPGRADE_TARGET_VERSION_OPT="$TARGET"
        else
            die "Unexpected argument for upgrade: $TARGET"
        fi
    fi

    if $UPGRADE_STATUS && { $UPGRADE_DRY_RUN || $UPGRADE_RESUME || $UPGRADE_ROLLBACK || $UPGRADE_PREPARE; }; then
        die "upgrade --status cannot be combined with --dry-run, --prepare, --resume, or --rollback"
    fi
    if $UPGRADE_DRY_RUN && { $UPGRADE_RESUME || $UPGRADE_ROLLBACK || $UPGRADE_PREPARE; }; then
        die "upgrade --dry-run cannot be combined with --prepare, --resume, or --rollback"
    fi
    if $UPGRADE_PREPARE && { $UPGRADE_RESUME || $UPGRADE_ROLLBACK; }; then
        die "upgrade --prepare cannot be combined with --resume or --rollback"
    fi
    if $UPGRADE_RESUME && $UPGRADE_ROLLBACK; then
        die "upgrade --resume and --rollback are mutually exclusive"
    fi
    if [ -n "$UPGRADE_TARGET_VERSION_OPT" ] && [[ ! "$UPGRADE_TARGET_VERSION_OPT" =~ ^[A-Za-z0-9._+-]{1,64}$ ]]; then
        die "Invalid value for upgrade --target-version: $UPGRADE_TARGET_VERSION_OPT"
    fi
    if [ -n "$UPGRADE_PREVIOUS_VERSION_OPT" ] && [[ ! "$UPGRADE_PREVIOUS_VERSION_OPT" =~ ^[A-Za-z0-9._+-]{1,64}$ ]]; then
        die "Invalid value for upgrade --previous-version: $UPGRADE_PREVIOUS_VERSION_OPT"
    fi
    if [ -n "$UPGRADE_TARGET_IMAGE_TAG_OPT" ] && [[ ! "$UPGRADE_TARGET_IMAGE_TAG_OPT" =~ ^[A-Za-z0-9._+:@-]{1,128}$ ]]; then
        die "Invalid value for upgrade --target-image-tag: $UPGRADE_TARGET_IMAGE_TAG_OPT"
    fi
    if [ -n "$UPGRADE_EXPECTED_REVISION_OPT" ] && [[ ! "$UPGRADE_EXPECTED_REVISION_OPT" =~ ^[A-Za-z0-9._+-]{1,64}$ ]]; then
        die "Invalid value for upgrade --expected-revision: $UPGRADE_EXPECTED_REVISION_OPT"
    fi
    if [ -n "$UPGRADE_DRAIN_TIMEOUT_OPT" ] && [[ ! "$UPGRADE_DRAIN_TIMEOUT_OPT" =~ ^[0-9]+$ ]]; then
        die "Invalid value for upgrade --drain-timeout: $UPGRADE_DRAIN_TIMEOUT_OPT (seconds)"
    fi
    if [ -n "$UPGRADE_DRAIN_POLL_OPT" ] && [[ ! "$UPGRADE_DRAIN_POLL_OPT" =~ ^[0-9]+$ ]]; then
        die "Invalid value for upgrade --drain-poll: $UPGRADE_DRAIN_POLL_OPT (seconds)"
    fi
    case "$UPGRADE_MODE_OPT" in
        "" | fresh | resume | rollback) ;;
        *) die "Invalid value for upgrade --mode: $UPGRADE_MODE_OPT" ;;
    esac
    return 0
}

cmd_upgrade() {
    if $UPGRADE_STATUS; then
        _upgrade_status
        return $?
    fi
    if $UPGRADE_DRY_RUN; then
        _upgrade_dry_run
        return $?
    fi
    if $UPGRADE_PREPARE; then
        _upgrade_prepare
        return $?
    fi
    if $UPGRADE_INTERNAL || $UPGRADE_FOREGROUND; then
        _upgrade_run_job
        return $?
    fi

    # Detached launch: sanitize the environment, resolve HOME for detached
    # service contexts, new session via setsid, stdin detached.
    local mode="fresh"
    if $UPGRADE_ROLLBACK; then
        mode="rollback"
    elif $UPGRADE_RESUME; then
        mode="resume"
    fi
    local record_dir=""
    if [ "$mode" = "fresh" ]; then
        if [ -n "$UPGRADE_TARGET_VERSION_OPT" ]; then
            _UPGRADE_TARGET_RELEASE="$UPGRADE_TARGET_VERSION_OPT"
        else
            _UPGRADE_TARGET_RELEASE="$(_upgrade_checkout_version)"
        fi
        record_dir=$(_upgrade_resolve_new_record_dir)
    else
        record_dir=$(_upgrade_find_record true || true)
        if [ -z "$record_dir" ] && [ "$mode" = "rollback" ]; then
            record_dir=$(_upgrade_find_record false || true)
        fi
        if [ -z "$record_dir" ]; then
            if [ -n "$UPGRADE_RECORD_DIR_OPT" ]; then
                record_dir="$UPGRADE_RECORD_DIR_OPT"
            elif [ -n "${NUKELAB_UPGRADE_RECORD_DIR:-}" ]; then
                record_dir="$NUKELAB_UPGRADE_RECORD_DIR"
            else
                die "No active upgrade record found to ${mode}; pass --record-dir <dir>."
            fi
        fi
    fi
    _upgrade_launch_detached "$mode" "$record_dir"
    return $?
}

help_upgrade() {
    cat <<- EOF
${BOLD}Usage:${RESET} ./nukelabctl upgrade [options]
${BOLD}       :${RESET} ./nukelabctl upgrade --dry-run [--target-version <ver>]
${BOLD}       :${RESET} ./nukelabctl upgrade --prepare [--record-dir <dir>] [--target-version <ver>]
${BOLD}       :${RESET} ./nukelabctl upgrade --status [--record-dir <dir>]
${BOLD}       :${RESET} ./nukelabctl upgrade --resume [--record-dir <dir>]
${BOLD}       :${RESET} ./nukelabctl upgrade --rollback [--record-dir <dir>]

Run the shipped pinned-release upgrade as resumable phases: preflight,
stage, drain, barrier, checkpoint, migrate, readiness, open. A fresh run
launches detached (setsid, stdin detached, sanitized env) and writes a
private record (state.env + job.log, no secrets) under
/var/backups/nukelab/upgrades/<UTC>-<target> by default; set
NUKELAB_UPGRADE_RECORD_DIR for an explicit record directory. The job holds
a flock on the record lockfile and refuses to start beside another active
record. SIGHUP never kills the job; SIGINT/SIGTERM close ingress (if
opened), stop application services, and keep data services and the record.

${BOLD}Options:${RESET}
  --dry-run                 Preflight + stage verification only; print the
                            phase plan and mutate nothing
  --prepare                 Capture the running previous release identity,
                            env pins, effective config hashes and overlay
                            snapshot into a private record before editing
                            pins/overlays; does not start or stop services
  --status                  Show recorded phase and job.log tail
  --resume                  Re-check agreement with the record (revision,
                            checkpoint hash, data-container IDs), then
                            continue from the recorded phase
  --rollback                Image-only rollback on a compatible schema:
                            restore previous pins, verify previous release,
                            never migrate or restore the database
  --foreground              Run in this shell instead of detached
  --record-dir <dir>        Explicit upgrade record directory
  --target-version <ver>    Candidate release (default: resolved checkout
                            version, leading v stripped)
  --previous-version <ver>  Deployed release (default: recorded pins)
  --target-image-tag <tag>  Candidate image tag (default: target version)
  --expected-revision <rev> Expected post-migration Alembic revision
  --drain-timeout <sec>     Live-work drain budget (default 1800)
  --drain-poll <sec>        Drain poll interval (default 15)
  --help, -h                Show this help

${BOLD}Environment:${RESET}
  NUKELAB_UPGRADE_RECORD_DIR        Explicit record directory for this job
  NUKELAB_UPGRADE_RECORD_ROOT       Records root for --status/--resume
  NUKELAB_UPGRADE_SKIP_ENV_EDIT   Set to true to skip rewriting the
                                    NUKELAB_VERSION/NUKELAB_IMAGE_TAG pins
                                    in the active env file
  NUKELAB_UPGRADE_SKIP_STAGE_UPDATE
                                    Set to true to skip the stage pull/
                                    build and only verify locally staged
                                    pinned candidate images (disposable
                                    rehearsals that pre-stage local images)
  NUKELAB_UPGRADE_WORKER_WAIT_SECONDS
                                    Bounded wait for the just-started
                                    worker's first heartbeat before local
                                    readiness (default 120)

${BOLD}Examples:${RESET}
  ./nukelabctl upgrade --dry-run --target-version 2.5.0
  ./nukelabctl upgrade --prepare --record-dir /var/backups/nukelab/upgrades/2.5.0 --target-version 2.5.0
  ./nukelabctl upgrade --target-version 2.5.0 --previous-version 2.4.1
  ./nukelabctl upgrade --status
  ./nukelabctl upgrade --resume
  ./nukelabctl upgrade --rollback --record-dir /var/backups/nukelab/upgrades/<UTC>-2.5.0
EOF
}
