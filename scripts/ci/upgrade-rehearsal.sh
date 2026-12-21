#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Isolated production-upgrade rehearsal for NukeLab.
#
# Usage: scripts/ci/upgrade-rehearsal.sh <prepare|forward|fallback|verify|cleanup|all>
#
# The script never touches the operator checkout, the `nukelab` or
# `nukelab-dev` Compose projects, production mounts, queues, or networks. It
# renders a private Compose overlay that prefixes every container name, named
# volume, and network with REHEARSAL_PROJECT and moves Traefik to high host
# ports. PostgreSQL runs in its own project; the fixture database, private
# volume, and backup directories live under REHEARSAL_WORK_DIR.
#
# One Compose command is resolved at startup and reused for every harness
# invocation and shipped nukelabctl subprocess. A pre-set COMPOSE (a path or a
# multi-word command) wins over detection; the resolved executable/version is
# recorded in summary.env.
#
# The release rehearsal is strict by default. REHEARSAL_STRICT=true drives
# the shipped `./nukelabctl upgrade` controller (foreground, private record
# directory under the work directory) for the whole forward cutover; a skip,
# fallback to the hand-stepped path, or failure fails the rehearsal. The
# controller pre-stages pinned local images through the harness retagging, so
# its stage pull/build is skipped via NUKELAB_UPGRADE_SKIP_STAGE_UPDATE while
# its local candidate verification still runs. REHEARSAL_STRICT=false keeps
# the older hand-stepped diagnostic path for local debugging only; the
# controller fault injections (session-loss, migration-kill, writer-failure)
# require the strict path because they drive real controller attempts.
#
# Inputs:
#   REHEARSAL_PROJECT                    Compose project (default: generated)
#   REHEARSAL_WORK_DIR                   Private work dir (default: /tmp/<project>)
#   REHEARSAL_PREVIOUS_BACKEND_IMAGE     Previous backend image or image ID
#   REHEARSAL_PREVIOUS_FRONTEND_IMAGE    Previous frontend image or image ID
#   REHEARSAL_CANDIDATE_BACKEND_IMAGE    Candidate backend image or image ID
#   REHEARSAL_CANDIDATE_FRONTEND_IMAGE   Candidate frontend image or image ID
#   REHEARSAL_PREVIOUS_VERSION           Default: 2.5.1
#   REHEARSAL_CANDIDATE_VERSION          Candidate release version (default: 2.6.0)
#   REHEARSAL_BASELINE_REVISION          Default: 0af8d939f206
#   REHEARSAL_PREVIOUS_HEAD              Previous release Alembic head (default: c21f9e8a7b42)
#   REHEARSAL_EXPECTED_HEAD              Candidate Alembic head (default: c21f9e8a7b42)
#   REHEARSAL_UPGRADE_TIMEOUT_SECONDS    Shipped-controller forward bound (default: 1800)
#   REHEARSAL_INJECT                     Comma list: missing-home,
#                                        transient-ingress, failed-startup,
#                                        interrupted, session-loss,
#                                        migration-kill, writer-failure.
#                                        Persisted maintenance, private
#                                        clearing and public recovery are
#                                        always exercised. The controller
#                                        injections run as bounded attempts
#                                        inside the strict forward phase:
#                                        writer-failure poisons the candidate
#                                        backend and expects the migrate gate
#                                        to fail closed, migration-kill
#                                        SIGKILLs Alembic mid-migration and
#                                        requires agreement-checked resume,
#                                        and session-loss launches the
#                                        controller detached and SIGHUPs the
#                                        launcher (SSH loss) while the job
#                                        must survive and complete.
#
# Additional controls:
#   COMPOSE                              Optional Compose path or command
#   REHEARSAL_FRESH_INSTALL=true         Empty database; candidate creates schema
#   REHEARSAL_PGBOUNCER=true|false|auto  Default: auto (enabled when overlay exists)
#   REHEARSAL_HTTP_PORT                  Default: 18080
#   REHEARSAL_HTTPS_PORT                 Default: 18443
#   REHEARSAL_STRICT=true|false          Default: true (release requirement)
#   REHEARSAL_CTL_MODE=auto|nukelabctl|compose
#   REHEARSAL_FORCE_DB_MIGRATE_FAILURE   Test-only strict-failure injection
#   REHEARSAL_INJECT_STOP_FAILURE=true  Test-only ingress-stop failure
#   REHEARSAL_INJECT_CHECKPOINT_FAILURE=true
#                                        Test-only checkpoint failure
#   REHEARSAL_INJECT_HISTORICAL_HEARTBEAT=true
#                                        Seed a fresh historical worker row
#                                        and prove it fails readiness
#   REHEARSAL_DB_MIGRATE_TIMEOUT_SECONDS Default: 600
#   REHEARSAL_REQUIRE_INJECTION_PASS     Default: true
#   REHEARSAL_REQUIRE_SHARED_OVERRIDES   Default: false
#   REHEARSAL_DRY_RUN=true               Prepare files only; no Docker required
#   REHEARSAL_VERIFY_FILES_ONLY=true     Validate evidence without probing Docker
#   REHEARSAL_RESUME=true                Reuse an existing work directory

set -euo pipefail
set -E

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" > /dev/null 2>&1 && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." > /dev/null 2>&1 && pwd)"
FIXTURE_DIR="$SCRIPT_DIR/fixtures"

REHEARSAL_PROJECT="${REHEARSAL_PROJECT:-}"
REHEARSAL_WORK_DIR="${REHEARSAL_WORK_DIR:-}"
REHEARSAL_PREVIOUS_BACKEND_IMAGE="${REHEARSAL_PREVIOUS_BACKEND_IMAGE:-}"
REHEARSAL_PREVIOUS_FRONTEND_IMAGE="${REHEARSAL_PREVIOUS_FRONTEND_IMAGE:-}"
REHEARSAL_CANDIDATE_BACKEND_IMAGE="${REHEARSAL_CANDIDATE_BACKEND_IMAGE:-}"
REHEARSAL_CANDIDATE_FRONTEND_IMAGE="${REHEARSAL_CANDIDATE_FRONTEND_IMAGE:-}"
REHEARSAL_PREVIOUS_VERSION="${REHEARSAL_PREVIOUS_VERSION:-2.5.1}"
REHEARSAL_CANDIDATE_VERSION="${REHEARSAL_CANDIDATE_VERSION:-2.6.0}"
REHEARSAL_BASELINE_REVISION="${REHEARSAL_BASELINE_REVISION:-0af8d939f206}"
REHEARSAL_PREVIOUS_HEAD="${REHEARSAL_PREVIOUS_HEAD:-c21f9e8a7b42}"
REHEARSAL_EXPECTED_HEAD="${REHEARSAL_EXPECTED_HEAD:-c21f9e8a7b42}"
REHEARSAL_UPGRADE_TIMEOUT_SECONDS="${REHEARSAL_UPGRADE_TIMEOUT_SECONDS:-1800}"
REHEARSAL_INJECT="${REHEARSAL_INJECT:-}"

REHEARSAL_FRESH_INSTALL="${REHEARSAL_FRESH_INSTALL:-false}"
REHEARSAL_OLDER_SCHEMA_CHECK="${REHEARSAL_OLDER_SCHEMA_CHECK:-false}"
REHEARSAL_PGBOUNCER="${REHEARSAL_PGBOUNCER:-auto}"
REHEARSAL_WORKER_SESSION_COMPAT="${REHEARSAL_WORKER_SESSION_COMPAT:-auto}"
REHEARSAL_HTTP_PORT="${REHEARSAL_HTTP_PORT:-18080}"
REHEARSAL_HTTPS_PORT="${REHEARSAL_HTTPS_PORT:-18443}"
REHEARSAL_PGBOUNCER_PORT="${REHEARSAL_PGBOUNCER_PORT:-16432}"
REHEARSAL_STRICT="${REHEARSAL_STRICT:-true}"
REHEARSAL_CTL_MODE="${REHEARSAL_CTL_MODE:-auto}"
REHEARSAL_FORCE_DB_MIGRATE_FAILURE="${REHEARSAL_FORCE_DB_MIGRATE_FAILURE:-false}"
REHEARSAL_INJECT_STOP_FAILURE="${REHEARSAL_INJECT_STOP_FAILURE:-false}"
REHEARSAL_INJECT_CHECKPOINT_FAILURE="${REHEARSAL_INJECT_CHECKPOINT_FAILURE:-false}"
REHEARSAL_INJECT_HISTORICAL_HEARTBEAT="${REHEARSAL_INJECT_HISTORICAL_HEARTBEAT:-false}"
REHEARSAL_DB_MIGRATE_TIMEOUT_SECONDS="${REHEARSAL_DB_MIGRATE_TIMEOUT_SECONDS:-600}"
REHEARSAL_REQUIRE_INJECTION_PASS="${REHEARSAL_REQUIRE_INJECTION_PASS:-true}"
REHEARSAL_REQUIRE_SHARED_OVERRIDES="${REHEARSAL_REQUIRE_SHARED_OVERRIDES:-false}"
REHEARSAL_DRY_RUN="${REHEARSAL_DRY_RUN:-false}"
REHEARSAL_VERIFY_FILES_ONLY="${REHEARSAL_VERIFY_FILES_ONLY:-false}"
REHEARSAL_VERIFY_LIVE="${REHEARSAL_VERIFY_LIVE:-auto}"
REHEARSAL_RESUME="${REHEARSAL_RESUME:-false}"
REHEARSAL_PUBLIC_TIMEOUT_SECONDS="${REHEARSAL_PUBLIC_TIMEOUT_SECONDS:-300}"
REHEARSAL_WORKER_TIMEOUT_SECONDS="${REHEARSAL_WORKER_TIMEOUT_SECONDS:-120}"
REHEARSAL_PROBE_RETRIES="${REHEARSAL_PROBE_RETRIES:-5}"
REHEARSAL_PROBE_DELAY_SECONDS="${REHEARSAL_PROBE_DELAY_SECONDS:-2}"

CMD=""
MUTATING=false
ENGINE=""
COMPOSE_CMD=""
COMPOSE_VERSION=""
COMPOSE_ARGV=()
WORK_DIR=""
PROJECT=""
SUMMARY_ENV=""
SUMMARY_JSON=""
ENV_FILE=""
BASE_OVERLAY=""
IMAGES_OVERLAY=""
SITE_OVERLAY=""
PGBOUNCER_OVERLAY=""
COMPAT_OVERLAY=""
WRITER_FAILURE_OVERLAY=""
WRITER_POISON_ACTIVE=false
TRAEFIK_CONFIG=""
STATE_FILE=""
EVIDENCE_DIR=""
UPGRADE_RECORD_DIR=""
REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE=false
FALLBACK_MODE=""
FALLBACK_CHECKPOINT_PATH=""
FALLBACK_CHECKPOINT_STAMP=""
CHECKPOINT_FILE=""
FIXTURE_VOLUME=""
PINNED_PREVIOUS_BACKEND=""
PINNED_PREVIOUS_FRONTEND=""
PINNED_CANDIDATE_BACKEND=""
PINNED_CANDIDATE_FRONTEND=""
PREVIOUS_BACKEND_DIGEST_REF=""
PREVIOUS_FRONTEND_DIGEST_REF=""
CANDIDATE_BACKEND_DIGEST_REF=""
CANDIDATE_FRONTEND_DIGEST_REF=""
SETTINGS_KEYS_DIR=""
PREVIOUS_BACKEND_ID=""
PREVIOUS_FRONTEND_ID=""
CANDIDATE_BACKEND_ID=""
CANDIDATE_FRONTEND_ID=""
PGBOUNCER_ENABLED=false
COMPAT_ACTIVE=false
CURRENT_PHASE=""
DB_USER="nukelab"
DB_NAME="nukelab"
DB_PASSWORD="rehearsal-db-password-not-a-secret"
DIRECT_DATABASE_URL=""
CTL_DOCTOR_API_PROBE=""

# ─── Logging and failure handling ──────────────────────────────────────────

say() { printf '▶ %s\n' "$*"; }
ok() { printf '✓ %s\n' "$*"; }
warn() { printf '⚠ %s\n' "$*" >&2; }
err() { printf '✗ %s\n' "$*" >&2; }

usage() {
    cat << 'EOF'
Usage: scripts/ci/upgrade-rehearsal.sh <prepare|forward|fallback|verify|cleanup|all>

Run an isolated production-upgrade rehearsal. Every phase reads the same
REHEARSAL_PROJECT and REHEARSAL_WORK_DIR. Run all phases from the checkout.

Phases:
  prepare   Render isolation files, create the baseline schema and fixtures,
            start the previous stack, and record the outage baseline.
  forward   Drive the shipped ./nukelabctl upgrade controller (strict mode)
            to REHEARSAL_EXPECTED_HEAD, then run harness verifications.
  fallback  When previous/candidate heads differ, restore the controller
            checkpoint (--stamp) and boot previous images; when heads match,
            switch images only on the live schema. Prove fixture writes
            survive (restore path: post-checkpoint DB writes are discarded).
  verify    Validate summary.env/summary.json and the live state when present.
  cleanup   Remove only resources owned by the rehearsal project.
  all       prepare, forward, fallback, verify.

Inputs:
  REHEARSAL_PROJECT                    Compose project (nukelab-rehearsal-<id>)
  REHEARSAL_WORK_DIR                   Private work directory
  REHEARSAL_PREVIOUS_BACKEND_IMAGE     Previous backend image or image ID
  REHEARSAL_PREVIOUS_FRONTEND_IMAGE    Previous frontend image or image ID
  REHEARSAL_CANDIDATE_BACKEND_IMAGE    Candidate backend image or image ID
  REHEARSAL_CANDIDATE_FRONTEND_IMAGE   Candidate frontend image or image ID
  REHEARSAL_PREVIOUS_VERSION           Default: 2.5.1
  REHEARSAL_CANDIDATE_VERSION          Candidate release version (default: 2.6.0)
  REHEARSAL_BASELINE_REVISION          Default: 0af8d939f206
  REHEARSAL_PREVIOUS_HEAD              Default: c21f9e8a7b42
  REHEARSAL_EXPECTED_HEAD              Default: c21f9e8a7b42
  REHEARSAL_UPGRADE_TIMEOUT_SECONDS    Default: 1800
  REHEARSAL_INJECT                     missing-home, transient-ingress,
                                       failed-startup, interrupted,
                                       session-loss, migration-kill,
                                       writer-failure
                                       (persisted maintenance, private clearing
                                       and public recovery always run; the
                                       controller injections require strict
                                       mode and sequence bounded controller
                                       attempts inside the forward phase)

Controls:
  COMPOSE                              Compose path or multi-word command
  REHEARSAL_FRESH_INSTALL=true         Candidate creates the schema on an empty DB
  REHEARSAL_OLDER_SCHEMA_CHECK=true    Optional 0af8 -> head scratch-database check
  REHEARSAL_PGBOUNCER=true|false|auto  Default: auto
  REHEARSAL_HTTP_PORT                  Default: 18080
  REHEARSAL_HTTPS_PORT                 Default: 18443
  REHEARSAL_STRICT=true|false          Default: true; shipped paths are required
  REHEARSAL_CTL_MODE=auto|nukelabctl|compose
  REHEARSAL_FORCE_DB_MIGRATE_FAILURE   Test-only strict-migration failure path
  REHEARSAL_INJECT_STOP_FAILURE        Test-only ingress-stop failure
  REHEARSAL_INJECT_CHECKPOINT_FAILURE  Test-only checkpoint failure
  REHEARSAL_INJECT_HISTORICAL_HEARTBEAT Test-only historical heartbeat
  REHEARSAL_DB_MIGRATE_TIMEOUT_SECONDS Default: 600
  REHEARSAL_REQUIRE_INJECTION_PASS     Default: true
  REHEARSAL_REQUIRE_SHARED_OVERRIDES   Default: false
  REHEARSAL_DRY_RUN=true               Prepare files only; no Docker required
  REHEARSAL_VERIFY_FILES_ONLY=true     Validate evidence without probing Docker
  REHEARSAL_RESUME=true                Reuse an existing work directory

Evidence: REHEARSAL_WORK_DIR/summary.env and summary.json.
EOF
}

_mark_failed() {
    local message="$1"
    [ "$MUTATING" = "true" ] || return 0
    [ -n "$SUMMARY_ENV" ] && [ -f "$SUMMARY_ENV" ] || return 0
    _summary_set REHEARSAL_STATUS failed
    _summary_set REHEARSAL_ERROR "$(printf '%s' "$message" | tr '\n' ' ' | cut -c1-500)"
    _write_summary_json 2> /dev/null || true
}

die() {
    err "$*"
    _mark_failed "$*"
    exit 1
}

_on_exit() {
    local rc=$?
    if [ "$rc" -ne 0 ] && [ "$MUTATING" = "true" ]; then
        local status
        status="$(_summary_get REHEARSAL_STATUS 2> /dev/null || true)"
        if [ "$status" != "failed" ]; then
            _mark_failed "unexpected failure (exit ${rc})"
        fi
    fi
}
trap '_on_exit' EXIT

# ─── Summary evidence ──────────────────────────────────────────────────────

_summary_set() {
    local key="$1"
    local value="${2:-}"
    [ -n "$SUMMARY_ENV" ] || return 0
    value="${value//$'\n'/ }"
    value="${value//$'\r'/}"
    local tmp="${SUMMARY_ENV}.tmp.$$"
    if [ -f "$SUMMARY_ENV" ]; then
        grep -v "^${key}=" "$SUMMARY_ENV" > "$tmp" || true
    else
        : > "$tmp"
    fi
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
    LC_ALL=C sort "$tmp" > "$SUMMARY_ENV"
    rm -f "$tmp"
}

_summary_get() {
    local key="$1"
    [ -n "$SUMMARY_ENV" ] && [ -f "$SUMMARY_ENV" ] || return 1
    sed -n "s/^${key}=//p" "$SUMMARY_ENV" | tail -n 1
}

_write_summary_json() {
    command -v python3 > /dev/null 2>&1 \
        || die "python3 is required to write summary.json"
    python3 "$FIXTURE_DIR/summary_to_json.py" "$SUMMARY_ENV" "$SUMMARY_JSON"
}

_record_check() {
    local name="${1^^}"
    name="${name//-/_}"
    _summary_set "REHEARSAL_CHECK_${name}" "$2"
}

_record_injection() {
    local injection="${1^^}"
    local field="${2^^}"
    injection="${injection//-/_}"
    field="${field//-/_}"
    _summary_set "REHEARSAL_INJECTION_${injection}_${field}" "$3"
}

_now() {
    date +%s.%N
}

_elapsed() {
    awk -v start="$1" -v end="$2" 'BEGIN { printf "%.3f", end - start }'
}

_is_true() {
    case "${1,,}" in
        true | 1 | yes | on) return 0 ;;
        *) return 1 ;;
    esac
}

_is_positive_int() {
    [[ "$1" =~ ^[1-9][0-9]*$ ]]
}

# ─── Identity and paths ────────────────────────────────────────────────────

_validate_project() {
    local project="$1"
    case "$project" in
        "" | nukelab | nukelab-dev | nukelab-build)
            die "Refusing unsafe rehearsal project: '${project}'. Use a distinct nukelab-rehearsal-<id> project."
            ;;
    esac
    if [[ ! "$project" =~ ^nukelab-rehearsal-[a-z0-9][a-z0-9_-]*$ ]]; then
        die "REHEARSAL_PROJECT must match ^nukelab-rehearsal-[a-z0-9][a-z0-9_-]*$, got: ${project}"
    fi
}

_validate_work_dir() {
    local path="$1"
    [ -n "$path" ] || die "REHEARSAL_WORK_DIR is empty"
    [[ "$path" = /* ]] || die "REHEARSAL_WORK_DIR must be absolute: ${path}"
    [[ "$path" =~ ^/[A-Za-z0-9._/-]+$ ]] \
        || die "REHEARSAL_WORK_DIR contains unsupported characters: ${path}"
    case "$path" in
        / | /opt | /opt/nukelab | /opt/nukelab/*)
            die "Refusing rehearsal work directory: ${path}"
            ;;
    esac
    local repo_real home_real work_real
    repo_real="$(cd "$REPO_ROOT" && pwd -P)"
    home_real="$(cd "${HOME:-/nonexistent}" 2> /dev/null && pwd -P || true)"
    work_real="$(realpath -m "$path")"
    case "$work_real" in
        "$repo_real" | "$repo_real"/*)
            die "REHEARSAL_WORK_DIR must be outside the checkout: ${path}"
            ;;
    esac
    case "$repo_real/" in
        "$work_real"/*)
            die "REHEARSAL_WORK_DIR must not contain the checkout: ${path}"
            ;;
    esac
    if [ -n "$home_real" ] && [ "$work_real" = "$home_real" ]; then
        die "Refusing to use the home directory as REHEARSAL_WORK_DIR"
    fi
}

_resolve_identity() {
    if [ -z "$REHEARSAL_PROJECT" ] && [ -n "$REHEARSAL_WORK_DIR" ] \
        && [ -f "$REHEARSAL_WORK_DIR/summary.env" ]; then
        REHEARSAL_PROJECT="$(
            sed -n 's/^REHEARSAL_PROJECT=//p' "$REHEARSAL_WORK_DIR/summary.env" | tail -n 1
        )"
    fi

    if [ -z "$REHEARSAL_PROJECT" ]; then
        if [ "$CMD" = "prepare" ]; then
            REHEARSAL_PROJECT="nukelab-rehearsal-$(date -u +%Y%m%d%H%M%S)-$$"
        else
            die "REHEARSAL_PROJECT (or REHEARSAL_WORK_DIR with a summary) is required"
        fi
    fi
    _validate_project "$REHEARSAL_PROJECT"
    PROJECT="$REHEARSAL_PROJECT"

    if [ -z "$REHEARSAL_WORK_DIR" ]; then
        REHEARSAL_WORK_DIR="${TMPDIR:-/tmp}/${PROJECT}"
    fi
    WORK_DIR="$(realpath -m "$REHEARSAL_WORK_DIR")"
    _validate_work_dir "$WORK_DIR"

    SUMMARY_ENV="$WORK_DIR/summary.env"
    SUMMARY_JSON="$WORK_DIR/summary.json"
    ENV_FILE="$WORK_DIR/rehearsal.env"
    BASE_OVERLAY="$WORK_DIR/compose.rehearsal.yml"
    IMAGES_OVERLAY="$WORK_DIR/compose.rehearsal-images.yml"
    SITE_OVERLAY="$WORK_DIR/compose.rehearsal-site.yml"
    PGBOUNCER_OVERLAY="$WORK_DIR/compose.rehearsal-pgbouncer.yml"
    COMPAT_OVERLAY="$WORK_DIR/compose.rehearsal-worker.yml"
    WRITER_FAILURE_OVERLAY="$WORK_DIR/compose.rehearsal-writer-failure.yml"
    TRAEFIK_CONFIG="$WORK_DIR/traefik/traefik.yml"
    STATE_FILE="$WORK_DIR/.nukelab-state.sh"
    EVIDENCE_DIR="$WORK_DIR/evidence"
    UPGRADE_RECORD_DIR="$WORK_DIR/upgrade-record"
    SETTINGS_KEYS_DIR="$WORK_DIR/settings-keys"
    FIXTURE_VOLUME="$PROJECT-fixture-data"
    DIRECT_DATABASE_URL="postgresql+asyncpg://${DB_USER}:${DB_PASSWORD}@postgres:5432/${DB_NAME}"

    export COMPOSE_PROJECT_NAME="$PROJECT"
}

_prepare_workdir() {
    if [ -f "$SUMMARY_ENV" ] && [ "$CMD" = "prepare" ] && ! _is_true "$REHEARSAL_RESUME"; then
        die "Existing rehearsal evidence in ${WORK_DIR}; set REHEARSAL_RESUME=true to reuse it"
    fi
    mkdir -p "$WORK_DIR" "$EVIDENCE_DIR" "$WORK_DIR/traefik"
    chmod 700 "$WORK_DIR" 2> /dev/null || true
    local marker="$WORK_DIR/.rehearsal-project"
    if [ -f "$marker" ]; then
        local recorded
        recorded="$(cat "$marker")"
        [ "$recorded" = "$PROJECT" ] \
            || die "Work directory belongs to rehearsal project '${recorded}', not '${PROJECT}'"
    else
        printf '%s\n' "$PROJECT" > "$marker"
    fi
}

_init_summary() {
    [ -f "$SUMMARY_ENV" ] || : > "$SUMMARY_ENV"
    _summary_set REHEARSAL_SCHEMA_VERSION 1
    _summary_set REHEARSAL_PROJECT "$PROJECT"
    _summary_set REHEARSAL_WORK_DIR "$WORK_DIR"
    _summary_set REHEARSAL_PREVIOUS_BACKEND_IMAGE "$REHEARSAL_PREVIOUS_BACKEND_IMAGE"
    _summary_set REHEARSAL_PREVIOUS_FRONTEND_IMAGE "$REHEARSAL_PREVIOUS_FRONTEND_IMAGE"
    _summary_set REHEARSAL_CANDIDATE_BACKEND_IMAGE "$REHEARSAL_CANDIDATE_BACKEND_IMAGE"
    _summary_set REHEARSAL_CANDIDATE_FRONTEND_IMAGE "$REHEARSAL_CANDIDATE_FRONTEND_IMAGE"
    _summary_set REHEARSAL_PREVIOUS_VERSION "$REHEARSAL_PREVIOUS_VERSION"
    _summary_set REHEARSAL_CANDIDATE_VERSION "$REHEARSAL_CANDIDATE_VERSION"
    _summary_set REHEARSAL_BASELINE_REVISION "$REHEARSAL_BASELINE_REVISION"
    _summary_set REHEARSAL_PREVIOUS_HEAD "$REHEARSAL_PREVIOUS_HEAD"
    _summary_set REHEARSAL_EXPECTED_HEAD "$REHEARSAL_EXPECTED_HEAD"
    _summary_set REHEARSAL_UPGRADE_RECORD_DIR "$UPGRADE_RECORD_DIR"
    _summary_set REHEARSAL_UPGRADE_TIMEOUT_SECONDS "$REHEARSAL_UPGRADE_TIMEOUT_SECONDS"
    _summary_set REHEARSAL_INJECT "$REHEARSAL_INJECT"
    _summary_set REHEARSAL_FRESH_INSTALL "$REHEARSAL_FRESH_INSTALL"
    _summary_set REHEARSAL_OLDER_SCHEMA_CHECK "$REHEARSAL_OLDER_SCHEMA_CHECK"
    _summary_set REHEARSAL_HTTP_PORT "$REHEARSAL_HTTP_PORT"
    _summary_set REHEARSAL_HTTPS_PORT "$REHEARSAL_HTTPS_PORT"
    _summary_set REHEARSAL_STRICT "$REHEARSAL_STRICT"
    _summary_set REHEARSAL_FORCE_DB_MIGRATE_FAILURE "$REHEARSAL_FORCE_DB_MIGRATE_FAILURE"
    _summary_set REHEARSAL_INJECT_STOP_FAILURE "$REHEARSAL_INJECT_STOP_FAILURE"
    _summary_set REHEARSAL_INJECT_CHECKPOINT_FAILURE "$REHEARSAL_INJECT_CHECKPOINT_FAILURE"
    _summary_set REHEARSAL_INJECT_HISTORICAL_HEARTBEAT "$REHEARSAL_INJECT_HISTORICAL_HEARTBEAT"
    _summary_set REHEARSAL_COMMIT "$(_git_value rev-parse HEAD)"
    _summary_set REHEARSAL_COMMIT_SHORT "$(_git_value rev-parse --short HEAD)"
    _summary_set REHEARSAL_COMPOSE_EXECUTABLE "${COMPOSE_CMD:-${COMPOSE:-}}"
    _summary_set REHEARSAL_COMPOSE_VERSION "${COMPOSE_VERSION:-}"
    _summary_set REHEARSAL_STATUS initialized
}

_git_value() {
    git -C "$REPO_ROOT" "$@" 2> /dev/null || printf 'unknown'
}

_require_summary() {
    [ -f "$SUMMARY_ENV" ] || die "No rehearsal evidence at ${SUMMARY_ENV}; run prepare first"
    [ -f "$SUMMARY_JSON" ] || die "No rehearsal JSON evidence at ${SUMMARY_JSON}; run prepare first"
}

# ─── Input validation ──────────────────────────────────────────────────────

_validate_image_input() {
    local name="$1"
    local value="$2"
    [ -n "$value" ] || die "${name} is required"
    [[ "$value" =~ ^[A-Za-z0-9][A-Za-z0-9._:/@+-]*$ ]] \
        || die "${name} contains unsupported characters: ${value}"
}

_validate_version() {
    local name="$1"
    local value="$2"
    [[ "$value" =~ ^[A-Za-z0-9._+-]{1,64}$ ]] \
        || die "${name} is not a valid release identifier: ${value}"
}

_validate_revision() {
    local name="$1"
    local value="$2"
    [[ "$value" =~ ^[a-f0-9]{12}$ ]] \
        || die "${name} must be a 12-character Alembic revision, got: ${value}"
}

_validate_inputs() {
    local phase="$1"
    _validate_version REHEARSAL_PREVIOUS_VERSION "$REHEARSAL_PREVIOUS_VERSION"
    _validate_version REHEARSAL_CANDIDATE_VERSION "$REHEARSAL_CANDIDATE_VERSION"
    _validate_revision REHEARSAL_BASELINE_REVISION "$REHEARSAL_BASELINE_REVISION"
    _validate_revision REHEARSAL_PREVIOUS_HEAD "$REHEARSAL_PREVIOUS_HEAD"
    _validate_revision REHEARSAL_EXPECTED_HEAD "$REHEARSAL_EXPECTED_HEAD"
    _is_positive_int "$REHEARSAL_UPGRADE_TIMEOUT_SECONDS" \
        || die "REHEARSAL_UPGRADE_TIMEOUT_SECONDS must be a positive integer"
    _is_positive_int "$REHEARSAL_HTTP_PORT" || die "REHEARSAL_HTTP_PORT must be a positive integer"
    _is_positive_int "$REHEARSAL_HTTPS_PORT" || die "REHEARSAL_HTTPS_PORT must be a positive integer"
    _is_positive_int "$REHEARSAL_PGBOUNCER_PORT" || die "REHEARSAL_PGBOUNCER_PORT must be a positive integer"
    _is_positive_int "$REHEARSAL_DB_MIGRATE_TIMEOUT_SECONDS" \
        || die "REHEARSAL_DB_MIGRATE_TIMEOUT_SECONDS must be a positive integer"
    [ "$REHEARSAL_HTTP_PORT" != "$REHEARSAL_HTTPS_PORT" ] \
        || die "REHEARSAL_HTTP_PORT and REHEARSAL_HTTPS_PORT must differ"
    case "$REHEARSAL_CTL_MODE" in
        auto | nukelabctl | compose) ;;
        *) die "REHEARSAL_CTL_MODE must be auto, nukelabctl, or compose" ;;
    esac
    case "${REHEARSAL_STRICT,,}" in
        true | 1 | yes | on) REHEARSAL_STRICT=true ;;
        false | 0 | no | off) REHEARSAL_STRICT=false ;;
        *) die "REHEARSAL_STRICT must be true or false" ;;
    esac
    case "${REHEARSAL_FORCE_DB_MIGRATE_FAILURE,,}" in
        true | 1 | yes | on) REHEARSAL_FORCE_DB_MIGRATE_FAILURE=true ;;
        false | 0 | no | off) REHEARSAL_FORCE_DB_MIGRATE_FAILURE=false ;;
        *) die "REHEARSAL_FORCE_DB_MIGRATE_FAILURE must be true or false" ;;
    esac
    if _is_true "$REHEARSAL_STRICT" && [ "$REHEARSAL_CTL_MODE" = "compose" ]; then
        die "REHEARSAL_STRICT=true requires the shipped nukelabctl path; set REHEARSAL_STRICT=false for compose-only diagnostics"
    fi

    if ! _is_true "$REHEARSAL_DRY_RUN"; then
        _validate_image_input REHEARSAL_PREVIOUS_BACKEND_IMAGE "$REHEARSAL_PREVIOUS_BACKEND_IMAGE"
        _validate_image_input REHEARSAL_PREVIOUS_FRONTEND_IMAGE "$REHEARSAL_PREVIOUS_FRONTEND_IMAGE"
        if [ "$phase" != "prepare" ]; then
            _validate_image_input REHEARSAL_CANDIDATE_BACKEND_IMAGE "$REHEARSAL_CANDIDATE_BACKEND_IMAGE"
            _validate_image_input REHEARSAL_CANDIDATE_FRONTEND_IMAGE "$REHEARSAL_CANDIDATE_FRONTEND_IMAGE"
        elif [ -n "$REHEARSAL_CANDIDATE_BACKEND_IMAGE" ]; then
            _validate_image_input REHEARSAL_CANDIDATE_BACKEND_IMAGE "$REHEARSAL_CANDIDATE_BACKEND_IMAGE"
        fi
        if [ -n "$REHEARSAL_PREVIOUS_BACKEND_IMAGE" ] && [ -n "$REHEARSAL_CANDIDATE_BACKEND_IMAGE" ] \
            && [ "$REHEARSAL_PREVIOUS_BACKEND_IMAGE" = "$REHEARSAL_CANDIDATE_BACKEND_IMAGE" ] \
            && [ "$REHEARSAL_PREVIOUS_FRONTEND_IMAGE" = "$REHEARSAL_CANDIDATE_FRONTEND_IMAGE" ]; then
            warn "Previous and candidate images are identical; the rehearsal proves mechanics, not a release delta"
        fi
    fi

    local injection
    local -a injections=()
    IFS=',' read -ra injections <<< "$REHEARSAL_INJECT"
    for injection in "${injections[@]}"; do
        injection="${injection//[[:space:]]/}"
        [ -n "$injection" ] || continue
        case "$injection" in
            missing-home | transient-ingress | failed-startup | interrupted | session-loss | migration-kill | writer-failure) ;;
            maintenance)
                warn "REHEARSAL_INJECT=maintenance is always exercised; the cold-start/private-clear scenario runs in every forward phase"
                ;;
            *) die "Unknown REHEARSAL_INJECT value: ${injection}" ;;
        esac
    done
}

# ─── Container engine and Compose ──────────────────────────────────────────

_init_engine() {
    if [ -n "${CONTAINER_ENGINE:-}" ]; then
        ENGINE="$CONTAINER_ENGINE"
    elif command -v docker > /dev/null 2>&1; then
        ENGINE=docker
    elif command -v podman > /dev/null 2>&1; then
        ENGINE=podman
    else
        die "Neither docker nor podman found"
    fi
    command -v "$ENGINE" > /dev/null 2>&1 || die "Container engine not found: ${ENGINE}"
    export CONTAINER_ENGINE="$ENGINE"
    export COMPOSE_DISABLE_ENV_FILE=1
    _resolve_compose
    if [ -n "$SUMMARY_ENV" ] && [ -f "$SUMMARY_ENV" ]; then
        _summary_set REHEARSAL_CONTAINER_ENGINE "$ENGINE"
    fi
}

# Resolve the single Compose command used for every harness lifecycle call and
# every shipped nukelabctl subprocess. A pre-set COMPOSE (path or multi-word
# command) wins; otherwise probe the same order as scripts/lib.sh.
_resolve_compose() {
    local candidate="${COMPOSE:-}"
    if [ -z "$candidate" ]; then
        if [ "$ENGINE" = "docker" ]; then
            if "$ENGINE" compose version > /dev/null 2>&1; then
                candidate="$ENGINE compose"
            elif command -v docker-compose > /dev/null 2>&1; then
                candidate=docker-compose
            else
                die "No compose command found (tried: docker compose, docker-compose)"
            fi
        else
            if command -v podman-compose > /dev/null 2>&1; then
                candidate=podman-compose
            elif "$ENGINE" compose version > /dev/null 2>&1; then
                candidate="$ENGINE compose"
            else
                die "No compose command found (tried: podman-compose, podman compose)"
            fi
        fi
    fi

    COMPOSE_ARGV=()
    read -ra COMPOSE_ARGV <<< "$candidate"
    [ ${#COMPOSE_ARGV[@]} -gt 0 ] || die "COMPOSE is empty"
    command -v "${COMPOSE_ARGV[0]}" > /dev/null 2>&1 \
        || die "Compose executable not found: ${COMPOSE_ARGV[0]}"

    local version=""
    if version="$("${COMPOSE_ARGV[@]}" version --short 2> /dev/null)" && [ -n "$version" ]; then
        :
    elif version="$("${COMPOSE_ARGV[@]}" version 2> /dev/null)" && [ -n "$version" ]; then
        :
    elif version="$("${COMPOSE_ARGV[@]}" --version 2> /dev/null)" && [ -n "$version" ]; then
        :
    else
        version=""
    fi
    version="${version%%$'\n'*}"
    COMPOSE_CMD="$candidate"
    COMPOSE_VERSION="${version:-unknown}"
    export COMPOSE="$COMPOSE_CMD"
    if [ -n "$SUMMARY_ENV" ] && [ -f "$SUMMARY_ENV" ]; then
        _summary_set REHEARSAL_COMPOSE_EXECUTABLE "$COMPOSE_CMD"
        _summary_set REHEARSAL_COMPOSE_VERSION "$COMPOSE_VERSION"
    fi
}

_require_engine() {
    _init_engine
    "$ENGINE" info > /dev/null 2>&1 \
        || die "Container engine daemon is not reachable: ${ENGINE}"
    ok "Container engine: ${ENGINE}"
    ok "Compose command: ${COMPOSE_CMD} (${COMPOSE_VERSION})"
}

_compose_overlays_arg() {
    local -a overlays=("$BASE_OVERLAY" "$IMAGES_OVERLAY" "$SITE_OVERLAY")
    if [ "$PGBOUNCER_ENABLED" = "true" ]; then
        # nukelabctl auto-injects the repository compose.pgbouncer.yml when
        # PGBOUNCER_ENABLED=true; only the generated isolation overlay needs
        # to be passed explicitly.
        overlays+=("$PGBOUNCER_OVERLAY")
    fi
    if [ "$COMPAT_ACTIVE" = "true" ]; then
        overlays+=("$COMPAT_OVERLAY")
    fi
    if [ "$WRITER_POISON_ACTIVE" = "true" ]; then
        overlays+=("$WRITER_FAILURE_OVERLAY")
    fi
    local IFS=' '
    printf '%s\n' "${overlays[*]}"
}

_compose() {
    local -a args=(
        --ansi never
        --project-directory "$REPO_ROOT"
        --env-file "$ENV_FILE"
        -p "$PROJECT"
        -f "$REPO_ROOT/compose.yml"
        -f "$BASE_OVERLAY"
    )
    if [ "$PGBOUNCER_ENABLED" = "true" ]; then
        args+=(-f "$REPO_ROOT/compose.pgbouncer.yml" -f "$PGBOUNCER_OVERLAY")
    fi
    if [ "$COMPAT_ACTIVE" = "true" ]; then
        args+=(-f "$COMPAT_OVERLAY")
    fi
    args+=(-f "$IMAGES_OVERLAY" -f "$SITE_OVERLAY")
    if [ "$WRITER_POISON_ACTIVE" = "true" ]; then
        args+=(-f "$WRITER_FAILURE_OVERLAY")
    fi
    if [ -n "$EVIDENCE_DIR" ] && [ -d "$EVIDENCE_DIR" ]; then
        printf '%s %s\n' "$COMPOSE_CMD" "${1:-}" >> "$EVIDENCE_DIR/compose-invocations.log"
    fi
    "${COMPOSE_ARGV[@]}" "${args[@]}" "$@"
}

_resolve_pgbouncer() {
    case "$REHEARSAL_PGBOUNCER" in
        true) PGBOUNCER_ENABLED=true ;;
        false) PGBOUNCER_ENABLED=false ;;
        auto)
            if [ -f "$REPO_ROOT/compose.pgbouncer.yml" ]; then
                PGBOUNCER_ENABLED=true
            else
                PGBOUNCER_ENABLED=false
            fi
            ;;
        *) die "REHEARSAL_PGBOUNCER must be true, false, or auto" ;;
    esac
    _summary_set REHEARSAL_PGBOUNCER_ENABLED "$PGBOUNCER_ENABLED"
}

_write_env_file() {
    local version="$REHEARSAL_CANDIDATE_VERSION"
    [ -n "$version" ] || version="$REHEARSAL_PREVIOUS_VERSION"
    mkdir -p "$WORK_DIR/volumes" "$WORK_DIR/volume-backups" "$WORK_DIR/traefik"
    cat > "$ENV_FILE" << EOF
# Generated by scripts/ci/upgrade-rehearsal.sh for ${PROJECT}.
# Rehearsal-only values; never reuse this file for a real deployment.
APP_NAME=NukeLab
APP_ENV=production
APP_DEBUG=false
DEV_MODE=false
APP_URL=http://127.0.0.1:${REHEARSAL_HTTP_PORT}
PUBLIC_URL=http://127.0.0.1:${REHEARSAL_HTTP_PORT}
FRONTEND_URL=http://127.0.0.1:${REHEARSAL_HTTP_PORT}
CORS_ORIGINS=http://127.0.0.1:${REHEARSAL_HTTP_PORT}
JWT_SECRET=rehearsal-jwt-secret-0123456789abcdef
SESSION_SECRET=rehearsal-session-secret-0123456789abcdef
SESSION_SECURE=false
AUTO_CREATE_TABLES=false
DB_SCHEMA_GUARD=auto
DATABASE_USER=${DB_USER}
DATABASE_PASSWORD=${DB_PASSWORD}
DATABASE_NAME=${DB_NAME}
DATABASE_HOST=postgres
DATABASE_PORT=5432
DATABASE_URL=
PGBOUNCER_ENABLED=${PGBOUNCER_ENABLED}
PGBOUNCER_PORT=${REHEARSAL_PGBOUNCER_PORT}
REDIS_URL=redis://redis:6379/0
DOCKER_SOCKET=/var/run/docker.sock
DOCKER_NETWORK=${PROJECT}-network
VOLUME_STORAGE_PATH=${WORK_DIR}/volumes
VOLUME_BACKUP_HOST_PATH=${WORK_DIR}/volume-backups
VOLUME_BACKUP_STORAGE_PATH=/var/lib/nukelab/volume-backups
UPLOAD_DIR=/data/uploads
USER_AUTH_SECRETS_DIR=/run/user-secrets
SERVER_AUTH_SECRETS_DIR=/run/server-secrets
REGISTRY_CREDENTIALS_FILE_HOST=/dev/null
XFS_QUOTA_ENABLED=false
CONTAINER_HARDENING_ENABLED=true
CONTAINER_RUNTIME=docker
BATCH_JOBS_SUBMISSION_ENABLED=false
BATCH_JOBS_ALLOW_PAID_PLANS=false
BATCH_JOBS_ALLOWED_USER_IDS=
BATCH_JOBS_DISPATCH_INTERVAL_SECONDS=3600
BATCH_JOBS_MONITOR_INTERVAL_SECONDS=3600
BATCH_JOBS_RECOVERY_INTERVAL_SECONDS=3600
QUEUE_TICK_SECONDS=3600
WORKER_HEARTBEAT_INTERVAL_SECONDS=5
WORKER_HEARTBEAT_STALE_SECONDS=20
RECOVERY_SCAN_INTERVAL_SECONDS=30
RECOVERY_INITIAL_DELAY_SECONDS=60
NUKELAB_VERSION=${version}
NUKELAB_IMAGE_TAG=rehearsal-${PROJECT}-previous
NUKELAB_ENV_FILE=${ENV_FILE}
# Let the shipped nukelabctl path resolve the same isolation overlays when it
# is used for db-migrate or doctor. Paths are absolute and private to the
# rehearsal work directory.
COMPOSE_OVERLAYS=${BASE_OVERLAY} ${IMAGES_OVERLAY} ${SITE_OVERLAY}
EOF
    chmod 600 "$ENV_FILE"
}

_env_set() {
    local key="$1"
    local value="$2"
    local tmp="${ENV_FILE}.tmp.$$"
    grep -v "^${key}=" "$ENV_FILE" > "$tmp" || true
    printf '%s=%s\n' "$key" "$value" >> "$tmp"
    mv "$tmp" "$ENV_FILE"
    chmod 600 "$ENV_FILE"
}

_switch_image_tag() {
    local phase="$1"
    _env_set NUKELAB_IMAGE_TAG "rehearsal-${PROJECT}-${phase}"
    _write_images_overlay "$phase"
}

_write_traefik_config() {
    mkdir -p "$WORK_DIR/traefik"
    local constraint="Label(\`com.docker.compose.project\`, \`${PROJECT}\`)"
    sed -e "s|network: nukelab-network|network: ${PROJECT}-network|" \
        -e "/network: ${PROJECT}-network/a\\    constraints: \"${constraint}\"" \
        "$REPO_ROOT/infrastructure/traefik/traefik.yml" > "$TRAEFIK_CONFIG"
    grep -q "network: ${PROJECT}-network" "$TRAEFIK_CONFIG" \
        || die "Could not rewrite the Traefik Docker provider network in ${TRAEFIK_CONFIG}"
    grep -Fq "constraints: \"${constraint}\"" "$TRAEFIK_CONFIG" \
        || die "Could not constrain Traefik to the rehearsal Compose project"
}

_write_base_overlay() {
    cat > "$BASE_OVERLAY" << EOF
# Generated isolation overlay for ${PROJECT}. Do not edit by hand.
services:
    traefik:
        container_name: ${PROJECT}-traefik
        ports: !override
            - "127.0.0.1:${REHEARSAL_HTTP_PORT}:80"
            - "127.0.0.1:${REHEARSAL_HTTPS_PORT}:443"
        volumes: !override
            - \${DOCKER_SOCKET:-/var/run/docker.sock}:/var/run/docker.sock:ro
            - letsencrypt:/letsencrypt
            - ${TRAEFIK_CONFIG}:/etc/traefik/traefik.yml:ro
            - ${REPO_ROOT}/infrastructure/traefik/dynamic:/etc/traefik/dynamic:ro
    postgres:
        container_name: ${PROJECT}-postgres
    redis:
        container_name: ${PROJECT}-redis
    backend:
        container_name: ${PROJECT}-backend
        volumes:
            - rehearsal-fixture:/mnt/rehearsal-fixture:rw
    backend-test:
        container_name: ${PROJECT}-backend-test
    frontend:
        container_name: ${PROJECT}-frontend
    celery-worker:
        container_name: ${PROJECT}-celery-worker
        volumes:
            - rehearsal-fixture:/mnt/rehearsal-fixture:rw
    celery-beat:
        container_name: ${PROJECT}-celery-beat

volumes:
    postgres-data:
        name: ${PROJECT}-postgres-data
    letsencrypt:
        name: ${PROJECT}-letsencrypt
    uploads:
        name: ${PROJECT}-uploads
    user-secrets:
        name: ${PROJECT}-user-secrets
    server-secrets:
        name: ${PROJECT}-server-secrets
    xfs-projects:
        name: ${PROJECT}-xfs-projects
    rehearsal-fixture:
        name: ${FIXTURE_VOLUME}
        external: true

networks:
    nukelab-network:
        name: ${PROJECT}-network
        driver: bridge
EOF
}

_write_pgbouncer_overlay() {
    cat > "$PGBOUNCER_OVERLAY" << EOF
# Generated PgBouncer isolation overlay for ${PROJECT}.
services:
    pgbouncer:
        container_name: ${PROJECT}-pgbouncer
        ports: !override
            - "127.0.0.1:${REHEARSAL_PGBOUNCER_PORT}:6432"
EOF
}

_worker_has_session_secret() {
    local rendered="$WORK_DIR/.worker-secret-check.json"
    COMPAT_ACTIVE=false
    _compose config --format json > "$rendered" 2> /dev/null || return 1
    python3 - "$rendered" << 'PY'
import json
import sys

services = json.load(open(sys.argv[1], encoding="utf-8")).get("services", {})
env = services.get("celery-worker", {}).get("environment") or {}
value = env.get("SESSION_SECRET") if isinstance(env, dict) else None
raise SystemExit(0 if value else 1)
PY
}

_write_worker_compat_overlay() {
    cat > "$COMPAT_OVERLAY" << EOF
# Production-compatible worker secret overlay for ${PROJECT}.
# The v2.4.0 production deployment used this worker-only overlay because the
# published Compose worker did not receive SESSION_SECRET. Remove once the
# release Compose file carries the worker secret.
services:
    celery-worker:
        environment:
            SESSION_SECRET: \${SESSION_SECRET}
    celery-beat:
        environment:
            SESSION_SECRET: \${SESSION_SECRET}
EOF
}

_configure_worker_session_compat() {
    case "$REHEARSAL_WORKER_SESSION_COMPAT" in
        false)
            COMPAT_ACTIVE=false
            rm -f "$COMPAT_OVERLAY"
            _summary_set REHEARSAL_WORKER_SESSION_COMPAT disabled
            _record_check worker_session_config pass
            return 0
            ;;
        true)
            COMPAT_ACTIVE=true
            ;;
        auto)
            if _worker_has_session_secret; then
                COMPAT_ACTIVE=false
                rm -f "$COMPAT_OVERLAY"
                _summary_set REHEARSAL_WORKER_SESSION_COMPAT shared-compose
                _record_check worker_session_config pass
                return 0
            fi
            COMPAT_ACTIVE=true
            ;;
        *) die "REHEARSAL_WORKER_SESSION_COMPAT must be auto, true, or false" ;;
    esac
    _write_worker_compat_overlay
    _summary_set REHEARSAL_WORKER_SESSION_COMPAT applied
    _record_check worker_session_config pass
    ok "Applied production-compatible worker/Beat SESSION_SECRET overlay"
}

_require_worker_session_secret() {
    local rendered="$WORK_DIR/rendered-compose.json"
    if python3 -c '
import json
import sys

services = json.load(open(sys.argv[1], encoding="utf-8")).get("services", {})
for name in ("celery-worker", "celery-beat"):
    env = services.get(name, {}).get("environment") or {}
    value = env.get("SESSION_SECRET") if isinstance(env, dict) else None
    if not value:
        raise SystemExit(1)
' "$rendered"; then
        printf '[PASS] worker and Beat receive SESSION_SECRET\n'
    elif [ "$REHEARSAL_WORKER_SESSION_COMPAT" = "false" ]; then
        warn "Worker and Beat intentionally do not receive SESSION_SECRET"
    else
        die "Worker and Beat do not receive SESSION_SECRET in the rendered configuration"
    fi
}

_write_site_overlay() {
    local phase="$1"
    local backend_ref frontend_ref backend_id frontend_id
    if [ "$phase" = "previous" ]; then
        backend_ref="${PREVIOUS_BACKEND_DIGEST_REF:-}"
        frontend_ref="${PREVIOUS_FRONTEND_DIGEST_REF:-}"
        backend_id="${PREVIOUS_BACKEND_ID:-}"
        frontend_id="${PREVIOUS_FRONTEND_ID:-}"
    else
        backend_ref="${CANDIDATE_BACKEND_DIGEST_REF:-}"
        frontend_ref="${CANDIDATE_FRONTEND_DIGEST_REF:-}"
        backend_id="${CANDIDATE_BACKEND_ID:-}"
        frontend_id="${CANDIDATE_FRONTEND_ID:-}"
    fi
    if [ -z "$backend_id" ] && [ -z "$frontend_id" ]; then
        # Dry-run fixture only: no engine is available to resolve image
        # digests, so emit deterministic digest-pinned references.
        backend_ref="ghcr.io/nukehub-dev/nukelab-backend@sha256:$(printf '1%.0s' {1..64})"
        frontend_ref="ghcr.io/nukehub-dev/nukelab-frontend@sha256:$(printf '2%.0s' {1..64})"
    fi
    [ -n "$backend_ref" ] || backend_ref="${PINNED_CANDIDATE_BACKEND:-ghcr.io/nukehub-dev/nukelab-backend:rehearsal-${PROJECT}-${phase}}"
    [ -n "$frontend_ref" ] || frontend_ref="${PINNED_CANDIDATE_FRONTEND:-ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-${PROJECT}-${phase}}"
    cat > "$SITE_OVERLAY" << EOF
# Generated digest-pinned site overlay fixture for the ${phase} rehearsal phase.
services:
    backend:
        image: ${backend_ref}
    celery-worker:
        image: ${backend_ref}
    celery-beat:
        image: ${backend_ref}
    frontend:
        image: ${frontend_ref}
EOF
}

_write_images_overlay() {
    local phase="$1"
    cat > "$IMAGES_OVERLAY" << EOF
# Generated image policy for the ${phase} rehearsal phase.
# Image references come from the digest-pinned site overlay fixture.
services:
    backend:
        pull_policy: never
    celery-worker:
        pull_policy: never
    celery-beat:
        pull_policy: never
    frontend:
        pull_policy: never
EOF
    _write_site_overlay "$phase"
}

_write_overlays() {
    _write_traefik_config
    _write_base_overlay
    _write_pgbouncer_overlay
    _write_images_overlay previous
}

_verify_rendered_overlay() {
    local rendered="$WORK_DIR/rendered-compose.json"
    _compose config --format json > "$rendered"
    python3 "$FIXTURE_DIR/verify_overlay.py" \
        "$rendered" "$PROJECT" "$REHEARSAL_HTTP_PORT" "$REHEARSAL_HTTPS_PORT" \
        || die "Rendered Compose configuration does not preserve project isolation"
}

# ─── Isolation checks ──────────────────────────────────────────────────────

_expected_container_names() {
    printf '%s\n' \
        "${PROJECT}-traefik" \
        "${PROJECT}-postgres" \
        "${PROJECT}-redis" \
        "${PROJECT}-backend" \
        "${PROJECT}-backend-test" \
        "${PROJECT}-frontend" \
        "${PROJECT}-celery-worker" \
        "${PROJECT}-celery-beat"
    if [ "$PGBOUNCER_ENABLED" = "true" ]; then
        printf '%s\n' "${PROJECT}-pgbouncer"
    fi
}

_expected_volume_names() {
    printf '%s\n' \
        "${PROJECT}-postgres-data" \
        "${PROJECT}-letsencrypt" \
        "${PROJECT}-uploads" \
        "${PROJECT}-user-secrets" \
        "${PROJECT}-server-secrets" \
        "${PROJECT}-xfs-projects" \
        "$FIXTURE_VOLUME"
}

_wait_for_postgres() {
    local timeout="${1:-120}"
    local deadline=$((SECONDS + timeout))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if _compose exec -T postgres pg_isready -U "$DB_USER" -d "$DB_NAME" > /dev/null 2>&1; then
            return 0
        fi
        sleep 1
    done
    return 1
}

_check_isolation() {
    local collisions=()
    local existing_containers="$WORK_DIR/.existing-containers"
    local existing_volumes="$WORK_DIR/.existing-volumes"
    local existing_networks="$WORK_DIR/.existing-networks"
    "$ENGINE" ps -a --format '{{.Names}}' > "$existing_containers"
    "$ENGINE" volume ls --format '{{.Name}}' > "$existing_volumes"
    "$ENGINE" network ls --format '{{.Name}}' > "$existing_networks"

    local name
    while IFS= read -r name; do
        if grep -Fxq "$name" "$existing_containers"; then
            collisions+=("container:${name}")
        fi
    done < <(_expected_container_names)
    while IFS= read -r name; do
        if grep -Fxq "$name" "$existing_volumes"; then
            collisions+=("volume:${name}")
        fi
    done < <(_expected_volume_names)
    if grep -Fxq "${PROJECT}-network" "$existing_networks"; then
        collisions+=("network:${PROJECT}-network")
    fi

    if [ ${#collisions[@]} -gt 0 ]; then
        printf '  %s\n' "${collisions[@]}" >&2
        die "Rehearsal resource names already exist; run cleanup for ${PROJECT} before retrying"
    fi

    local leftovers
    leftovers="$("$ENGINE" ps -aq --filter "label=com.docker.compose.project=${PROJECT}")"
    [ -z "$leftovers" ] || die "Containers already use Compose project ${PROJECT}"
    leftovers="$("$ENGINE" volume ls -q --filter "label=com.docker.compose.project=${PROJECT}")"
    [ -z "$leftovers" ] || die "Volumes already use Compose project ${PROJECT}"
    leftovers="$("$ENGINE" ps -a --format '{{.Names}}' | grep -E "^${PROJECT}-" || true)"
    [ -z "$leftovers" ] || die "Containers already use the ${PROJECT} prefix"

    _check_ports_free
}

_check_ports_free() {
    local port
    local busy=()
    for port in "$REHEARSAL_HTTP_PORT" "$REHEARSAL_HTTPS_PORT"; do
        if command -v ss > /dev/null 2>&1; then
            if ss -ltn 2> /dev/null | grep -Eq ":${port}[[:space:]]"; then
                busy+=("$port")
            fi
        elif command -v netstat > /dev/null 2>&1; then
            if netstat -ltn 2> /dev/null | grep -Eq ":${port}[[:space:]]"; then
                busy+=("$port")
            fi
        fi
    done
    if [ "$PGBOUNCER_ENABLED" = "true" ]; then
        if command -v ss > /dev/null 2>&1 \
            && ss -ltn 2> /dev/null | grep -Eq ":${REHEARSAL_PGBOUNCER_PORT}[[:space:]]"; then
            busy+=("$REHEARSAL_PGBOUNCER_PORT")
        fi
    fi
    if [ ${#busy[@]} -gt 0 ]; then
        die "Rehearsal host ports are already in use: ${busy[*]}"
    fi
}

# ─── Images ────────────────────────────────────────────────────────────────

_image_id() {
    local ref="$1"
    "$ENGINE" image inspect --format '{{.Id}}' "$ref" 2> /dev/null
}

_resolve_image() {
    local name="$1"
    local ref="$2"
    local id
    id="$(_image_id "$ref")"
    [ -n "$id" ] || die "${name} is not available locally: ${ref}"
    printf '%s\n' "$id"
}

_tag_image() {
    local id="$1"
    local tag="$2"
    "$ENGINE" tag "$id" "$tag" > /dev/null 2>&1 \
        || die "Could not tag ${id} as ${tag}"
}

_resolve_previous_images() {
    PREVIOUS_BACKEND_ID="$(_resolve_image REHEARSAL_PREVIOUS_BACKEND_IMAGE "$REHEARSAL_PREVIOUS_BACKEND_IMAGE")"
    PREVIOUS_FRONTEND_ID="$(_resolve_image REHEARSAL_PREVIOUS_FRONTEND_IMAGE "$REHEARSAL_PREVIOUS_FRONTEND_IMAGE")"
    PINNED_PREVIOUS_BACKEND="ghcr.io/nukehub-dev/nukelab-backend:rehearsal-${PROJECT}-previous"
    PINNED_PREVIOUS_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-${PROJECT}-previous"
    _tag_image "$PREVIOUS_BACKEND_ID" "$PINNED_PREVIOUS_BACKEND"
    _tag_image "$PREVIOUS_FRONTEND_ID" "$PINNED_PREVIOUS_FRONTEND"
    PREVIOUS_BACKEND_DIGEST_REF="$(_image_digest_ref "$PREVIOUS_BACKEND_ID" "ghcr.io/nukehub-dev/nukelab-backend" "$PINNED_PREVIOUS_BACKEND")"
    PREVIOUS_FRONTEND_DIGEST_REF="$(_image_digest_ref "$PREVIOUS_FRONTEND_ID" "ghcr.io/nukehub-dev/nukelab-frontend" "$PINNED_PREVIOUS_FRONTEND")"
    _switch_image_tag previous
    _summary_set REHEARSAL_PREVIOUS_BACKEND_IMAGE_ID "$PREVIOUS_BACKEND_ID"
    _summary_set REHEARSAL_PREVIOUS_FRONTEND_IMAGE_ID "$PREVIOUS_FRONTEND_ID"
    _summary_set REHEARSAL_PREVIOUS_BACKEND_APP_VERSION "$(_image_app_version "$PREVIOUS_BACKEND_ID")"
    _summary_set REHEARSAL_PREVIOUS_BACKEND_REF "$PREVIOUS_BACKEND_DIGEST_REF"
    _summary_set REHEARSAL_PREVIOUS_FRONTEND_REF "$PREVIOUS_FRONTEND_DIGEST_REF"
}

_resolve_candidate_images() {
    CANDIDATE_BACKEND_ID="$(_resolve_image REHEARSAL_CANDIDATE_BACKEND_IMAGE "$REHEARSAL_CANDIDATE_BACKEND_IMAGE")"
    CANDIDATE_FRONTEND_ID="$(_resolve_image REHEARSAL_CANDIDATE_FRONTEND_IMAGE "$REHEARSAL_CANDIDATE_FRONTEND_IMAGE")"
    PINNED_CANDIDATE_BACKEND="ghcr.io/nukehub-dev/nukelab-backend:rehearsal-${PROJECT}-candidate"
    PINNED_CANDIDATE_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-${PROJECT}-candidate"
    _tag_image "$CANDIDATE_BACKEND_ID" "$PINNED_CANDIDATE_BACKEND"
    _tag_image "$CANDIDATE_FRONTEND_ID" "$PINNED_CANDIDATE_FRONTEND"
    CANDIDATE_BACKEND_DIGEST_REF="$(_image_digest_ref "$CANDIDATE_BACKEND_ID" "ghcr.io/nukehub-dev/nukelab-backend" "$PINNED_CANDIDATE_BACKEND")"
    CANDIDATE_FRONTEND_DIGEST_REF="$(_image_digest_ref "$CANDIDATE_FRONTEND_ID" "ghcr.io/nukehub-dev/nukelab-frontend" "$PINNED_CANDIDATE_FRONTEND")"
    _switch_image_tag candidate
    _summary_set REHEARSAL_CANDIDATE_BACKEND_IMAGE_ID "$CANDIDATE_BACKEND_ID"
    _summary_set REHEARSAL_CANDIDATE_FRONTEND_IMAGE_ID "$CANDIDATE_FRONTEND_ID"
    _summary_set REHEARSAL_CANDIDATE_BACKEND_APP_VERSION "$(_image_app_version "$CANDIDATE_BACKEND_ID")"
    _summary_set REHEARSAL_CANDIDATE_BACKEND_REF "$CANDIDATE_BACKEND_DIGEST_REF"
    _summary_set REHEARSAL_CANDIDATE_FRONTEND_REF "$CANDIDATE_FRONTEND_DIGEST_REF"
}

_image_app_version() {
    local id="$1"
    "$ENGINE" image inspect --format '{{range .Config.Env}}{{println .}}{{end}}' "$id" 2> /dev/null \
        | sed -n 's/^APP_VERSION=//p' | tail -n 1
}

# Resolve a digest-qualified reference for a local image. Published/pulled
# images carry a repo digest; locally built images may only expose their
# config digest as an image ID, which still acts as a digest-qualified local
# reference for Compose and image inspection.
_image_digest_ref() {
    local image_id="$1" repo="$2" fallback="$3"
    [ -n "$image_id" ] || {
        printf '%s\n' "$fallback"
        return 0
    }
    local line candidate="" fallback_digest=""
    while IFS= read -r line; do
        case "$line" in
            "${repo}@sha256:"*)
                printf '%s\n' "$line"
                return 0
                ;;
            *@sha256:*)
                [ -n "$fallback_digest" ] || fallback_digest="$line"
                ;;
        esac
    done < <("$ENGINE" image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$image_id" 2> /dev/null || true)
    if [ -n "$fallback_digest" ]; then
        printf '%s\n' "$fallback_digest"
        return 0
    fi
    candidate="${repo}@sha256:${image_id#sha256:}"
    if "$ENGINE" image inspect --format '{{.Id}}' "$candidate" > /dev/null 2>&1; then
        printf '%s\n' "$candidate"
        return 0
    fi
    printf '%s\n' "$fallback"
}

_image_alembic_heads() {
    local image="$1"
    "$ENGINE" run --rm --network none --entrypoint alembic "$image" heads 2> /dev/null \
        | awk '/\(head\)/ { print $1 }'
}

_require_image_head() {
    local image="$1"
    local label="$2"
    local expected="${3:-$REHEARSAL_EXPECTED_HEAD}"
    local heads
    heads="$(_image_alembic_heads "$image")"
    if [ "$heads" != "$expected" ]; then
        die "${label} backend image does not expose exactly head ${expected}; observed: ${heads:-none}"
    fi
    ok "${label} Alembic head: ${heads}"
}

# Image-only fallback is only valid when both releases share one Alembic
# head. Differing heads require restoring the forward checkpoint.
_rehearsal_fallback_mode() {
    local previous_head="$1"
    local candidate_head="$2"
    if [ -n "$previous_head" ] && [ "$previous_head" = "$candidate_head" ]; then
        printf 'image-only\n'
    else
        printf 'checkpoint-restore\n'
    fi
}

_expected_live_revision() {
    case "$CURRENT_PHASE" in
        forward)
            printf '%s\n' "$REHEARSAL_EXPECTED_HEAD"
            ;;
        fallback)
            local mode=""
            if [ -n "$SUMMARY_ENV" ] && [ -f "$SUMMARY_ENV" ]; then
                mode="$(_summary_get REHEARSAL_FALLBACK_MODE || true)"
            fi
            [ -n "$mode" ] || mode="${FALLBACK_MODE:-}"
            if [ "$mode" = "checkpoint-restore" ]; then
                local previous_head=""
                if [ -n "$SUMMARY_ENV" ] && [ -f "$SUMMARY_ENV" ]; then
                    previous_head="$(_summary_get REHEARSAL_PREVIOUS_HEAD || true)"
                fi
                printf '%s\n' "${previous_head:-$REHEARSAL_PREVIOUS_HEAD}"
            else
                printf '%s\n' "$REHEARSAL_EXPECTED_HEAD"
            fi
            ;;
        *)
            printf '%s\n' "$REHEARSAL_EXPECTED_HEAD"
            ;;
    esac
}

_require_candidate_head() {
    _require_image_head "$1" candidate
}

# ─── PostgreSQL and schema helpers ─────────────────────────────────────────

_psql_scalar() {
    local sql="$1"
    _compose exec -T postgres psql -X -q -t -A -v ON_ERROR_STOP=1 \
        -U "$DB_USER" -d "$DB_NAME" -c "$sql" 2> /dev/null | tr -d '\r' | tail -n 1
}

_psql_scalar_in_db() {
    local database="$1"
    local sql="$2"
    _compose exec -T postgres psql -X -q -t -A -v ON_ERROR_STOP=1 \
        -U "$DB_USER" -d "$database" -c "$sql" 2> /dev/null | tr -d '\r' | tail -n 1
}

_psql_file() {
    local file="$1"
    shift
    _compose exec -T postgres psql -X -q -t -A -v ON_ERROR_STOP=1 \
        -U "$DB_USER" -d "$DB_NAME" "$@" < "$file"
}

_db_revision() {
    local rev
    rev="$(_psql_scalar "SELECT version_num FROM alembic_version LIMIT 1" || true)"
    printf '%s\n' "${rev:-none}"
}

_table_exists() {
    local table="$1"
    [ "$(_psql_scalar "SELECT to_regclass('public.${table}') IS NOT NULL")" = "t" ]
}

_alembic_upgrade() {
    local revision="$1"
    _alembic_upgrade_url "$revision" "$DIRECT_DATABASE_URL"
}

_run_db_migrate() {
    local log="$EVIDENCE_DIR/db-migrate.log"
    local strict=false
    _is_true "$REHEARSAL_STRICT" && strict=true

    if _is_true "$REHEARSAL_FORCE_DB_MIGRATE_FAILURE"; then
        printf '[FAIL] forced shipped db-migrate failure (REHEARSAL_FORCE_DB_MIGRATE_FAILURE=true)\n' \
            | tee -a "$log"
        _summary_set REHEARSAL_DB_MIGRATE_MODE forced-failure
        if $strict; then
            printf '[FAIL] strict mode refuses the direct Alembic fallback\n' >> "$log"
            return 1
        fi
        warn "Diagnostic mode continues to the direct Alembic fallback after the forced failure"
    elif _ctl_enabled; then
        # The documented path recreates only the backend from the candidate
        # image before db-migrate; do the same so the shipped command has a
        # running backend and the candidate Alembic scripts.
        if ! _compose up -d --no-deps --no-build --pull never --force-recreate backend >> "$log" 2>&1 \
            || ! _wait_running 120 "${PROJECT}-backend"; then
            _summary_set REHEARSAL_DB_MIGRATE_MODE backend-start-failed
            printf '[FAIL] candidate backend did not start for db-migrate\n' >> "$log"
            if $strict; then
                return 1
            fi
        elif _run_logged "$log" _run_ctl_bounded "$REHEARSAL_DB_MIGRATE_TIMEOUT_SECONDS" \
            db-migrate --no-backup; then
            _summary_set REHEARSAL_DB_MIGRATE_MODE nukelabctl
            return 0
        else
            _summary_set REHEARSAL_DB_MIGRATE_MODE nukelabctl-failed
            if $strict; then
                printf '[FAIL] shipped db-migrate failed; strict mode does not fall back to direct Alembic\n' >> "$log"
                return 1
            fi
            warn "nukelabctl db-migrate failed; diagnostic fallback to a direct candidate migration"
        fi
    else
        _summary_set REHEARSAL_DB_MIGRATE_MODE nukelabctl-unavailable
        printf '[FAIL] shipped nukelabctl db-migrate path is unavailable\n' >> "$log"
        if $strict; then
            return 1
        fi
        warn "Shipped db-migrate path is unavailable; diagnostic fallback to a direct candidate migration"
    fi
    _alembic_upgrade head
    _summary_set REHEARSAL_DB_MIGRATE_MODE compose-fallback
}

_alembic_upgrade_url() {
    local revision="$1"
    local url="$2"
    _compose run --rm --no-deps -T \
        -e "DATABASE_URL=${url}" \
        -e AUTO_CREATE_TABLES=false \
        backend alembic upgrade "$revision"
}

_run_older_schema_check() {
    _is_true "$REHEARSAL_OLDER_SCHEMA_CHECK" || {
        _summary_set REHEARSAL_OLDER_SCHEMA_CHECK skipped
        return 0
    }
    say "Optional older-schema check: ${REHEARSAL_BASELINE_REVISION} -> ${REHEARSAL_EXPECTED_HEAD} in a scratch database"
    # The scratch upgrade to the candidate head needs the candidate images
    # when the heads differ; prepare switches back to the previous tag for
    # the baseline stack afterwards.
    if [ "$REHEARSAL_PREVIOUS_HEAD" != "$REHEARSAL_EXPECTED_HEAD" ]; then
        [ -n "$REHEARSAL_CANDIDATE_BACKEND_IMAGE" ] \
            || die "REHEARSAL_OLDER_SCHEMA_CHECK in a schema-changing rehearsal requires REHEARSAL_CANDIDATE_BACKEND_IMAGE for the scratch upgrade to ${REHEARSAL_EXPECTED_HEAD}"
        _resolve_candidate_images
    fi
    local scratch="nukelab_rehearsal_older"
    _compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" \
        -c "DROP DATABASE IF EXISTS ${scratch}" > /dev/null
    _compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" \
        -c "CREATE DATABASE ${scratch}" > /dev/null
    local url="postgresql+asyncpg://${DB_USER}:${DB_PASSWORD}@postgres:5432/${scratch}"
    _alembic_upgrade_url "$REHEARSAL_BASELINE_REVISION" "$url"
    local revision
    revision="$(_psql_scalar_in_db "$scratch" "SELECT version_num FROM alembic_version LIMIT 1")"
    [ "$revision" = "$REHEARSAL_BASELINE_REVISION" ] \
        || die "Older-schema check did not reach ${REHEARSAL_BASELINE_REVISION}; observed ${revision}"
    _alembic_upgrade_url head "$url"
    revision="$(_psql_scalar_in_db "$scratch" "SELECT version_num FROM alembic_version LIMIT 1")"
    [ "$revision" = "$REHEARSAL_EXPECTED_HEAD" ] \
        || die "Older-schema check did not reach ${REHEARSAL_EXPECTED_HEAD}; observed ${revision}"
    _compose exec -T postgres psql -X -q -v ON_ERROR_STOP=1 -U "$DB_USER" -d "$DB_NAME" \
        -c "DROP DATABASE ${scratch}" > /dev/null
    _summary_set REHEARSAL_OLDER_SCHEMA_CHECK pass
    _record_check older_schema pass
    ok "Older-schema migration check passed"
}

_require_revision() {
    local expected="$1"
    local label="$2"
    local observed
    observed="$(_db_revision)"
    _summary_set "REHEARSAL_${label}_REVISION_OBSERVED" "$observed"
    [ "$observed" = "$expected" ] \
        || die "${label} revision mismatch: expected ${expected}, observed ${observed}"
    ok "${label} revision: ${observed}"
}

_seed_fixture() {
    _psql_file "$FIXTURE_DIR/seed-rehearsal.sql" -v "fixture_volume=${FIXTURE_VOLUME}"
    local counts
    counts="$(_psql_file "$FIXTURE_DIR/fixture-counts.sql" | tr '\n' ' ')"
    _summary_set REHEARSAL_FIXTURE_COUNTS "$counts"
    ok "Fixture seeded: ${counts}"
}

_drain_fixture_work() {
    _psql_file "$FIXTURE_DIR/drain-fixture-work.sql"
    ok "Fixture live work drained without deleting history"
}

_live_work_rows() {
    local total=0
    local active_servers active_launches
    active_servers="$(_psql_scalar "SELECT count(*) FROM servers WHERE status IN ('pending', 'starting', 'running')" || echo 0)"
    active_launches="$(_psql_scalar "SELECT count(*) FROM server_queue WHERE status IN ('pending', 'starting')" || echo 0)"
    total=$((total + active_servers + active_launches))
    if _table_exists batch_jobs; then
        local active_jobs
        active_jobs="$(_psql_scalar "SELECT count(*) FROM batch_jobs WHERE state IN ('queued', 'starting', 'running', 'cancelling', 'recovery_required')" || echo 0)"
        total=$((total + active_jobs))
    fi
    if _table_exists server_launch_operations; then
        local uncertain
        uncertain="$(_psql_scalar "SELECT count(*) FROM server_launch_operations WHERE state = 'uncertain'" || echo 0)"
        total=$((total + uncertain))
    fi
    if _table_exists volume_backups; then
        local backups
        backups="$(_psql_scalar "SELECT count(*) FROM volume_backups WHERE status = 'recovery_required'" || echo 0)"
        total=$((total + backups))
    fi
    if _table_exists volume_restores; then
        local restores
        restores="$(_psql_scalar "SELECT count(*) FROM volume_restores WHERE status = 'recovery_required'" || echo 0)"
        total=$((total + restores))
    fi
    printf '%s\n' "$total"
}

_current_worker_identity() {
    local name="${PROJECT}-celery-worker"
    local line image_id started_at running
    line="$("$ENGINE" inspect "$name" \
        --format '{{.Id}}|{{.State.StartedAt}}|{{.State.Running}}' 2> /dev/null)" || return 1
    IFS='|' read -r image_id started_at running <<< "$line"
    [ "$running" = "true" ] || return 1
    [[ "$image_id" =~ ^[0-9a-f]{64}$ ]] || return 1
    [[ "$started_at" =~ ^[0-9A-Za-z.+:-]+$ ]] || return 1
    printf '%s|%s\n' "$image_id" "$started_at"
}

_worker_heartbeat_fresh() {
    if ! _table_exists worker_heartbeats; then
        return 2
    fi
    local stale="${WORKER_HEARTBEAT_STALE_SECONDS:-20}"
    local identity image_id started_at count
    identity="$(_current_worker_identity)" || return 1
    IFS='|' read -r image_id started_at <<< "$identity"
    count="$(_psql_scalar "SELECT count(*) FROM worker_heartbeats WHERE state = 'running' AND single_process_container AND container_id = '${image_id}' AND container_started_at = '${started_at}' AND heartbeat_at >= (now() AT TIME ZONE 'UTC') - interval '${stale} seconds'" || echo 0)"
    [ "${count:-0}" -gt 0 ]
}

_wait_worker_heartbeat() {
    local timeout="${1:-$REHEARSAL_WORKER_TIMEOUT_SECONDS}"
    local deadline=$((SECONDS + timeout))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if _worker_heartbeat_fresh; then
            return 0
        fi
        sleep 2
    done
    return 1
}

_recovery_rows() {
    local total=0
    if _table_exists server_launch_operations; then
        total=$((total + $(_psql_scalar "SELECT count(*) FROM server_launch_operations WHERE state = 'uncertain'" || echo 0)))
    fi
    if _table_exists volume_backups; then
        total=$((total + $(_psql_scalar "SELECT count(*) FROM volume_backups WHERE status = 'recovery_required'" || echo 0)))
    fi
    if _table_exists volume_restores; then
        total=$((total + $(_psql_scalar "SELECT count(*) FROM volume_restores WHERE status = 'recovery_required'" || echo 0)))
    fi
    printf '%s\n' "$total"
}

# ─── Fixture volume ────────────────────────────────────────────────────────

_ensure_fixture_volume() {
    if "$ENGINE" volume inspect "$FIXTURE_VOLUME" > /dev/null 2>&1; then
        die "Fixture volume already exists: ${FIXTURE_VOLUME}"
    fi
    "$ENGINE" volume create \
        --label "com.docker.rehearsal.project=${PROJECT}" \
        --label "nukelab.managed=true" \
        "$FIXTURE_VOLUME" > /dev/null
    ok "Created fixture volume: ${FIXTURE_VOLUME}"
}

_write_fixture_file() {
    local content
    content="rehearsal fixture ${PROJECT} $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    _compose exec -T backend sh -c \
        "printf '%s\\n' '$content' > /mnt/rehearsal-fixture/fixture-write.txt && sha256sum /mnt/rehearsal-fixture/fixture-write.txt" \
        | tee "$EVIDENCE_DIR/fixture-write.log"
    local hash
    hash="$(sed -n 's/^\([a-f0-9]\{64\}\).*/\1/p' "$EVIDENCE_DIR/fixture-write.log" | tail -n 1)"
    [ -n "$hash" ] || die "Could not record the fixture volume hash"
    _summary_set REHEARSAL_FIXTURE_WRITE_SHA256 "$hash"
    ok "Fixture volume write hash: ${hash}"
}

_fixture_file_sha256() {
    _compose exec -T backend sha256sum /mnt/rehearsal-fixture/fixture-write.txt 2> /dev/null \
        | sed -n 's/^\([a-f0-9]\{64\}\).*/\1/p' | tail -n 1
}

_verify_fixture_file() {
    local expected
    expected="$(_summary_get REHEARSAL_FIXTURE_WRITE_SHA256)"
    [ -n "$expected" ] || return 1
    local observed
    observed="$(_fixture_file_sha256)"
    [ "$observed" = "$expected" ]
}

# ─── User-auth keys ────────────────────────────────────────────────────────

_prepare_auth_keys() {
    local volume="${PROJECT}-user-secrets"
    if "$ENGINE" volume inspect "$volume" > /dev/null 2>&1; then
        return 0
    fi
    "$ENGINE" volume create \
        --label "com.docker.rehearsal.project=${PROJECT}" \
        "$volume" > /dev/null
    "$ENGINE" run --rm --network none \
        --entrypoint python \
        -v "${volume}:/run/user-secrets" \
        "$PINNED_PREVIOUS_BACKEND" \
        -c '
import os
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

directory = "/run/user-secrets"
os.makedirs(directory, mode=0o700, exist_ok=True)
key = Ed25519PrivateKey.generate()
private_path = os.path.join(directory, "user-auth-private.pem")
public_path = os.path.join(directory, "user-auth-public.pem")
with open(private_path, "wb") as handle:
    handle.write(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ))
os.chmod(private_path, 0o600)
with open(public_path, "wb") as handle:
    handle.write(key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
os.chmod(public_path, 0o644)
' > /dev/null
    ok "Generated isolated user-auth keys in ${volume}"
}

# ─── Stack lifecycle ───────────────────────────────────────────────────────

_stack_services() {
    local services="postgres redis traefik backend celery-worker celery-beat frontend"
    if [ "$PGBOUNCER_ENABLED" = "true" ]; then
        services="postgres redis pgbouncer traefik backend celery-worker celery-beat frontend"
    fi
    printf '%s\n' "$services"
}

_start_infra() {
    _compose up -d --no-build --pull never postgres redis
    _wait_for_postgres 120 || die "PostgreSQL did not become ready"
    if [ "$PGBOUNCER_ENABLED" = "true" ]; then
        _compose up -d --no-build --pull never pgbouncer
    fi
    ok "Infrastructure services started"
}

_start_stack() {
    local -a services
    read -ra services <<< "$(_stack_services)"
    _compose up -d --no-build --pull never "${services[@]}"
}

_record_lifecycle_state() {
    local gate="$1"
    shift
    local log="$EVIDENCE_DIR/lifecycle-state.log"
    local service state
    for service in "$@"; do
        state="stopped"
        if _container_running "${PROJECT}-${service}"; then
            state="running"
        fi
        printf '%s %s=%s\n' "$gate" "$service" "$state" >> "$log"
    done
}

_assert_stopped() {
    local gate="$1"
    shift
    local service
    for service in "$@"; do
        if _container_running "${PROJECT}-${service}"; then
            _record_check "${gate}_${service}_stopped" fail
            die "Refusing to continue: ${service} is still running at gate ${gate}"
        fi
    done
}

_stop_writers() {
    local first_stop=""
    local service
    local stop_log="$EVIDENCE_DIR/lifecycle-stop.log"
    : > "$stop_log"
    : > "$EVIDENCE_DIR/lifecycle-state.log"

    if _is_true "${REHEARSAL_INJECT_STOP_FAILURE:-false}"; then
        _record_check ingress_stop fail
        die "Injected ingress stop failure before candidate writer"
    fi

    # Close ingress first, then prove it is stopped before touching writers.
    if ! _compose stop -t 10 traefik >> "$stop_log" 2>&1; then
        _record_check ingress_stop fail
        die "Failed to stop Traefik; ingress state is unknown"
    fi
    _assert_stopped ingress traefik
    _record_check ingress_stop pass
    _summary_set REHEARSAL_INGRESS_STOPPED_EPOCH "$(_now)"
    _record_lifecycle_state ingress_stopped traefik

    for service in celery-worker celery-beat backend frontend; do
        if ! _compose stop -t 20 "$service" >> "$stop_log" 2>&1; then
            _record_check "stop_${service}" fail
            die "Failed to stop ${service}; refusing to start a candidate writer"
        fi
        if [ -z "$first_stop" ]; then
            first_stop="$(_now)"
        fi
        _record_check "stop_${service}" pass
    done
    _assert_stopped writers celery-worker celery-beat backend frontend
    _summary_set REHEARSAL_FIRST_WRITER_STOP_EPOCH "$first_stop"
    _summary_set REHEARSAL_WRITERS_STOPPED_EPOCH "$(_now)"
    _record_lifecycle_state writers_stopped celery-worker celery-beat backend frontend traefik
    ok "Writers and ingress stopped (first writer stop: ${first_stop})"
}

_start_traefik() {
    _compose up -d --no-build --pull never traefik > /dev/null
}

_container_running() {
    local name="$1"
    [ "$("$ENGINE" inspect -f '{{.State.Running}}' "$name" 2> /dev/null)" = "true" ]
}

_container_networks() {
    local name="$1"
    # shellcheck disable=SC2016
    "$ENGINE" inspect "$name" \
        --format '{{range $network, $_ := .NetworkSettings.Networks}}{{println $network}}{{end}}'
}

_wait_running() {
    local timeout="$1"
    shift
    local deadline=$((SECONDS + timeout))
    local name
    while [ "$SECONDS" -lt "$deadline" ]; do
        local all=true
        for name in "$@"; do
            if ! _container_running "$name"; then
                all=false
                break
            fi
        done
        if $all; then
            return 0
        fi
        sleep 1
    done
    return 1
}

# ─── HTTP probes ───────────────────────────────────────────────────────────

_public_base() {
    printf 'http://127.0.0.1:%s\n' "$REHEARSAL_HTTP_PORT"
}

_http_get() {
    local url="$1"
    local out="$2"
    local code rc=0
    code="$(curl -sS --connect-timeout 3 --max-time 5 -o "$out" -w '%{http_code}' "$url" 2> /dev/null)" || rc=$?
    printf '%s %s\n' "$rc" "$code"
}

_probe_health_version() {
    local expected="$1"
    local allow_maintenance="${2:-false}"
    local base
    base="$(_public_base)"
    local health_code health_rc version_code version_rc health_body version_body
    health_body="$WORK_DIR/.probe-health"
    version_body="$WORK_DIR/.probe-version"

    read -r health_rc health_code <<< "$(_http_get "${base}/api/system/health" "$health_body")"
    local health_ok=false
    if [ "$health_rc" = "0" ] && [ "$health_code" = "200" ] \
        && grep -q '"status"[[:space:]]*:[[:space:]]*"healthy"' "$health_body"; then
        health_ok=true
    elif [ "$allow_maintenance" = "true" ] && [ "$health_rc" = "0" ] \
        && [ "$health_code" = "503" ] \
        && grep -q '"status"[[:space:]]*:[[:space:]]*"maintenance"' "$health_body"; then
        health_ok=true
    fi

    read -r version_rc version_code <<< "$(_http_get "${base}/api/health/status" "$version_body")"
    local observed=""
    if [ "$version_rc" = "0" ] && [ "$version_code" = "200" ]; then
        observed="$(sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$version_body" | head -n 1)"
        observed="${observed#v}"
    fi
    rm -f "$health_body" "$version_body"

    if $health_ok && [ "$observed" = "$expected" ]; then
        printf 'pass %s\n' "$observed"
        return 0
    fi
    printf 'fail curl=%s health=%s version_curl=%s version=%s observed=%s\n' \
        "$health_rc" "$health_code" "$version_rc" "$version_code" "${observed:-none}"
    return 1
}

_wait_public() {
    local expected="$1"
    local timeout="${2:-$REHEARSAL_PUBLIC_TIMEOUT_SECONDS}"
    local probe="${3:-_probe_health_version}"
    local deadline=$((SECONDS + timeout))
    local last=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        if last="$("$probe" "$expected" false)"; then
            _summary_set REHEARSAL_FIRST_VERIFIED_EPOCH "$(_now)"
            ok "Public response verified for ${expected}: ${last}"
            return 0
        fi
        sleep "$REHEARSAL_PROBE_DELAY_SECONDS"
    done
    warn "Last public probe: ${last:-none}"
    return 1
}

_probe_with_retries() {
    local expected="$1"
    local allow_maintenance="${2:-false}"
    local attempt=1
    local last=""
    while [ "$attempt" -le "$REHEARSAL_PROBE_RETRIES" ]; do
        if last="$(_probe_health_version "$expected" "$allow_maintenance")"; then
            printf '%s\n' "$last"
            return 0
        fi
        if [ "$attempt" -lt "$REHEARSAL_PROBE_RETRIES" ]; then
            sleep "$REHEARSAL_PROBE_DELAY_SECONDS"
        fi
        attempt=$((attempt + 1))
    done
    printf '%s\n' "$last"
    return 1
}

_backend_health_probe() {
    _compose exec -T backend python -c '
import sys
import urllib.error
import urllib.request

url = "http://127.0.0.1:8000/api/system/health"
try:
    response = urllib.request.urlopen(url, timeout=5)
    body = response.read(512).decode("utf-8", "replace")
    print(response.status)
    print(body)
except urllib.error.HTTPError as error:
    print(error.code)
    print(error.read(512).decode("utf-8", "replace"))
except Exception:
    print(0)
    print("")
' 2> /dev/null
}

_container_health() {
    local name="$1"
    "$ENGINE" inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$name" 2> /dev/null
}

_wait_container_healthy() {
    local timeout="$1"
    local name="$2"
    local deadline=$((SECONDS + timeout))
    local status=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        status="$(_container_health "$name")"
        if [ "$status" = "healthy" ]; then
            return 0
        fi
        sleep 2
    done
    warn "Container ${name} did not become healthy (last status: ${status:-unknown})"
    return 1
}

_wait_backend_health() {
    local expected_code="$1"
    local expected_status="$2"
    local timeout="${3:-120}"
    local deadline=$((SECONDS + timeout))
    local output code body
    while [ "$SECONDS" -lt "$deadline" ]; do
        output="$(_backend_health_probe || true)"
        code="$(sed -n '1p' <<< "$output")"
        body="$(sed -n '2,$p' <<< "$output")"
        if [ "$code" = "$expected_code" ] \
            && grep -q "\"status\"[[:space:]]*:[[:space:]]*\"${expected_status}\"" <<< "$body"; then
            return 0
        fi
        sleep 2
    done
    return 1
}

_wait_backend_maintenance() {
    _wait_backend_health 503 maintenance "${1:-120}"
}

_wait_backend_healthy() {
    _wait_backend_health 200 healthy "${1:-120}"
}

# ─── Cold maintenance startup and private clearing ─────────────────────────

_persist_maintenance() {
    local log="${1:-$EVIDENCE_DIR/maintenance-persist.log}"
    _psql_scalar "INSERT INTO system_settings (key, value, updated_at) VALUES ('maintenance_mode', 'true', (now() AT TIME ZONE 'UTC')) ON CONFLICT (key) DO UPDATE SET value = 'true', updated_at = (now() AT TIME ZONE 'UTC')" \
        > /dev/null
    local value
    value="$(_psql_scalar "SELECT value FROM system_settings WHERE key = 'maintenance_mode' LIMIT 1")"
    if [ "$value" != "true" ]; then
        printf '[FAIL] maintenance_mode was not persisted (observed: %s)\n' "${value:-none}" > "$log"
        return 1
    fi
    printf '[PASS] persisted maintenance_mode=true\n' > "$log"
    _record_check maintenance_persisted pass
    ok "Persisted maintenance_mode=true"
}

_clear_maintenance_private() {
    local log="${1:-$EVIDENCE_DIR/maintenance-clear.log}"
    local python_code
    python_code="$(
        cat << 'PY'
import asyncio

from app.db.session import async_session
from app.services.setting_service import SettingService


async def clear_maintenance():
    async with async_session() as db:
        await SettingService(db).save_maintenance(False)


asyncio.run(clear_maintenance())
PY
    )"
    : > "$log"
    if ! _run_logged "$log" _compose exec -T backend python -c "$python_code"; then
        printf '[FAIL] private SettingService.save_maintenance(False) did not complete\n' >> "$log"
        return 1
    fi
    local value
    value="$(_psql_scalar "SELECT value FROM system_settings WHERE key = 'maintenance_mode' LIMIT 1")"
    if [ "$value" != "false" ]; then
        printf '[FAIL] maintenance_mode is still %s after the private clear\n' "${value:-missing}" >> "$log"
        return 1
    fi
    printf '[PASS] private SettingService.save_maintenance(False) persisted maintenance_mode=false\n' >> "$log"

    # The one-off process only updates its own copy of the settings object;
    # restart the API so the running process reloads the persisted value.
    if ! _compose restart -t 20 backend >> "$log" 2>&1; then
        printf '[FAIL] bounded backend restart after clearing maintenance failed\n' >> "$log"
        return 1
    fi
    _wait_container_healthy 300 "${PROJECT}-backend" || return 1
    _wait_backend_healthy 120 || return 1
    printf '[PASS] backend restarted healthy after maintenance cleared\n' >> "$log"
    return 0
}

_assert_ingress_stopped() {
    local service
    for service in traefik frontend; do
        if _container_running "${PROJECT}-${service}"; then
            die "Cold maintenance startup requires ${service} to be stopped"
        fi
    done
}

_cold_start_historical_heartbeat() {
    local log="$1"
    local fake_worker="${PROJECT}-celery-worker"
    local historical_id before_log after_log before_rc=0 after_rc=0

    if ! _compose up -d --no-build --pull never backend celery-beat >> "$log" 2>&1; then
        printf '[FAIL] backend/Beat did not start for the historical-heartbeat probe\n' >> "$log"
        return 1
    fi
    _wait_running 300 "${PROJECT}-backend" "${PROJECT}-celery-beat" || return 1
    _wait_container_healthy 300 "${PROJECT}-backend" || return 1
    _wait_backend_maintenance 60 || return 1

    "$ENGINE" rm -f "$fake_worker" > /dev/null 2>&1 || true
    if ! "$ENGINE" run -d --name "$fake_worker" --network "${PROJECT}-network" \
        --label "com.docker.compose.project=${PROJECT}" \
        --label "com.docker.compose.service=celery-worker" \
        "$PINNED_CANDIDATE_BACKEND" sleep 300 >> "$log" 2>&1; then
        printf '[FAIL] could not create the unregistered current-worker fixture\n' >> "$log"
        return 1
    fi

    historical_id="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
    if ! _psql_scalar "INSERT INTO worker_heartbeats
        (executor_id, hostname, container_id, container_started_at, pid,
         process_start_time, single_process_container, schema_version, state,
         heartbeat_at, created_at, updated_at)
        VALUES
        (gen_random_uuid(), 'historical-worker', '${historical_id}',
         '2020-01-01T00:00:00Z', 9999, '1', true, 'nukelab-journal/v1',
         'running', (now() AT TIME ZONE 'UTC'), (now() AT TIME ZONE 'UTC'),
         (now() AT TIME ZONE 'UTC'))" > /dev/null; then
        "$ENGINE" rm -f "$fake_worker" > /dev/null 2>&1 || true
        printf '[FAIL] could not seed the historical worker heartbeat\n' >> "$log"
        return 1
    fi
    _summary_set REHEARSAL_HISTORICAL_HEARTBEAT_PHASE seeded

    before_log="$EVIDENCE_DIR/doctor-historical-heartbeat-before.log"
    if _ctl_enabled; then
        if _run_ctl_bounded_local "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
            doctor --post-upgrade --allow-maintenance \
            --expected-version "$REHEARSAL_CANDIDATE_VERSION" > "$before_log" 2>&1; then
            before_rc=0
        else
            before_rc=$?
        fi
    else
        before_rc=1
    fi
    _summary_set REHEARSAL_DOCTOR_BEFORE_REGISTRATION_RC "$before_rc"
    "$ENGINE" rm -f "$fake_worker" > /dev/null 2>&1 || true

    if [ "$before_rc" -eq 0 ]; then
        _record_check historical_heartbeat_rejected fail
        printf '[FAIL] readiness accepted a fresh historical heartbeat without the current worker\n' >> "$log"
        return 1
    fi
    _record_check historical_heartbeat_rejected pass
    _summary_set REHEARSAL_HISTORICAL_HEARTBEAT_PHASE rejected
    ok "Historical heartbeat did not satisfy readiness before the current worker registered"

    if ! _compose up -d --no-build --pull never celery-worker celery-beat >> "$log" 2>&1; then
        printf '[FAIL] candidate worker/Beat did not start after the historical probe\n' >> "$log"
        return 1
    fi
    _wait_running 300 "${PROJECT}-celery-worker" "${PROJECT}-celery-beat" || return 1
    if ! _wait_worker_heartbeat "$REHEARSAL_WORKER_TIMEOUT_SECONDS"; then
        printf '[FAIL] current worker did not register its identity heartbeat\n' >> "$log"
        return 1
    fi

    after_log="$EVIDENCE_DIR/doctor-historical-heartbeat-after.log"
    if _ctl_enabled; then
        if _run_ctl_bounded_local "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
            doctor --post-upgrade --allow-maintenance \
            --expected-version "$REHEARSAL_CANDIDATE_VERSION" > "$after_log" 2>&1; then
            after_rc=0
        else
            after_rc=$?
        fi
    else
        after_rc=1
    fi
    _summary_set REHEARSAL_DOCTOR_AFTER_REGISTRATION_RC "$after_rc"
    if [ "$after_rc" -ne 0 ]; then
        _record_check historical_heartbeat_registered fail
        printf '[FAIL] readiness did not pass after the current worker registered\n' >> "$log"
        return 1
    fi
    _record_check historical_heartbeat_registered pass
    _record_check maintenance_celery_start pass
    _summary_set REHEARSAL_HISTORICAL_HEARTBEAT_PHASE registered
    ok "Current worker registered and readiness passed"
}

_cold_start_maintenance() {
    local log="$EVIDENCE_DIR/maintenance-cold-start.log"
    : > "$log"
    _record_check maintenance_persisted "$(_summary_get REHEARSAL_CHECK_MAINTENANCE_PERSISTED || true)"

    say "Forward: cold-starting candidate services with persisted maintenance"
    if ! _compose stop -t 20 backend celery-worker celery-beat >> "$log" 2>&1; then
        printf '[FAIL] candidate writer stop failed before cold maintenance\n' >> "$log"
        return 1
    fi
    if ! _compose stop -t 10 traefik frontend >> "$log" 2>&1; then
        printf '[FAIL] ingress/frontend stop failed before cold maintenance\n' >> "$log"
        return 1
    fi
    _assert_ingress_stopped
    if _is_true "${REHEARSAL_INJECT_HISTORICAL_HEARTBEAT:-false}"; then
        if ! _cold_start_historical_heartbeat "$log"; then
            return 1
        fi
    else
        if ! _compose up -d --no-build --pull never backend celery-worker celery-beat >> "$log" 2>&1; then
            printf '[FAIL] candidate services did not start from stopped containers\n' >> "$log"
            return 1
        fi
        if ! _wait_running 300 \
            "${PROJECT}-backend" "${PROJECT}-celery-worker" "${PROJECT}-celery-beat"; then
            printf '[FAIL] candidate backend/worker/Beat containers are not running\n' >> "$log"
            return 1
        fi
        _record_check maintenance_celery_start pass
        ok "Candidate backend, worker and Beat started with ingress closed"
    fi

    if _wait_container_healthy 300 "${PROJECT}-backend"; then
        printf '[PASS] backend Docker healthcheck passed in maintenance\n' >> "$log"
    else
        printf '[FAIL] backend Docker healthcheck did not pass in maintenance\n' >> "$log"
        return 1
    fi
    if ! _wait_backend_maintenance 60; then
        printf '[FAIL] backend internal health did not report maintenance\n' >> "$log"
        return 1
    fi
    _record_check maintenance_backend_health pass
    ok "Backend Docker healthcheck and internal maintenance response passed"

    if ! _wait_worker_heartbeat "$REHEARSAL_WORKER_TIMEOUT_SECONDS"; then
        printf '[FAIL] candidate worker did not publish a fresh heartbeat\n' >> "$log"
        return 1
    fi
    _record_check maintenance_worker_heartbeat pass
    ok "Candidate worker published a fresh heartbeat"

    local doctor_log="$EVIDENCE_DIR/doctor-post-upgrade-maintenance.log"
    if _ctl_enabled; then
        if _run_logged "$doctor_log" _run_ctl_bounded_local "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
            doctor --post-upgrade --allow-maintenance \
            --expected-version "$REHEARSAL_CANDIDATE_VERSION"; then
            _record_check maintenance_local_doctor pass
            ok "Local shipped post-upgrade verifier passed in maintenance"
        else
            _record_check maintenance_local_doctor fail
            if _is_true "$REHEARSAL_STRICT"; then
                printf '[FAIL] strict local post-upgrade verification failed in maintenance\n' >> "$log"
                return 1
            fi
            warn "Local post-upgrade verification failed in diagnostic mode"
        fi
    else
        _record_check maintenance_local_doctor skipped
        if _is_true "$REHEARSAL_STRICT"; then
            printf '[FAIL] strict rehearsal requires the shipped local post-upgrade verifier\n' >> "$log"
            return 1
        fi
        warn "Shipped doctor path unavailable; local post-upgrade verification recorded as skipped"
    fi

    local probe
    if probe="$(_probe_health_version "$REHEARSAL_CANDIDATE_VERSION" true)"; then
        _record_check maintenance_public_closed fail
        printf '[FAIL] public verifier unexpectedly passed with ingress stopped: %s\n' "$probe" >> "$log"
        return 1
    fi
    _record_check maintenance_public_closed pass
    printf '[PASS] public verifier failed as expected with ingress stopped\n' >> "$log"
    ok "Public verifier failed while ingress was closed"

    if ! _clear_maintenance_private; then
        _record_check maintenance_private_clear fail
        return 1
    fi
    _record_check maintenance_private_clear pass
    ok "Maintenance cleared through the private tested path"

    local strict_doctor_log="$EVIDENCE_DIR/doctor-post-upgrade-maintenance-strict.log"
    if _ctl_enabled; then
        if _run_logged "$strict_doctor_log" _run_ctl_bounded_local "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
            doctor --post-upgrade --expected-version "$REHEARSAL_CANDIDATE_VERSION"; then
            _record_check maintenance_local_doctor_strict pass
            ok "Local shipped verifier passed after maintenance cleared without --allow-maintenance"
        else
            _record_check maintenance_local_doctor_strict fail
            printf '[FAIL] local verifier failed after maintenance cleared (lingering maintenance?)\n' >> "$log"
            if _is_true "$REHEARSAL_STRICT"; then
                return 1
            fi
            warn "Local verifier failed after maintenance cleared in diagnostic mode"
        fi
    else
        _record_check maintenance_local_doctor_strict skipped
        if _is_true "$REHEARSAL_STRICT"; then
            printf '[FAIL] strict rehearsal requires the post-clear local verifier\n' >> "$log"
            return 1
        fi
    fi

    if ! _compose up -d --no-build --pull never frontend >> "$log" 2>&1; then
        printf '[FAIL] frontend did not start after maintenance cleared\n' >> "$log"
        return 1
    fi
    if ! _wait_running 180 "${PROJECT}-frontend"; then
        printf '[FAIL] frontend container is not running\n' >> "$log"
        return 1
    fi
    if ! _wait_container_healthy 180 "${PROJECT}-frontend"; then
        printf '[FAIL] frontend did not report healthy\n' >> "$log"
        return 1
    fi
    _record_check maintenance_frontend_ready pass
    ok "Candidate frontend is running and healthy before ingress opens"

    if ! _compose up -d --no-build --pull never traefik >> "$log" 2>&1; then
        printf '[FAIL] Traefik did not start after the frontend check\n' >> "$log"
        return 1
    fi
    if ! _wait_running 180 "${PROJECT}-traefik"; then
        printf '[FAIL] Traefik container is not running\n' >> "$log"
        return 1
    fi
    if ! _wait_public "$REHEARSAL_CANDIDATE_VERSION" "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS"; then
        printf '[FAIL] public verifier did not pass after ingress reopened\n' >> "$log"
        return 1
    fi
    _record_check maintenance_public_verified pass
    _record_check cold_maintenance pass
    ok "Cold maintenance startup, private clearing and public recovery passed"
}

# ─── nukelabctl capability probes ──────────────────────────────────────────

_source_grep() {
    grep -Rqs -- "$1" \
        "$REPO_ROOT/scripts/lib.sh" \
        "$REPO_ROOT/nukelabctl" \
        "$REPO_ROOT/scripts/manage.d" \
        "$REPO_ROOT/scripts/doctor"
}

_ctl_isolation_supported() {
    _source_grep NUKELAB_PROJECT_OVERRIDE \
        && _source_grep NUKELAB_ENV_FILE \
        && _source_grep NUKELAB_STATE_FILE_OVERRIDE \
        && _source_grep DOCTOR_API_BASE_URL \
        && _source_grep DOCTOR_CONTAINER_PREFIX
}

_ctl_allow_maintenance_supported() {
    _source_grep --allow-maintenance
}

_ctl_local_probe_supported() {
    _source_grep DOCTOR_API_PROBE \
        && _source_grep --pre-upgrade
}

_ctl_retry_supported() {
    _source_grep DOCTOR_INGRESS_RETRIES
}

_ctl_upgrade_supported() {
    # The shipped controller must expose the foreground/record-dir contract
    # and the rehearsal stage-skip seam for pre-staged local images.
    _source_grep 'cmd_upgrade()' \
        && _source_grep 'NUKELAB_UPGRADE_RECORD_DIR' \
        && _source_grep 'NUKELAB_UPGRADE_SKIP_STAGE_UPDATE'
}

_require_strict_shipped_path() {
    if ! _is_true "$REHEARSAL_STRICT"; then
        _summary_set REHEARSAL_SHIPPED_PATH diagnostic
        return 0
    fi
    if [ "$REHEARSAL_CTL_MODE" = "compose" ]; then
        die "Strict rehearsal requires the shipped nukelabctl path; REHEARSAL_CTL_MODE=compose is diagnostic-only"
    fi
    [ -x "$REPO_ROOT/nukelabctl" ] \
        || die "Strict rehearsal requires the shipped nukelabctl path at ${REPO_ROOT}/nukelabctl"
    _ctl_isolation_supported \
        || die "Strict rehearsal requires nukelabctl isolation overrides: NUKELAB_PROJECT_OVERRIDE, NUKELAB_ENV_FILE, NUKELAB_STATE_FILE_OVERRIDE, DOCTOR_API_BASE_URL, DOCTOR_CONTAINER_PREFIX"
    _ctl_allow_maintenance_supported \
        || die "Strict rehearsal requires nukelabctl doctor --allow-maintenance"
    _ctl_local_probe_supported \
        || die "Strict rehearsal requires nukelabctl doctor --pre-upgrade and DOCTOR_API_PROBE local support"
    _ctl_upgrade_supported \
        || die "Strict rehearsal requires the shipped upgrade controller (nukelabctl upgrade --foreground --record-dir with NUKELAB_UPGRADE_RECORD_DIR support)"
    _summary_set REHEARSAL_SHIPPED_PATH available
    _summary_set REHEARSAL_CTL_MODE nukelabctl
    ok "Strict shipped nukelabctl path selected"
}

_record_capabilities() {
    local isolation=unsupported allow=unsupported retry=unsupported upgrade_ctl=unsupported
    if _ctl_isolation_supported; then isolation=supported; fi
    if _ctl_allow_maintenance_supported; then allow=supported; fi
    if _ctl_retry_supported; then retry=supported; fi
    if _ctl_upgrade_supported; then upgrade_ctl=supported; fi
    _summary_set REHEARSAL_CTL_ISOLATION "$isolation"
    _summary_set REHEARSAL_CTL_MAINTENANCE "$allow"
    _summary_set REHEARSAL_CTL_RETRY "$retry"
    _summary_set REHEARSAL_CTL_UPGRADE "$upgrade_ctl"
    _summary_set REHEARSAL_CTL_MODE "$REHEARSAL_CTL_MODE"
    _summary_set REHEARSAL_STRICT "$REHEARSAL_STRICT"
    if _is_true "$REHEARSAL_STRICT"; then
        _summary_set REHEARSAL_SHIPPED_PATH required
    else
        _summary_set REHEARSAL_SHIPPED_PATH diagnostic
    fi
}

_run_ctl_bounded() {
    local seconds="$1"
    shift
    (
        cd "$REPO_ROOT"
        timeout "$seconds" env \
            COMPOSE="$COMPOSE_CMD" \
            COMPOSE_OVERLAYS="$(_compose_overlays_arg)" \
            CONTAINER_ENGINE="$ENGINE" \
            NUKELAB_ENV_FILE="$ENV_FILE" \
            NUKELAB_PROJECT_OVERRIDE="$PROJECT" \
            NUKELAB_STATE_FILE_OVERRIDE="$STATE_FILE" \
            COMPOSE_PROJECT_NAME="$PROJECT" \
            DOCTOR_API_BASE_URL="http://127.0.0.1:${REHEARSAL_HTTP_PORT}" \
            DOCTOR_API_PROBE="${CTL_DOCTOR_API_PROBE:-public}" \
            DOCTOR_CONTAINER_PREFIX="$PROJECT" \
            NUKELAB_CONTAINER_PREFIX="$PROJECT" \
            NUKELAB_UPGRADE_RECORD_DIR="${UPGRADE_RECORD_DIR:-}" \
            NUKELAB_UPGRADE_SKIP_STAGE_UPDATE="${REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE:-false}" \
            DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS="${REHEARSAL_PUBLIC_TIMEOUT_SECONDS}" \
            DOCTOR_INGRESS_RETRIES="${REHEARSAL_PROBE_RETRIES}" \
            DOCTOR_INGRESS_RETRY_DELAY_SECONDS="${REHEARSAL_PROBE_DELAY_SECONDS}" \
            ./nukelabctl "$@"
    )
}

_run_ctl() {
    (
        cd "$REPO_ROOT"
        COMPOSE="$COMPOSE_CMD" \
            COMPOSE_OVERLAYS="$(_compose_overlays_arg)" \
            CONTAINER_ENGINE="$ENGINE" \
            NUKELAB_ENV_FILE="$ENV_FILE" \
            NUKELAB_PROJECT_OVERRIDE="$PROJECT" \
            NUKELAB_STATE_FILE_OVERRIDE="$STATE_FILE" \
            COMPOSE_PROJECT_NAME="$PROJECT" \
            DOCTOR_API_BASE_URL="http://127.0.0.1:${REHEARSAL_HTTP_PORT}" \
            DOCTOR_API_PROBE="${CTL_DOCTOR_API_PROBE:-public}" \
            DOCTOR_CONTAINER_PREFIX="$PROJECT" \
            NUKELAB_CONTAINER_PREFIX="$PROJECT" \
            NUKELAB_UPGRADE_RECORD_DIR="${UPGRADE_RECORD_DIR:-}" \
            NUKELAB_UPGRADE_SKIP_STAGE_UPDATE="${REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE:-false}" \
            DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS="${REHEARSAL_PUBLIC_TIMEOUT_SECONDS}" \
            DOCTOR_INGRESS_RETRIES="${REHEARSAL_PROBE_RETRIES}" \
            DOCTOR_INGRESS_RETRY_DELAY_SECONDS="${REHEARSAL_PROBE_DELAY_SECONDS}" \
            ./nukelabctl "$@"
    )
}

_run_ctl_local_with() {
    local runner="$1"
    shift
    local saved="$CTL_DOCTOR_API_PROBE"
    local rc=0
    CTL_DOCTOR_API_PROBE=local
    "$runner" "$@" || rc=$?
    CTL_DOCTOR_API_PROBE="$saved"
    return "$rc"
}

_run_ctl_bounded_local() {
    _run_ctl_local_with _run_ctl_bounded "$@"
}

_run_ctl_local() {
    _run_ctl_local_with _run_ctl "$@"
}

_ctl_enabled() {
    if _is_true "$REHEARSAL_STRICT"; then
        [ "$REHEARSAL_CTL_MODE" = "compose" ] && return 1
        _ctl_isolation_supported
        return $?
    fi
    case "$REHEARSAL_CTL_MODE" in
        compose) return 1 ;;
        nukelabctl) return 0 ;;
        auto)
            _ctl_isolation_supported
            return $?
            ;;
    esac
    return 1
}

_run_upgrade_controller() {
    # Drive the shipped controller in the foreground so the harness owns
    # logs, timeout and the exit status. The record directory and resolved
    # Compose/overlays/project arrive via the _run_ctl environment; the
    # stage-skip seam tells the controller the harness already retagged
    # the pinned local candidate images (its local verification still runs).
    if ! _ctl_enabled || ! _ctl_upgrade_supported; then
        _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-unavailable
        return 1
    fi
    local saved_skip="$REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE"
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE=true
    _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade
    _summary_set REHEARSAL_UPGRADE_RECORD_DIR "$UPGRADE_RECORD_DIR"
    local rc=0
    _run_ctl_bounded "${REHEARSAL_UPGRADE_TIMEOUT_SECONDS:-1800}" \
        upgrade --foreground \
        --record-dir "$UPGRADE_RECORD_DIR" \
        --target-version "$REHEARSAL_CANDIDATE_VERSION" \
        --previous-version "$REHEARSAL_PREVIOUS_VERSION" \
        --target-image-tag "rehearsal-${PROJECT}-candidate" \
        --expected-revision "$REHEARSAL_EXPECTED_HEAD" || rc=$?
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE="$saved_skip"
    return "$rc"
}

_run_upgrade_controller_resume() {
    # Foreground agreement-checked resume of a previously attempted
    # controller record (writer-failure / migration-kill recovery, or a
    # session-loss job that stopped). Same pre-staged-image seam as the
    # fresh run; the controller re-verifies revision, checkpoint hash and
    # data-container identities before continuing from the recorded phase.
    if ! _ctl_enabled || ! _ctl_upgrade_supported; then
        _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-unavailable
        return 1
    fi
    local saved_skip="$REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE"
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE=true
    _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade
    _summary_set REHEARSAL_UPGRADE_RECORD_DIR "$UPGRADE_RECORD_DIR"
    local rc=0
    _run_ctl_bounded "${REHEARSAL_UPGRADE_TIMEOUT_SECONDS:-1800}" \
        upgrade --foreground --resume \
        --record-dir "$UPGRADE_RECORD_DIR" \
        --target-version "$REHEARSAL_CANDIDATE_VERSION" \
        --previous-version "$REHEARSAL_PREVIOUS_VERSION" \
        --target-image-tag "rehearsal-${PROJECT}-candidate" \
        --expected-revision "$REHEARSAL_EXPECTED_HEAD" || rc=$?
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE="$saved_skip"
    return "$rc"
}

_run_upgrade_prepare() {
    if ! _ctl_enabled || ! _ctl_upgrade_supported; then
        _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-unavailable
        return 1
    fi
    _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade
    _run_ctl_bounded "${REHEARSAL_UPGRADE_TIMEOUT_SECONDS:-1800}" \
        upgrade --prepare \
        --record-dir "$UPGRADE_RECORD_DIR" \
        --target-version "$REHEARSAL_CANDIDATE_VERSION" \
        --previous-version "$REHEARSAL_PREVIOUS_VERSION" \
        --target-image-tag "rehearsal-${PROJECT}-candidate" \
        --expected-revision "$REHEARSAL_EXPECTED_HEAD"
}

_run_upgrade_dry_run() {
    if ! _ctl_enabled || ! _ctl_upgrade_supported; then
        return 1
    fi
    _run_ctl_bounded "${REHEARSAL_UPGRADE_TIMEOUT_SECONDS:-1800}" \
        upgrade --dry-run \
        --target-version "$REHEARSAL_CANDIDATE_VERSION" \
        --previous-version "$REHEARSAL_PREVIOUS_VERSION" \
        --target-image-tag "rehearsal-${PROJECT}-candidate" \
        --expected-revision "$REHEARSAL_EXPECTED_HEAD"
}

_run_upgrade_controller_rollback() {
    if ! _ctl_enabled || ! _ctl_upgrade_supported; then
        _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-unavailable
        return 1
    fi
    _run_ctl_bounded "${REHEARSAL_UPGRADE_TIMEOUT_SECONDS:-1800}" \
        upgrade --foreground --rollback \
        --record-dir "$UPGRADE_RECORD_DIR" \
        --target-version "$REHEARSAL_CANDIDATE_VERSION" \
        --previous-version "$REHEARSAL_PREVIOUS_VERSION" \
        --target-image-tag "rehearsal-${PROJECT}-candidate" \
        --expected-revision "$REHEARSAL_EXPECTED_HEAD"
}

_assert_upgrade_record_no_secrets() {
    local record="${UPGRADE_RECORD_DIR:-}"
    [ -n "$record" ] && [ -d "$record" ] || die "Upgrade record directory is missing: ${record:-unset}"
    [ -f "$ENV_FILE" ] || return 0
    local line key value
    while IFS= read -r line || [ -n "$line" ]; do
        case "$line" in
            "" | \#*) continue ;;
        esac
        key="${line%%=*}"
        value="${line#*=}"
        case "${key^^}" in
            *SECRET* | *PASSWORD* | *TOKEN* | *CREDENTIAL*) ;;
            *) continue ;;
        esac
        [ -n "$value" ] || continue
        [ "${#value}" -ge 8 ] || continue
        if grep -R -F -q -- "$value" "$record" 2> /dev/null; then
            die "Upgrade record ${record} contains a secret value for ${key}"
        fi
    done < "$ENV_FILE"
}

_upgrade_record_state() {
    printf '%s\n' "$UPGRADE_RECORD_DIR/state.env"
}

_checkpoint_intact_from_record() {
    local state
    state="$(_upgrade_record_state)"
    [ -f "$state" ] || return 1
    local path hash observed
    path="$(_upgrade_record_value "$state" CHECKPOINT_PATH)"
    hash="$(_upgrade_record_value "$state" CHECKPOINT_SHA256)"
    [ -n "$path" ] && [ -f "$path" ] && [ -n "$hash" ] || return 1
    observed="$(sha256sum "$path" 2> /dev/null | awk '{ print $1 }')"
    [ "$observed" = "$hash" ]
}

_wait_upgrade_record_terminal() {
    # Poll the controller record until complete (0), failed/dead (2), or
    # the bound expires (1). The detached job is the only writer of state.
    local timeout="${1:-300}"
    local deadline=$((SECONDS + timeout))
    local state phase status pid dead_polls=0
    state="$(_upgrade_record_state)"
    while [ "$SECONDS" -lt "$deadline" ]; do
        phase="$(_upgrade_record_value "$state" PHASE)"
        status="$(_upgrade_record_value "$state" STATUS)"
        if [ "$phase" = "complete" ] && [ "$status" = "complete" ]; then
            return 0
        fi
        if [ "$status" = "failed" ]; then
            return 2
        fi
        pid="$(_upgrade_record_value "$state" PID)"
        [ -n "$pid" ] || pid="$(cat "$UPGRADE_RECORD_DIR/job.pid" 2> /dev/null || true)"
        if [ -n "$pid" ] && ! kill -0 "$pid" 2> /dev/null; then
            dead_polls=$((dead_polls + 1))
            if [ "$dead_polls" -ge 2 ]; then
                return 2
            fi
        else
            dead_polls=0
        fi
        sleep 2
    done
    return 1
}

_upgrade_current_job_pid() {
    local pid=""
    pid="$(_upgrade_record_value "$(_upgrade_record_state)" PID)"
    [ -n "$pid" ] || pid="$(cat "$UPGRADE_RECORD_DIR/job.pid" 2> /dev/null || true)"
    printf '%s\n' "$pid"
}

_wait_upgrade_job_pid() {
    # Wait for the job PID recorded for a just-launched attempt. When an
    # old PID is supplied, only a changed (new job) PID satisfies the
    # wait: a previous attempt's pid file must never be mistaken for the
    # new job.
    local timeout="${1:-120}"
    local old_pid="${2:-}"
    local deadline=$((SECONDS + timeout))
    local pid=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        pid="$(_upgrade_current_job_pid)"
        if [ -n "$pid" ] && [ "$pid" != "$old_pid" ]; then
            printf '%s\n' "$pid"
            return 0
        fi
        sleep 1
    done
    return 1
}

_require_strict_for_controller_injections() {
    # The controller fault injections drive real shipped-controller
    # attempts; the diagnostic hand-stepped path cannot exercise them.
    local injection
    for injection in session-loss migration-kill writer-failure; do
        if _has_injection "$injection"; then
            if ! _is_true "$REHEARSAL_STRICT"; then
                die "REHEARSAL_INJECT=${injection} requires the strict shipped-controller forward path; unset it or set REHEARSAL_STRICT=true"
            fi
        fi
    done
}

# ─── Controller fault-injection attempts ───────────────────────────────────
# Each attempt is one bounded run (or killed run) of the shipped controller
# followed by gate assertions against the durable record and the live
# containers. A failed attempt is recovered by the next resume attempt in
# _forward_via_upgrade_controller, so the rehearsal still proves exactly
# one successful candidate completion.

_write_writer_failure_overlay() {
    cat > "$WRITER_FAILURE_OVERLAY" << 'EOF'
# Generated writer-failure poison for the rehearsal only. The candidate
# backend is recreated with a user-auth private-key path that does not
# exist in the container, so production settings validation fails at
# startup and the recreate never becomes healthy. Rendered-settings
# preflight still passes (it checks required key presence, not this
# path, and never executes the candidate backend). The checkpoint phase
# completes before the migrate phase recreates the backend.
services:
    backend:
        environment:
            USER_AUTH_PRIVATE_KEY_PATH: /run/user-secrets/rehearsal-writer-missing-private.pem
EOF
}

_writer_failure_attempt() {
    local pre_revision="$1"
    say "Injection: writer-failure (candidate backend poisoned, expects migrate gate to fail closed)"
    local log="$EVIDENCE_DIR/injection-writer-failure.log"
    _write_writer_failure_overlay
    WRITER_POISON_ACTIVE=true
    local rc=0
    _run_logged "$log" _run_upgrade_controller || rc=$?
    WRITER_POISON_ACTIVE=false
    local state phase status revision
    state="$(_upgrade_record_state)"
    phase="$(_upgrade_record_value "$state" PHASE)"
    status="$(_upgrade_record_value "$state" STATUS)"
    revision="$(_db_revision)"
    _record_injection writer-failure PHASE_AT_FAILURE "${phase:-none}"
    _record_injection writer-failure REVISION_AFTER_FAILURE "${revision:-none}"
    local bounded=fail verifier=pass
    if [ "$rc" -ne 0 ]; then
        bounded=pass
    fi
    case "$phase" in
        migrate | readiness) ;;
        *) verifier=fail ;;
    esac
    [ "$status" = "failed" ] || verifier=fail
    [ "$revision" = "$pre_revision" ] || verifier=fail
    _checkpoint_intact_from_record || verifier=fail
    if _container_running "${PROJECT}-traefik"; then verifier=fail; fi
    if _container_running "${PROJECT}-frontend"; then verifier=fail; fi
    if _container_running "${PROJECT}-celery-worker"; then verifier=fail; fi
    if _container_running "${PROJECT}-celery-beat"; then verifier=fail; fi
    _record_injection writer-failure BOUNDED "$bounded"
    _record_injection writer-failure VERIFIER "$verifier"
    _record_injection writer-failure POISON missing-user-auth-private-key
    if [ "$bounded" = "pass" ] && [ "$verifier" = "pass" ]; then
        ok "Writer failure failed closed at phase ${phase} with ingress closed and checkpoint intact"
        return 0
    fi
    err "Writer-failure gates did not hold (controller rc=${rc} phase=${phase:-none} status=${status:-none} revision=${revision:-none})"
    return 1
}

_kill_backend_alembic() {
    # SIGKILL any `alembic upgrade` process inside the candidate backend
    # container. Prints the killed host-side container PIDs; returns
    # non-zero when no Alembic process is present yet.
    local container="${PROJECT}-backend"
    _container_running "$container" || return 1
    local program=""
    local candidate
    for candidate in python3 python; do
        # Basename token matching plus self-exclusion: the scanner argv
        # itself contains the search words, so a substring scan would
        # kill it, and the real Alembic argv is
        # `python /usr/local/bin/alembic upgrade head`.
        if "$ENGINE" exec -u 0 "$container" "$candidate" -c 'import os, signal
killed = []
for pid in os.listdir("/proc"):
    if not pid.isdigit() or int(pid) == os.getpid():
        continue
    try:
        with open("/proc/" + pid + "/cmdline", "rb") as handle:
            parts = handle.read().replace(b"\x00", b" ").decode("utf-8", "replace").split()
    except OSError:
        continue
    if any(part.rsplit("/", 1)[-1] == "alembic" for part in parts) and "upgrade" in parts:
        try:
            os.kill(int(pid), signal.SIGKILL)
            killed.append(pid)
        except OSError:
            pass
print(" ".join(killed))' 2> /dev/null | grep -q '[0-9]'; then
            program="$candidate"
            break
        fi
    done
    [ -n "$program" ]
}

_backend_container_id() {
    "$ENGINE" inspect -f '{{.Id}}' "${PROJECT}-backend" 2> /dev/null || true
}

_start_alembic_killer() {
    # Persistent in-container scanner: a host-side poll cannot reliably
    # land inside the short Alembic window (a handful of migrations),
    # so arm a detached exec session inside the candidate backend that
    # scans /proc every 50ms, SIGKILLs the first `alembic upgrade`
    # process (basename token match, self-excluded), and records the killed PID
    # in the fixture volume marker for host-side evidence. The loop is
    # time-bounded and exits after its first kill. Exec sessions do
    # not survive a container recreate, so the watcher re-arms when
    # the backend container ID changes.
    "$ENGINE" exec -d -u 0 "${PROJECT}-backend" python3 -c 'import os, signal, time
deadline = time.time() + 1800
marker = "/mnt/rehearsal-fixture/.migration-kill-marker"
while time.time() < deadline:
    for pid in os.listdir("/proc"):
        if not pid.isdigit() or int(pid) == os.getpid():
            continue
        try:
            with open("/proc/" + pid + "/cmdline", "rb") as handle:
                parts = handle.read().replace(b"\x00", b" ").decode("utf-8", "replace").split()
        except OSError:
            continue
        if any(part.rsplit("/", 1)[-1] == "alembic" for part in parts) and "upgrade" in parts:
            try:
                os.kill(int(pid), signal.SIGKILL)
            except OSError:
                continue
            try:
                with open(marker, "w") as handle:
                    handle.write(pid)
            except OSError:
                pass
            raise SystemExit(0)
    time.sleep(0.05)' 2> /dev/null
}

_migration_kill_marker() {
    # Plain engine exec (no -T flag; that spelling is compose-exec only).
    "$ENGINE" exec "${PROJECT}-backend" \
        cat /mnt/rehearsal-fixture/.migration-kill-marker 2> /dev/null || true
}

_migration_kill_marker_wait() {
    # The marker is written before Alembic's death propagates to the
    # controller record, but a single host exec can still race a
    # container restart moment; retry briefly before concluding the
    # kill never landed.
    local tries=0 marker=""
    while [ "$tries" -lt 15 ]; do
        marker="$(_migration_kill_marker)"
        if [ -n "$marker" ]; then
            printf '%s' "$marker"
            return 0
        fi
        sleep 2
        tries=$((tries + 1))
    done
    return 0
}

_migration_kill_attempt() {
    local mode="$1"
    local pre_revision="$2"
    say "Injection: migration-kill (SIGKILL Alembic mid-migration, then agreement-checked resume)"
    local log="$EVIDENCE_DIR/injection-migration-kill.log"
    local -a args=(upgrade)
    if [ "$mode" = "resume" ]; then
        args+=(--resume)
    fi
    args+=(--record-dir "$UPGRADE_RECORD_DIR"
        --target-version "$REHEARSAL_CANDIDATE_VERSION"
        --previous-version "$REHEARSAL_PREVIOUS_VERSION"
        --target-image-tag "rehearsal-${PROJECT}-candidate"
        --expected-revision "$REHEARSAL_EXPECTED_HEAD")
    local old_job_pid=""
    old_job_pid="$(_upgrade_current_job_pid)"
    local saved_skip="$REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE"
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE=true
    local launch_rc=0
    _run_logged "$log" _run_ctl "${args[@]}" || launch_rc=$?
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE="$saved_skip"
    if [ "$launch_rc" -ne 0 ]; then
        _record_injection migration-kill BOUNDED fail
        _record_injection migration-kill VERIFIER fail
        err "Migration-kill detached controller launch failed"
        return 1
    fi
    local job_pid=""
    job_pid="$(_wait_upgrade_job_pid 120 "$old_job_pid" || true)"
    local state phase status seen_running=false killer_cid="" host_killed=fail
    state="$(_upgrade_record_state)"
    local deadline=$((SECONDS + ${REHEARSAL_UPGRADE_TIMEOUT_SECONDS:-1800}))
    while [ "$SECONDS" -lt "$deadline" ]; do
        phase="$(_upgrade_record_value "$state" PHASE)"
        status="$(_upgrade_record_value "$state" STATUS)"
        if [ "$status" = "running" ]; then
            seen_running=true
        fi
        # A previous attempt's failed status lingers in the record until
        # the new job writes its first running state; only a failure
        # observed after this job ran counts as this attempt's outcome.
        if [ "$phase" = "complete" ] || { [ "$status" = "failed" ] && $seen_running; }; then
            break
        fi
        if [ "$phase" = "migrate" ]; then
            # Arm the in-container killer for this backend incarnation
            # (re-arm after a recreate changes the container ID); fall
            # back to a host-side scan until an incarnation is armed.
            local cid=""
            cid="$(_backend_container_id)"
            if [ -n "$cid" ] && [ "$cid" != "$killer_cid" ] \
                && _container_running "${PROJECT}-backend" \
                && _start_alembic_killer; then
                killer_cid="$cid"
            fi
            if [ -z "$killer_cid" ] && _kill_backend_alembic; then
                host_killed=pass
            fi
        fi
        sleep 0.5
    done
    local terminal_rc=0
    _wait_upgrade_record_terminal 300 || terminal_rc=$?
    local marker=""
    marker="$(_migration_kill_marker_wait)"
    local killed=fail
    if [ -n "$marker" ] || [ "$host_killed" = "pass" ]; then
        killed=pass
        _record_injection migration-kill KILL_RESULT alembic-sigkill
        if [ -n "$marker" ]; then
            _record_injection migration-kill KILLED_PID "$marker"
        fi
    else
        _record_injection migration-kill KILL_RESULT not-killed
    fi
    phase="$(_upgrade_record_value "$state" PHASE)"
    status="$(_upgrade_record_value "$state" STATUS)"
    local revision=""
    revision="$(_db_revision)"
    _record_injection migration-kill PHASE_AFTER_KILL "${phase:-none}"
    _record_injection migration-kill REVISION_AFTER_KILL "${revision:-none}"
    _record_injection migration-kill JOB_PID "${job_pid:-none}"
    local bounded=fail verifier=pass
    if [ "$killed" = "pass" ] && [ "$terminal_rc" -eq 2 ]; then
        bounded=pass
    fi
    case "$revision" in
        "$pre_revision" | "$REHEARSAL_EXPECTED_HEAD") ;;
        *) verifier=fail ;;
    esac
    case "$phase" in
        migrate | readiness | complete) ;;
        *) verifier=fail ;;
    esac
    [ "$phase" != "complete" ] || verifier=fail
    _checkpoint_intact_from_record || verifier=fail
    if _container_running "${PROJECT}-traefik"; then verifier=fail; fi
    if _container_running "${PROJECT}-frontend"; then verifier=fail; fi
    if _container_running "${PROJECT}-celery-worker"; then verifier=fail; fi
    if _container_running "${PROJECT}-celery-beat"; then verifier=fail; fi
    _record_injection migration-kill BOUNDED "$bounded"
    _record_injection migration-kill VERIFIER "$verifier"
    if [ "$bounded" = "pass" ] && [ "$verifier" = "pass" ]; then
        ok "Migration kill terminated the controller failed at revision ${revision} with ingress closed and checkpoint intact"
        return 0
    fi
    err "Migration-kill gates did not hold (killed=${killed} terminal=${terminal_rc} phase=${phase:-none} revision=${revision:-none})"
    return 1
}

_session_loss_launch_command() {
    # Build the setsid launcher payload: record launcher PID/PGID, then
    # run the shipped controller detached (no --foreground) with the
    # same sanitized environment _run_ctl_bounded passes, then linger
    # like an operator SSH shell so the harness can SIGHUP the session.
    local mode="$1"
    local launcher_log="$2"
    local ids_file="$3"
    local -a env_pairs=(
        "COMPOSE=$COMPOSE_CMD"
        "COMPOSE_OVERLAYS=$(_compose_overlays_arg)"
        "CONTAINER_ENGINE=$ENGINE"
        "NUKELAB_ENV_FILE=$ENV_FILE"
        "NUKELAB_PROJECT_OVERRIDE=$PROJECT"
        "NUKELAB_STATE_FILE_OVERRIDE=$STATE_FILE"
        "COMPOSE_PROJECT_NAME=$PROJECT"
        "DOCTOR_API_BASE_URL=http://127.0.0.1:${REHEARSAL_HTTP_PORT}"
        "DOCTOR_API_PROBE=${CTL_DOCTOR_API_PROBE:-public}"
        "DOCTOR_CONTAINER_PREFIX=$PROJECT"
        "NUKELAB_CONTAINER_PREFIX=$PROJECT"
        "NUKELAB_UPGRADE_RECORD_DIR=$UPGRADE_RECORD_DIR"
        "NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true"
        "DOCTOR_POST_UPGRADE_TIMEOUT_SECONDS=$REHEARSAL_PUBLIC_TIMEOUT_SECONDS"
        "DOCTOR_INGRESS_RETRIES=$REHEARSAL_PROBE_RETRIES"
        "DOCTOR_INGRESS_RETRY_DELAY_SECONDS=$REHEARSAL_PROBE_DELAY_SECONDS"
    )
    local -a ctl_args=(upgrade)
    if [ "$mode" = "resume" ]; then
        ctl_args+=(--resume)
    fi
    ctl_args+=(--record-dir "$UPGRADE_RECORD_DIR"
        --target-version "$REHEARSAL_CANDIDATE_VERSION"
        --previous-version "$REHEARSAL_PREVIOUS_VERSION"
        --target-image-tag "rehearsal-${PROJECT}-candidate"
        --expected-revision "$REHEARSAL_EXPECTED_HEAD")
    local cmd=""
    cmd="printf '%s %s\n' \"\$\$\" \"\$\$\" > $(printf '%q' "$ids_file"); cd $(printf '%q' "$REPO_ROOT") && env"
    local pair arg
    for pair in "${env_pairs[@]}"; do
        cmd+=" $(printf '%q' "$pair")"
    done
    cmd+=" $(printf '%q' "./nukelabctl")"
    for arg in "${ctl_args[@]}"; do
        cmd+=" $(printf '%q' "$arg")"
    done
    cmd+=" >> $(printf '%q' "$launcher_log") 2>&1; sleep 3600"
    printf '%s\n' "$cmd"
}

_session_loss_launch() {
    # Launch the controller detached (no --foreground) from a dedicated
    # setsid launcher session that lingers like an operator SSH shell
    # (for example `nukelabctl upgrade` followed by watching --status).
    # The shipped controller itself setsid-detaches the job, so killing
    # this launcher process group simulates SSH loss without touching
    # the job session. Sets SESSION_LAUNCHER_PID / SESSION_LAUNCHER_PGID.
    local mode="$1"
    local launcher_log="$2"
    local ids_file="$EVIDENCE_DIR/session-launcher.ids"
    rm -f "$ids_file"
    local cmd=""
    cmd="$(_session_loss_launch_command "$mode" "$launcher_log" "$ids_file")"
    SESSION_LAUNCHER_PID=""
    SESSION_LAUNCHER_PGID=""
    setsid bash -c "$cmd" > /dev/null 2>&1 &
    SESSION_LAUNCHER_PID=$!
    local deadline=$((SECONDS + 30))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if [ -s "$ids_file" ]; then
            read -r SESSION_LAUNCHER_PID SESSION_LAUNCHER_PGID < "$ids_file" || true
            break
        fi
        sleep 0.2
    done
    [ -n "$SESSION_LAUNCHER_PID" ] && [ -n "$SESSION_LAUNCHER_PGID" ]
}

_session_loss_attempt() {
    local mode="$1"
    say "Injection: session-loss (detached controller, SIGHUP to the launcher session)"
    local log="$EVIDENCE_DIR/injection-session-loss.log"
    : > "$log"
    local old_job_pid=""
    old_job_pid="$(_upgrade_current_job_pid)"
    if ! _session_loss_launch "$mode" "$log"; then
        _record_injection session-loss BOUNDED fail
        _record_injection session-loss VERIFIER fail
        _record_injection session-loss RECOVERED fail
        err "Session-loss detached launch did not start"
        return 1
    fi
    local job_pid=""
    job_pid="$(_wait_upgrade_job_pid 120 "$old_job_pid" || true)"
    local state phase_before updated_before
    state="$(_upgrade_record_state)"
    phase_before="$(_upgrade_record_value "$state" PHASE)"
    updated_before="$(_upgrade_record_value "$state" UPDATED_UTC)"
    _record_injection session-loss LAUNCHER_PID "${SESSION_LAUNCHER_PID:-none}"
    _record_injection session-loss LAUNCHER_PGID "${SESSION_LAUNCHER_PGID:-none}"
    _record_injection session-loss JOB_PID "${job_pid:-none}"
    _record_injection session-loss PHASE_BEFORE_HUP "${phase_before:-none}"
    local hup_sent=fail
    if [ -n "${SESSION_LAUNCHER_PGID:-}" ] \
        && kill -HUP -- "-$SESSION_LAUNCHER_PGID" >> "$log" 2>&1; then
        hup_sent=pass
    elif [ -n "${SESSION_LAUNCHER_PID:-}" ] \
        && kill -HUP "$SESSION_LAUNCHER_PID" >> "$log" 2>&1; then
        hup_sent=pass
    fi
    sleep 2
    local survived=fail launcher_gone=skipped
    if [ -n "$job_pid" ] && kill -0 "$job_pid" 2> /dev/null; then
        survived=pass
    fi
    if [ -n "${SESSION_LAUNCHER_PID:-}" ] && ! kill -0 "$SESSION_LAUNCHER_PID" 2> /dev/null; then
        launcher_gone=pass
    fi
    _record_injection session-loss LAUNCHER_GONE "$launcher_gone"
    local bounded=fail
    if [ "$hup_sent" = "pass" ] && [ "$survived" = "pass" ]; then
        bounded=pass
    fi
    _record_injection session-loss BOUNDED "$bounded"
    # Progress: the record phase or update stamp must advance (or the
    # job log must grow) while the job lives on without its launcher.
    local advanced=fail
    local log_size_before=0
    [ -f "$UPGRADE_RECORD_DIR/job.log" ] && log_size_before="$(stat -c%s "$UPGRADE_RECORD_DIR/job.log" 2> /dev/null || printf '0')"
    local deadline=$((SECONDS + 180))
    while [ "$SECONDS" -lt "$deadline" ]; do
        local now_phase now_updated now_size=0
        now_phase="$(_upgrade_record_value "$state" PHASE)"
        now_updated="$(_upgrade_record_value "$state" UPDATED_UTC)"
        [ -f "$UPGRADE_RECORD_DIR/job.log" ] && now_size="$(stat -c%s "$UPGRADE_RECORD_DIR/job.log" 2> /dev/null || printf '0')"
        if { [ -n "$now_phase" ] && [ -n "$phase_before" ] && [ "$now_phase" != "$phase_before" ]; } \
            || { [ -n "$now_updated" ] && [ -n "$updated_before" ] && [ "$now_updated" != "$updated_before" ]; } \
            || [ "$now_size" -gt "$log_size_before" ]; then
            advanced=pass
            break
        fi
        if [ -n "$job_pid" ] && ! kill -0 "$job_pid" 2> /dev/null; then
            break
        fi
        sleep 2
    done
    local status_rc=1
    if _run_ctl_bounded 60 upgrade --status --record-dir "$UPGRADE_RECORD_DIR" >> "$log" 2>&1; then
        status_rc=0
    fi
    local verifier=fail
    if [ "$advanced" = "pass" ] && [ "$status_rc" -eq 0 ]; then
        verifier=pass
    fi
    _record_injection session-loss PROGRESSED "$advanced"
    _record_injection session-loss VERIFIER "$verifier"
    local terminal_rc=0
    _wait_upgrade_record_terminal "${REHEARSAL_UPGRADE_TIMEOUT_SECONDS:-1800}" || terminal_rc=$?
    if [ "$terminal_rc" -eq 0 ]; then
        _record_injection session-loss RECOVERED pass
        ok "Detached upgrade job survived SSH loss and completed"
        return 0
    fi
    warn "Detached upgrade job did not complete after session loss (terminal=${terminal_rc}); resuming in the foreground"
    if _run_logged "$EVIDENCE_DIR/upgrade-controller-session-resume.log" \
        _run_upgrade_controller_resume; then
        _record_injection session-loss RECOVERED pass
        ok "Upgrade resumed to completion after session loss"
        return 0
    fi
    _record_injection session-loss RECOVERED fail
    err "Session-loss recovery resume failed"
    return 1
}

_upgrade_record_value() {
    local file="$1"
    local key="$2"
    [ -f "$file" ] || return 1
    sed -n "s/^${key}=//p" "$file" | head -n 1
}

_forward_via_upgrade_controller() {
    say "Forward: driving the shipped upgrade controller"
    # Test-only injections keep their pre-candidate-writer failure
    # semantics; strict mode never falls back to the hand-stepped path.
    if _is_true "${REHEARSAL_INJECT_STOP_FAILURE:-false}"; then
        _record_check ingress_stop fail
        die "Injected ingress stop failure before candidate writer"
    fi
    if _is_true "${REHEARSAL_INJECT_CHECKPOINT_FAILURE:-false}"; then
        _record_check checkpoint fail
        die "Injected checkpoint failure before candidate writer"
    fi
    if _is_true "${REHEARSAL_FORCE_DB_MIGRATE_FAILURE:-false}"; then
        _summary_set REHEARSAL_DB_MIGRATE_MODE forced-failure
        _record_check candidate_migration fail
        die "Forced shipped db-migrate failure (REHEARSAL_FORCE_DB_MIGRATE_FAILURE=true); strict mode refuses the hand-stepped or direct-Alembic fallback"
    fi
    if _is_true "${REHEARSAL_INJECT_HISTORICAL_HEARTBEAT:-false}"; then
        die "REHEARSAL_INJECT_HISTORICAL_HEARTBEAT is exercised only by the diagnostic hand-stepped path; unset it for the strict controller rehearsal"
    fi
    if ! _ctl_enabled || ! _ctl_upgrade_supported; then
        _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-unavailable
        _record_check forward_controller fail
        die "Strict rehearsal requires the shipped upgrade controller; refusing the hand-stepped fallback"
    fi
    # The previous-release capture and overlay snapshot were taken by
    # `upgrade --prepare` before candidate overlays were written; keep the
    # pre-edited target env pins for the forward controller.
    _summary_set REHEARSAL_PRE_FORWARD_REVISION "$(_db_revision)"
    local pre_forward_revision
    pre_forward_revision="$(_summary_get REHEARSAL_PRE_FORWARD_REVISION)"
    local pre_counts
    pre_counts="$(_psql_file "$FIXTURE_DIR/fixture-counts.sql" | tr '\n' ' ')"
    _summary_set REHEARSAL_PRE_FORWARD_FIXTURE_COUNTS "$pre_counts"
    # Controller fault injections sequence bounded attempts before the
    # one successful completion: a poisoned writer attempt must fail
    # closed at migrate, a killed migration must terminate failed with
    # the checkpoint intact, and a session-loss attempt runs detached
    # (the completion attempt itself when requested). Each failed
    # attempt is recovered only by agreement-checked --resume.
    local attempted=false
    if _has_injection writer-failure; then
        if ! _writer_failure_attempt "$pre_forward_revision"; then
            _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-failed
            _record_check forward_controller fail
            die "Writer-failure injection did not fail closed; see ${EVIDENCE_DIR}/injection-writer-failure.log (record: ${UPGRADE_RECORD_DIR})"
        fi
        attempted=true
    fi
    if _has_injection migration-kill; then
        local kill_mode=fresh
        if $attempted; then
            kill_mode=resume
        fi
        if ! _migration_kill_attempt "$kill_mode" "$pre_forward_revision"; then
            _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-failed
            _record_check forward_controller fail
            die "Migration-kill injection did not terminate safely; see ${EVIDENCE_DIR}/injection-migration-kill.log (record: ${UPGRADE_RECORD_DIR})"
        fi
        attempted=true
    fi
    if _has_injection session-loss; then
        local session_mode=fresh
        if $attempted; then
            session_mode=resume
        fi
        if ! _session_loss_attempt "$session_mode"; then
            _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-failed
            _record_check forward_controller fail
            die "Session-loss injection did not complete or resume; see ${EVIDENCE_DIR}/injection-session-loss.log (record: ${UPGRADE_RECORD_DIR})"
        fi
    elif $attempted; then
        local resume_log="$EVIDENCE_DIR/upgrade-controller-resume.log"
        if ! _run_logged "$resume_log" _run_upgrade_controller_resume; then
            _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-failed
            _record_check forward_controller fail
            die "Shipped upgrade controller resume failed; see ${resume_log} (record: ${UPGRADE_RECORD_DIR}); strict mode does not fall back to the hand-stepped path"
        fi
    else
        local log="$EVIDENCE_DIR/upgrade-controller.log"
        if ! _run_logged "$log" _run_upgrade_controller; then
            _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade-failed
            _record_check forward_controller fail
            die "Shipped upgrade controller failed; see ${log} (record: ${UPGRADE_RECORD_DIR}); strict mode does not fall back to the hand-stepped path"
        fi
    fi
    local state="$UPGRADE_RECORD_DIR/state.env"
    [ -f "$state" ] || die "Shipped upgrade controller left no record at ${state}"
    local phase status pre_revision post_revision checkpoint_path checkpoint_sha
    phase="$(_upgrade_record_value "$state" PHASE)"
    status="$(_upgrade_record_value "$state" STATUS)"
    pre_revision="$(_upgrade_record_value "$state" PRE_REVISION)"
    post_revision="$(_upgrade_record_value "$state" POST_MIGRATE_REVISION)"
    checkpoint_path="$(_upgrade_record_value "$state" CHECKPOINT_PATH)"
    checkpoint_sha="$(_upgrade_record_value "$state" CHECKPOINT_SHA256)"
    [ "$phase" = "complete" ] && [ "$status" = "complete" ] \
        || die "Shipped upgrade controller record is not complete (phase=${phase:-none} status=${status:-none})"
    _assert_upgrade_record_no_secrets
    local previous_captured previous_source previous_agree overlay_manifest overlay_sha
    previous_captured="$(_upgrade_record_value "$state" PREVIOUS_CAPTURED)"
    previous_source="$(_upgrade_record_value "$state" PREVIOUS_VERSION_SOURCE)"
    previous_agree="$(_upgrade_record_value "$state" PREVIOUS_ENV_PINS_AGREE)"
    overlay_manifest="$(_upgrade_record_value "$state" OVERLAY_MANIFEST_PATH)"
    overlay_sha="$(_upgrade_record_value "$state" OVERLAY_MANIFEST_SHA256)"
    [ "$previous_captured" = "true" ] \
        || die "Shipped upgrade controller record did not capture the previous release"
    [ "$previous_source" = "running-backend" ] || [ "$previous_source" = "running-ref" ] \
        || die "Shipped upgrade controller previous release was not captured from running state (source=${previous_source:-none})"
    [ "$previous_agree" = "false" ] \
        || die "Shipped upgrade controller did not record the pre-edited env pin disagreement (agree=${previous_agree:-none})"
    [ -n "$overlay_manifest" ] && [ -f "$UPGRADE_RECORD_DIR/$overlay_manifest" ] \
        || die "Shipped upgrade controller overlay manifest is missing"
    [ -n "$overlay_sha" ] || die "Shipped upgrade controller overlay manifest hash is missing"
    [ "$(sha256sum "$UPGRADE_RECORD_DIR/$overlay_manifest" | awk '{ print $1 }')" = "$overlay_sha" ] \
        || die "Shipped upgrade controller overlay manifest hash mismatch"
    _summary_set REHEARSAL_UPGRADE_PREVIOUS_CAPTURED "$previous_captured"
    _summary_set REHEARSAL_UPGRADE_PREVIOUS_SOURCE "$previous_source"
    _summary_set REHEARSAL_UPGRADE_PREVIOUS_ENV_PINS_AGREE "$previous_agree"
    _summary_set REHEARSAL_UPGRADE_OVERLAY_MANIFEST_SHA256 "$overlay_sha"
    [ "$post_revision" = "$REHEARSAL_EXPECTED_HEAD" ] \
        || die "Shipped upgrade controller post-migration revision mismatch: expected ${REHEARSAL_EXPECTED_HEAD}, observed ${post_revision:-none}"
    if [ -n "$pre_revision" ] && [ -n "$pre_forward_revision" ] \
        && [ "$pre_revision" != "$pre_forward_revision" ]; then
        die "Shipped upgrade controller pre-migration revision mismatch: expected ${pre_forward_revision}, observed ${pre_revision}"
    fi
    [ -n "$checkpoint_path" ] && [ -f "$checkpoint_path" ] \
        || die "Shipped upgrade controller checkpoint is missing: ${checkpoint_path:-none}"
    local observed_sha
    observed_sha="$(sha256sum "$checkpoint_path" | awk '{ print $1 }')"
    [ -n "$checkpoint_sha" ] && [ "$observed_sha" = "$checkpoint_sha" ] \
        || die "Shipped upgrade controller checkpoint hash mismatch"
    local relative_checkpoint="$checkpoint_path"
    case "$relative_checkpoint" in
        "$WORK_DIR"/*) relative_checkpoint="${relative_checkpoint#"$WORK_DIR"/}" ;;
    esac
    CHECKPOINT_FILE="$relative_checkpoint"
    _summary_set REHEARSAL_DB_MIGRATE_MODE nukelabctl
    _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE nukelabctl-upgrade
    _summary_set REHEARSAL_UPGRADE_RECORD_DIR "$UPGRADE_RECORD_DIR"
    _summary_set REHEARSAL_UPGRADE_PHASE "$phase"
    _summary_set REHEARSAL_UPGRADE_STATUS "$status"
    _summary_set REHEARSAL_UPGRADE_PRE_REVISION "$pre_revision"
    _summary_set REHEARSAL_UPGRADE_POST_MIGRATE_REVISION "$post_revision"
    _summary_set REHEARSAL_CHECKPOINT_FILE "$relative_checkpoint"
    _summary_set REHEARSAL_CHECKPOINT_SHA256 "$checkpoint_sha"
    _summary_set REHEARSAL_CHECKPOINT_VERIFIED pass
    _summary_set REHEARSAL_CHECKPOINT_TAKEN_EPOCH "$(_now)"
    # Injections whose failed attempt was recovered by the completing
    # resume: recovery is only recorded once the controller record is
    # complete at the candidate head (and, for migration-kill, the
    # fixture counts still match the pre-forward counts exactly once).
    if _has_injection writer-failure; then
        if [ "$(_summary_get REHEARSAL_INJECTION_WRITER_FAILURE_VERIFIER || true)" = "pass" ]; then
            _record_injection writer-failure RECOVERED pass
        else
            _record_injection writer-failure RECOVERED fail
        fi
    fi
    if _has_injection migration-kill; then
        local post_counts=""
        post_counts="$(_psql_file "$FIXTURE_DIR/fixture-counts.sql" | tr '\n' ' ')"
        _summary_set REHEARSAL_MIGRATION_KILL_FIXTURE_COUNTS_AFTER_RESUME "$post_counts"
        if [ "$(_summary_get REHEARSAL_INJECTION_MIGRATION_KILL_VERIFIER || true)" = "pass" ] \
            && [ "$post_counts" = "$pre_counts" ]; then
            _record_injection migration-kill FIXTURE_COUNTS_MATCH pass
            _record_injection migration-kill RECOVERED pass
        else
            _record_injection migration-kill FIXTURE_COUNTS_MATCH fail
            _record_injection migration-kill RECOVERED fail
            die "Migration-kill recovery fixture counts mismatch: pre='${pre_counts}' post='${post_counts}'"
        fi
    fi
    # The controller phases performed each of these gates internally
    # (barrier, checkpoint scratch restore, migrate, readiness, open);
    # its job.log is the evidence and the harness re-verifies fixture,
    # schema, heartbeat and public state below.
    _record_check ingress_stop pass
    _record_check maintenance_persisted pass
    _record_check checkpoint pass
    _record_check checkpoint_verified pass
    _record_check candidate_migration pass
    _record_check cold_maintenance pass
    _record_check maintenance_backend_health pass
    _record_check maintenance_celery_start pass
    _record_check maintenance_worker_heartbeat pass
    _record_check maintenance_local_doctor pass
    _record_check maintenance_local_doctor_strict pass
    _record_check maintenance_private_clear pass
    _record_check maintenance_public_closed pass
    _record_check maintenance_public_verified pass
    _record_check maintenance_frontend_ready pass
    _record_check forward_controller pass
    ok "Shipped upgrade controller completed: ${pre_revision:-unknown} -> ${post_revision}"
}

_resolve_fallback_checkpoint() {
    FALLBACK_CHECKPOINT_PATH=""
    FALLBACK_CHECKPOINT_STAMP=""
    local relative="" stamp=""
    relative="$(_summary_get REHEARSAL_CHECKPOINT_FILE || true)"
    [ -n "$relative" ] || return 1
    local path="$relative"
    case "$path" in
        /*) ;;
        *) path="$WORK_DIR/$relative" ;;
    esac
    [ -f "$path" ] && [ -s "$path" ] || return 1
    local expected_sha=""
    expected_sha="$(_summary_get REHEARSAL_CHECKPOINT_SHA256 || true)"
    if [ -n "$expected_sha" ]; then
        local observed_sha
        observed_sha="$(sha256sum "$path" | awk '{ print $1 }')"
        [ "$observed_sha" = "$expected_sha" ] || return 1
    fi
    stamp="$(_summary_get REHEARSAL_UPGRADE_PRE_REVISION || true)"
    [ -n "$stamp" ] || stamp="$(_summary_get REHEARSAL_PRE_FORWARD_REVISION || true)"
    [ -n "$stamp" ] || stamp="$(_summary_get REHEARSAL_PREVIOUS_HEAD || true)"
    [ -n "$stamp" ] || stamp="$REHEARSAL_PREVIOUS_HEAD"
    [[ "$stamp" =~ ^[a-f0-9]{12}$ ]] || return 1
    FALLBACK_CHECKPOINT_PATH="$path"
    FALLBACK_CHECKPOINT_STAMP="$stamp"
    CHECKPOINT_FILE="$relative"
    return 0
}

_preflight_log_shows_busy() {
    local log="$1"
    [ -f "$log" ] || return 1
    grep -Eqi 'live-work guard (found|blocks)' "$log" \
        || grep -Eqi 'live-work guard.*(server_rows|queued_launches|batch_jobs|recovery_rows|active_servers)' "$log" \
        || grep -Eqi 'live_work=blocked' "$log"
}

# ─── Direct verifier (compose fallback) ────────────────────────────────────

_expected_backend_ref() {
    case "$CURRENT_PHASE" in
        forward) printf 'ghcr.io/nukehub-dev/nukelab-backend:rehearsal-%s-candidate\n' "$PROJECT" ;;
        fallback) printf 'ghcr.io/nukehub-dev/nukelab-backend:rehearsal-%s-previous\n' "$PROJECT" ;;
        *) printf '\n' ;;
    esac
}

_expected_frontend_ref() {
    case "$CURRENT_PHASE" in
        forward) printf 'ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-%s-candidate\n' "$PROJECT" ;;
        fallback) printf 'ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-%s-previous\n' "$PROJECT" ;;
        *) printf '\n' ;;
    esac
}

_expected_backend_id() {
    case "$CURRENT_PHASE" in
        forward) printf '%s\n' "$CANDIDATE_BACKEND_ID" ;;
        fallback) printf '%s\n' "$PREVIOUS_BACKEND_ID" ;;
        *) printf '\n' ;;
    esac
}

_expected_frontend_id() {
    case "$CURRENT_PHASE" in
        forward) printf '%s\n' "$CANDIDATE_FRONTEND_ID" ;;
        fallback) printf '%s\n' "$PREVIOUS_FRONTEND_ID" ;;
        *) printf '\n' ;;
    esac
}

_verify_direct() {
    local expected_version="$1"
    local allow_maintenance="${2:-false}"
    local failures=0
    local -a required=(
        "${PROJECT}-postgres"
        "${PROJECT}-redis"
        "${PROJECT}-backend"
        "${PROJECT}-celery-worker"
        "${PROJECT}-celery-beat"
        "${PROJECT}-frontend"
        "${PROJECT}-traefik"
    )
    if [ "$PGBOUNCER_ENABLED" = "true" ]; then
        required+=("${PROJECT}-pgbouncer")
    fi

    local name
    for name in "${required[@]}"; do
        if _container_running "$name"; then
            printf '[PASS] %s is running\n' "$name"
        else
            printf '[FAIL] %s is not running\n' "$name"
            failures=$((failures + 1))
        fi
    done

    local probe
    if probe="$(_probe_with_retries "$expected_version" "$allow_maintenance")"; then
        printf '[PASS] public health/version: %s\n' "$probe"
    else
        printf '[FAIL] public health/version: %s\n' "$probe"
        failures=$((failures + 1))
    fi

    local backend_ref backend_id expected_backend expected_frontend observed observed_id
    backend_ref="$("$ENGINE" inspect "$PROJECT-backend" --format '{{.Config.Image}}' 2> /dev/null || true)"
    backend_id="$("$ENGINE" inspect "$PROJECT-backend" --format '{{.Image}}' 2> /dev/null || true)"
    expected_backend="$(_expected_backend_ref)"
    expected_frontend="$(_expected_frontend_ref)"
    if [ -n "$expected_backend" ] && [ "$backend_ref" = "$expected_backend" ]; then
        printf '[PASS] backend image: %s (%s)\n' "$backend_ref" "$backend_id"
    elif [ -n "$expected_backend" ] && [ "$backend_id" = "$(_expected_backend_id)" ]; then
        printf '[PASS] backend image id: %s\n' "$backend_id"
    elif [ -n "$expected_backend" ]; then
        printf '[FAIL] backend image: expected=%s observed=%s\n' "$expected_backend" "${backend_ref:-none}"
        failures=$((failures + 1))
    fi
    local service
    for service in celery-worker celery-beat; do
        observed="$("$ENGINE" inspect "${PROJECT}-${service}" --format '{{.Config.Image}}' 2> /dev/null || true)"
        observed_id="$("$ENGINE" inspect "${PROJECT}-${service}" --format '{{.Image}}' 2> /dev/null || true)"
        if [ -n "$backend_ref" ] && [ "$observed" = "$backend_ref" ] \
            && [ -n "$backend_id" ] && [ "$observed_id" = "$backend_id" ]; then
            printf '[PASS] %s uses the backend image\n' "$service"
        else
            printf '[FAIL] %s image differs from backend\n' "$service"
            failures=$((failures + 1))
        fi
    done
    if [ -n "$expected_frontend" ]; then
        observed="$("$ENGINE" inspect "$PROJECT-frontend" --format '{{.Config.Image}}' 2> /dev/null || true)"
        observed_id="$("$ENGINE" inspect "$PROJECT-frontend" --format '{{.Image}}' 2> /dev/null || true)"
        if [ "$observed" = "$expected_frontend" ] \
            || [ "$observed_id" = "$(_expected_frontend_id)" ]; then
            printf '[PASS] frontend image: %s (%s)\n' "$observed" "$observed_id"
        else
            printf '[FAIL] frontend image: expected=%s observed=%s\n' "$expected_frontend" "${observed:-none}"
            failures=$((failures + 1))
        fi
    fi

    local revision expected_revision
    revision="$(_db_revision)"
    expected_revision="$(_expected_live_revision)"
    if [ "$revision" = "$expected_revision" ]; then
        printf '[PASS] schema revision: %s\n' "$revision"
    else
        printf '[FAIL] schema revision: expected=%s observed=%s\n' "$expected_revision" "$revision"
        failures=$((failures + 1))
    fi

    local worker_state
    if _worker_heartbeat_fresh; then
        printf '[PASS] fresh worker heartbeat\n'
    else
        worker_state=$?
        if [ "$worker_state" = "2" ]; then
            printf '[WARN] worker_heartbeats table is not installed\n'
        else
            printf '[FAIL] no fresh worker heartbeat\n'
            failures=$((failures + 1))
        fi
    fi

    local recovery
    recovery="$(_recovery_rows)"
    if [ "${recovery:-1}" = "0" ]; then
        printf '[PASS] no unresolved recovery rows\n'
    else
        printf '[FAIL] unresolved recovery rows: %s\n' "$recovery"
        failures=$((failures + 1))
    fi

    if [ "$failures" -gt 0 ]; then
        printf '[FAIL] direct verification: %s required check(s) failed\n' "$failures"
        return 1
    fi
    printf '[PASS] direct verification passed\n'
    return 0
}

_run_doctor() {
    local expected_version="$1"
    local phase="$2"
    local allow_maintenance="${3:-false}"
    local log="$EVIDENCE_DIR/doctor-${phase}.log"
    local direct_log="$EVIDENCE_DIR/doctor-${phase}-direct.log"
    local ctl_required=false ctl_ok=true
    local allow_supported=false strict=false
    _is_true "$REHEARSAL_STRICT" && strict=true

    if _ctl_allow_maintenance_supported; then
        allow_supported=true
    fi

    if _ctl_enabled; then
        ctl_required=true
        local -a args=(doctor --post-upgrade --expected-version "$expected_version")
        if [ "$allow_maintenance" = "true" ]; then
            args+=(--allow-maintenance)
        fi
        if [ "$allow_maintenance" = "true" ] && ! $allow_supported; then
            ctl_ok=false
            _summary_set "REHEARSAL_DOCTOR_${phase^^}_MODE" nukelabctl-maintenance-unsupported
            warn "doctor --allow-maintenance is not available"
        elif _run_logged "$log" _run_ctl "${args[@]}"; then
            ctl_ok=true
            _summary_set "REHEARSAL_DOCTOR_${phase^^}_MODE" nukelabctl
        else
            ctl_ok=false
            _summary_set "REHEARSAL_DOCTOR_${phase^^}_MODE" nukelabctl-failed
            warn "nukelabctl doctor failed for ${phase}"
        fi
    elif $strict; then
        ctl_required=true
        ctl_ok=false
        _summary_set "REHEARSAL_DOCTOR_${phase^^}_MODE" nukelabctl-unavailable
        warn "Strict rehearsal requires the shipped doctor path"
    else
        _summary_set "REHEARSAL_DOCTOR_${phase^^}_MODE" compose-fallback
    fi

    local direct_ok=false
    if _run_logged "$direct_log" _verify_direct "$expected_version" "$allow_maintenance"; then
        direct_ok=true
        _summary_set "REHEARSAL_DOCTOR_${phase^^}_DIRECT_MODE" compose-supplemental-pass
    else
        _summary_set "REHEARSAL_DOCTOR_${phase^^}_DIRECT_MODE" compose-supplemental-fail
    fi

    if $strict; then
        # The shipped result is authoritative. The direct-compose verifier is
        # supplemental evidence only and never substitutes for it.
        if $direct_ok; then
            printf '[PASS] supplemental direct verification for %s\n' "$phase"
        else
            warn "Supplemental direct verification failed for ${phase}; the shipped result remains authoritative"
        fi
        if $ctl_ok; then
            return 0
        fi
        return 1
    fi

    if $ctl_required; then
        if $ctl_ok && $direct_ok; then
            return 0
        fi
        return 1
    fi
    if $direct_ok; then
        return 0
    fi
    return 1
}

_run_logged() {
    local log="$1"
    shift
    local rc=0
    if "$@" 2>&1 | tee -a "$log"; then
        rc=0
    else
        rc="${PIPESTATUS[0]}"
    fi
    return "$rc"
}

# ─── Failure injections ────────────────────────────────────────────────────

_injections() {
    local injection
    local -a result=()
    IFS=',' read -ra result <<< "$REHEARSAL_INJECT"
    for injection in "${result[@]}"; do
        injection="${injection//[[:space:]]/}"
        [ -n "$injection" ] || continue
        # Persisted maintenance, private clearing and public recovery are
        # required forward-phase scenarios, not optional injections.
        [ "$injection" = "maintenance" ] && continue
        printf '%s\n' "$injection"
    done
}

_has_injection() {
    local wanted="$1"
    local injection
    for injection in $(_injections); do
        if [ "$injection" = "$wanted" ]; then
            return 0
        fi
    done
    return 1
}

_ensure_settings_keys() {
    mkdir -p "$SETTINGS_KEYS_DIR"
    chmod 700 "$SETTINGS_KEYS_DIR"
    local private="$SETTINGS_KEYS_DIR/user-auth-private.pem"
    local public="$SETTINGS_KEYS_DIR/user-auth-public.pem"
    if [ -f "$private" ] && [ -f "$public" ]; then
        chmod 600 "$private"
        chmod 644 "$public"
        return 0
    fi
    rm -f "$private" "$public"
    timeout 60 "$ENGINE" run --rm --network none \
        --user "$(id -u):$(id -g)" \
        -v "${SETTINGS_KEYS_DIR}:/keys" \
        --entrypoint python "$PREVIOUS_BACKEND_ID" -c '
import os
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

key = Ed25519PrivateKey.generate()
private_path = "/keys/user-auth-private.pem"
public_path = "/keys/user-auth-public.pem"
with open(private_path, "wb") as handle:
    handle.write(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ))
os.chmod(private_path, 0o600)
with open(public_path, "wb") as handle:
    handle.write(key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ))
os.chmod(public_path, 0o644)
' > /dev/null 2>&1 || die "Could not generate temporary production settings keys"
    [ -f "$private" ] && [ -f "$public" ] || die "Temporary production settings keys are missing"
    chmod 600 "$private"
    chmod 644 "$public"
}

_worker_import() {
    local image="$1"
    local log="$2"
    local mode="${3:-positive}"
    local -a args=(
        --env APP_ENV=production
        --env DEV_MODE=false
        --env PYTHONDONTWRITEBYTECODE=1
        --env "JWT_SECRET=rehearsal-jwt-secret-0123456789abcdef"
        --env DATABASE_HOST=postgres
        --env DATABASE_PORT=5432
        --env DATABASE_USER=nukelab
        --env DATABASE_PASSWORD=rehearsal-db-password-not-a-secret
        --env DATABASE_NAME=nukelab
        --env DATABASE_URL=
        --env PGBOUNCER_ENABLED=false
        --env REDIS_URL=redis://redis:6379/0
        --env CORS_ORIGINS=http://127.0.0.1:18080
        --env USER_AUTH_SECRETS_DIR=/run/user-secrets
        --env USER_AUTH_PRIVATE_KEY_PATH=/run/user-secrets/user-auth-private.pem
        --env USER_AUTH_PUBLIC_KEY_PATH=/run/user-secrets/user-auth-public.pem
        --env OTEL_TRACES_ENABLED=false
        --env SENTRY_DSN=
    )
    if [ "$mode" != "missing-session" ]; then
        args+=(--env "SESSION_SECRET=rehearsal-session-secret-0123456789abcdef")
    fi
    timeout 120 "$ENGINE" run --rm --network none \
        --user "$(id -u):$(id -g)" \
        -v "${SETTINGS_KEYS_DIR}:/run/user-secrets:ro" \
        "${args[@]}" \
        --entrypoint python "$image" -c 'import app.worker' >> "$log" 2>&1
}

_check_production_settings_contract() {
    say "Checking the production settings contract for both images"
    _ensure_settings_keys
    local log="$EVIDENCE_DIR/settings-contract.log"
    : > "$log"
    local failures=0

    if _worker_import "$PREVIOUS_BACKEND_ID" "$log" positive; then
        _summary_set REHEARSAL_SETTINGS_PREVIOUS pass
        printf '[PASS] previous image imports app.worker with production settings\n' | tee -a "$log"
    else
        _summary_set REHEARSAL_SETTINGS_PREVIOUS fail
        printf '[FAIL] previous image rejected production settings\n' | tee -a "$log"
        failures=$((failures + 1))
    fi
    if _worker_import "$CANDIDATE_BACKEND_ID" "$log" positive; then
        _summary_set REHEARSAL_SETTINGS_CANDIDATE pass
        printf '[PASS] candidate image imports app.worker with production settings\n' | tee -a "$log"
    else
        _summary_set REHEARSAL_SETTINGS_CANDIDATE fail
        printf '[FAIL] candidate image rejected production settings\n' | tee -a "$log"
        failures=$((failures + 1))
    fi

    local negative_log="$WORK_DIR/.settings-negative.$$"
    local negative_rc=0
    if _worker_import "$CANDIDATE_BACKEND_ID" "$negative_log" missing-session; then
        negative_rc=0
    else
        negative_rc=$?
    fi
    if [ "$negative_rc" -ne 0 ] \
        && grep -q 'SESSION_SECRET is using a default/dev value' "$negative_log"; then
        _summary_set REHEARSAL_SETTINGS_MISSING_SESSION pass
        printf '[PASS] candidate fails production validation without SESSION_SECRET\n' >> "$log"
    else
        _summary_set REHEARSAL_SETTINGS_MISSING_SESSION fail
        printf '[FAIL] candidate did not fail as expected without SESSION_SECRET (rc=%s)\n' "$negative_rc" >> "$log"
        failures=$((failures + 1))
    fi
    rm -f "$negative_log"

    if [ "$failures" -eq 0 ]; then
        _record_check settings_contract pass
        ok "Production settings contract passed for previous and candidate"
    else
        _record_check settings_contract fail
        die "Production settings contract failed (${failures} check(s))"
    fi
}

_inject_failed_startup() {
    _has_injection failed-startup || return 0
    say "Injection: failed-startup (bad candidate settings)"
    local log="$EVIDENCE_DIR/injection-failed-startup.log"
    local raw="$WORK_DIR/.failed-startup.$$"
    local rc=0
    if timeout 60 "$ENGINE" run --rm --network none \
        --env-file "$ENV_FILE" \
        --env JWT_SECRET=change-me \
        --entrypoint python \
        "$PINNED_CANDIDATE_BACKEND" -c 'import app.main' > "$raw" 2>&1; then
        rc=0
    else
        rc=$?
    fi
    rm -f "$raw"
    if [ "$rc" -eq 0 ]; then
        _record_injection failed-startup BOUNDED fail
        _record_injection failed-startup VERIFIER fail
        printf '[FAIL] bad candidate settings unexpectedly started\n' > "$log"
        warn "Bad candidate settings unexpectedly started"
    else
        _record_injection failed-startup BOUNDED pass
        _record_injection failed-startup VERIFIER pass
        printf '[PASS] bad candidate settings failed within the 60s bound (exit %s)\n' "$rc" > "$log"
        ok "Bad candidate settings failed within the 60s bound (exit ${rc})"
    fi
    if _container_running "$PROJECT-backend"; then
        _record_injection failed-startup RECOVERED pass
    else
        _record_injection failed-startup RECOVERED fail
    fi
}

_inject_interrupted() {
    _has_injection interrupted || return 0
    say "Injection: interrupted (terminate a waiting readiness check, then retry)"
    local log="$EVIDENCE_DIR/injection-interrupted.log"
    local probe_attempted pid rc=0 terminated=fail deadline
    probe_attempted=$(mktemp "$EVIDENCE_DIR/interrupted-probe.XXXXXX")
    (
        # Keep this waiter pending until it receives TERM, even if the live
        # ingress is already healthy. The retry below uses the real HTTP probe.
        _unready_probe() {
            printf 'pending\n' > "$probe_attempted"
            return 1
        }
        REHEARSAL_PROBE_DELAY_SECONDS=1
        _wait_public "$REHEARSAL_CANDIDATE_VERSION" 10 _unready_probe
    ) > "$log" 2>&1 &
    pid=$!
    deadline=$((SECONDS + 5))
    while [ ! -s "$probe_attempted" ] && [ "$SECONDS" -lt "$deadline" ] && kill -0 "$pid" 2> /dev/null; do
        sleep 0.1
    done
    if [ -s "$probe_attempted" ] && kill -TERM "$pid" 2> /dev/null; then
        wait "$pid" 2> /dev/null || rc=$?
        if [ "$rc" -eq 143 ]; then
            terminated=pass
        fi
    else
        kill -TERM "$pid" 2> /dev/null || true
        wait "$pid" 2> /dev/null || rc=$?
    fi
    rm -f "$probe_attempted"
    _record_injection interrupted BOUNDED "$terminated"
    _record_injection interrupted EXIT_STATUS "$rc"
    if [ "$terminated" = "pass" ]; then
        ok "Terminated pending readiness waiter (exit ${rc})"
    else
        warn "Did not terminate a pending readiness waiter (exit ${rc})"
    fi

    if _wait_public "$REHEARSAL_CANDIDATE_VERSION" "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" >> "$log" 2>&1; then
        _record_injection interrupted RECOVERED pass
        _record_injection interrupted VERIFIER "$terminated"
        ok "Readiness waiter retry succeeded"
    else
        _record_injection interrupted RECOVERED fail
        _record_injection interrupted VERIFIER fail
        warn "Readiness waiter retry failed"
    fi
}

_inject_transient_ingress() {
    _has_injection transient-ingress || return 0
    say "Injection: transient-ingress (first ingress connection fails/resets)"
    local log="$EVIDENCE_DIR/injection-transient-ingress.log"
    _compose stop -t 10 traefik > /dev/null 2>&1 || true
    if _probe_health_version "$REHEARSAL_CANDIDATE_VERSION" false > /dev/null 2>&1; then
        _record_injection transient-ingress FIRST_PROBE fail
        warn "Ingress unexpectedly answered while Traefik was stopped"
    else
        _record_injection transient-ingress FIRST_PROBE pass
        ok "First ingress probe failed as expected while Traefik restarted"
    fi
    (
        sleep "$REHEARSAL_PROBE_DELAY_SECONDS"
        _start_traefik
    ) > /dev/null 2>&1 &
    local bg=$!
    local deadline=$((SECONDS + 20))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if _container_running "$PROJECT-traefik"; then
            break
        fi
        sleep 1
    done
    local rc=0
    if _run_logged "$log" _run_doctor "$REHEARSAL_CANDIDATE_VERSION" transient false; then
        rc=0
    else
        rc=1
    fi
    wait "$bg" 2> /dev/null || true
    if [ "$rc" -eq 0 ]; then
        _record_injection transient-ingress VERIFIER pass
        ok "Verifier survived the transient ingress failure"
    else
        _record_injection transient-ingress VERIFIER fail
        warn "Verifier failed during the transient ingress injection"
    fi
    _record_injection transient-ingress BOUNDED pass
    if _wait_public "$REHEARSAL_CANDIDATE_VERSION" 60 > /dev/null 2>&1; then
        _record_injection transient-ingress RECOVERED pass
    else
        _record_injection transient-ingress RECOVERED fail
    fi
}

_inject_missing_home() {
    _has_injection missing-home || return 0
    say "Injection: missing-home (verifier with HOME unset)"
    local log="$EVIDENCE_DIR/injection-missing-home.log"
    local rc=0 bounded=pass
    if ! _ctl_isolation_supported; then
        _record_injection missing-home VERIFIER skipped
        _record_injection missing-home BOUNDED pass
        warn "Shared doctor isolation overrides are unavailable; missing-HOME probe recorded as skipped"
        if _verify_direct "$REHEARSAL_CANDIDATE_VERSION" false >> "$log" 2>&1; then
            _record_injection missing-home RECOVERED pass
        else
            _record_injection missing-home RECOVERED fail
        fi
        return 0
    fi
    if (
        unset HOME
        _run_ctl_bounded "${REHEARSAL_PUBLIC_TIMEOUT_SECONDS}" \
            doctor --post-upgrade --expected-version "$REHEARSAL_CANDIDATE_VERSION"
    ) > "$log" 2>&1; then
        rc=0
    else
        rc=$?
        if [ "$rc" -eq 124 ]; then
            bounded=fail
        fi
    fi
    _record_injection missing-home BOUNDED "$bounded"
    if [ "$rc" -eq 0 ]; then
        _record_injection missing-home VERIFIER pass
        ok "Verifier passed with HOME unset"
    else
        _record_injection missing-home VERIFIER fail
        warn "Verifier failed with HOME unset (exit ${rc})"
    fi
    if _wait_public "$REHEARSAL_CANDIDATE_VERSION" 60 > /dev/null 2>&1; then
        _record_injection missing-home RECOVERED pass
    else
        _record_injection missing-home RECOVERED fail
    fi
}

# ─── Phases ────────────────────────────────────────────────────────────────

_prepare_dry_run() {
    _write_env_file
    _write_overlays
    if [ -n "${COMPOSE:-}" ]; then
        _resolve_compose
    fi
    if [ "$REHEARSAL_WORKER_SESSION_COMPAT" != "false" ]; then
        _write_worker_compat_overlay
        COMPAT_ACTIVE=true
        _summary_set REHEARSAL_WORKER_SESSION_COMPAT dry-run
        _record_check worker_session_config pass
    fi
    _record_check prepare pass
    _record_check isolation dry-run
    _summary_set REHEARSAL_STATUS prepared
    _summary_set REHEARSAL_DRY_RUN true
    _write_summary_json
    ok "Dry-run preparation wrote ${BASE_OVERLAY} and ${SUMMARY_ENV}"
}

cmd_prepare() {
    MUTATING=true
    _resolve_identity
    _prepare_workdir
    _init_summary
    _validate_inputs prepare
    _resolve_pgbouncer
    _record_capabilities

    if _is_true "$REHEARSAL_DRY_RUN"; then
        _summary_set REHEARSAL_SHIPPED_PATH dry-run
        _prepare_dry_run
        return 0
    fi

    _require_strict_shipped_path
    local started
    started="$(_now)"
    _require_engine
    _init_summary
    _validate_inputs prepare
    _write_env_file
    _write_overlays
    _check_isolation
    _resolve_previous_images
    _write_images_overlay previous
    _ensure_fixture_volume
    _prepare_auth_keys
    _configure_worker_session_compat
    _compose config --quiet
    _verify_rendered_overlay
    _require_worker_session_secret

    say "Preparing the primary fixture at previous schema head ${REHEARSAL_PREVIOUS_HEAD}"
    _start_infra
    if _is_true "$REHEARSAL_FRESH_INSTALL"; then
        if [ "$REHEARSAL_PREVIOUS_HEAD" != "$REHEARSAL_EXPECTED_HEAD" ]; then
            die "REHEARSAL_FRESH_INSTALL=true cannot seed a candidate-head schema for the previous stack when heads differ (${REHEARSAL_PREVIOUS_HEAD} -> ${REHEARSAL_EXPECTED_HEAD}); use the default head-upgrade prepare for a schema-changing rehearsal"
        fi
        _resolve_candidate_images
        _require_candidate_head "$PINNED_CANDIDATE_BACKEND"
        _alembic_upgrade head
        _require_revision "$REHEARSAL_EXPECTED_HEAD" INITIAL
        _summary_set REHEARSAL_MODE fresh-install
    else
        _resolve_previous_images
        _require_image_head "$PINNED_PREVIOUS_BACKEND" previous "$REHEARSAL_PREVIOUS_HEAD"
        _alembic_upgrade head
        _require_revision "$REHEARSAL_PREVIOUS_HEAD" INITIAL
        if [ "$REHEARSAL_PREVIOUS_HEAD" = "$REHEARSAL_EXPECTED_HEAD" ]; then
            _summary_set REHEARSAL_MODE head-upgrade
        else
            _summary_set REHEARSAL_MODE schema-upgrade
        fi
        _run_older_schema_check
    fi
    _seed_fixture
    _record_check initial_schema pass
    _record_check fixture_seed pass

    say "Starting the previous stack for the outage baseline"
    _switch_image_tag previous
    _start_stack
    local -a required=(
        "${PROJECT}-postgres"
        "${PROJECT}-redis"
        "${PROJECT}-backend"
        "${PROJECT}-celery-worker"
        "${PROJECT}-celery-beat"
        "${PROJECT}-frontend"
        "${PROJECT}-traefik"
    )
    _wait_running 180 "${required[@]}" || die "Previous stack did not start"
    _wait_public "$REHEARSAL_PREVIOUS_VERSION" "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
        || die "Previous stack did not answer public health/version checks"
    _write_fixture_file
    _record_check previous_stack pass
    _record_check isolation pass
    _record_check fixture_volume pass

    _summary_set REHEARSAL_FIRST_VERIFIED_EPOCH "$(_summary_get REHEARSAL_FIRST_VERIFIED_EPOCH || true)"
    _summary_set REHEARSAL_PREPARE_SECONDS "$(_elapsed "$started" "$(_now)")"
    _record_check prepare pass
    _summary_set REHEARSAL_STATUS prepared
    _write_summary_json
    ok "Rehearsal prepared at ${WORK_DIR}"
}

_forward_prepare_images() {
    _resolve_previous_images
    _resolve_candidate_images
    _write_images_overlay candidate
    _configure_worker_session_compat
    _compose config --quiet
    _verify_rendered_overlay
    _require_worker_session_secret
    local recorded_previous_head=""
    recorded_previous_head="$(_summary_get REHEARSAL_PREVIOUS_HEAD || true)"
    _require_image_head "$PINNED_PREVIOUS_BACKEND" previous "${recorded_previous_head:-$REHEARSAL_PREVIOUS_HEAD}"
    _require_candidate_head "$PINNED_CANDIDATE_BACKEND"
    local previous_app candidate_app
    previous_app="$(_image_app_version "$PREVIOUS_BACKEND_ID")"
    candidate_app="$(_image_app_version "$CANDIDATE_BACKEND_ID")"
    [ -n "$previous_app" ] || warn "Previous backend image has no APP_VERSION label"
    [ -n "$candidate_app" ] || warn "Candidate backend image has no APP_VERSION label"
    if [ -n "$candidate_app" ] && [ "$candidate_app" != "$REHEARSAL_CANDIDATE_VERSION" ]; then
        warn "Candidate image APP_VERSION=${candidate_app} differs from REHEARSAL_CANDIDATE_VERSION=${REHEARSAL_CANDIDATE_VERSION}"
    fi
    _record_check candidate_images pass
    _summary_set REHEARSAL_UPDATE_MODE local-image-preparation
    _summary_set REHEARSAL_UPDATE_PULLED false
    ok "Candidate images are locally retagged; network pull is replaced by recorded image preparation"
}

_capture_checkpoint() {
    local stamp
    stamp="$(date -u +%Y%m%dT%H%M%SZ)"
    CHECKPOINT_FILE="checkpoint-${stamp}.dump"
    local path="$WORK_DIR/$CHECKPOINT_FILE"
    if _is_true "${REHEARSAL_INJECT_CHECKPOINT_FAILURE:-false}"; then
        _record_check checkpoint fail
        die "Injected checkpoint failure before candidate writer"
    fi
    _compose exec -T postgres pg_dump -U "$DB_USER" -d "$DB_NAME" --no-owner --no-privileges \
        > "$path" || die "pg_dump checkpoint failed; refusing to start a candidate writer"
    [ -s "$path" ] || die "pg_dump checkpoint is empty; refusing to start a candidate writer"

    # The shipped nukelabctl restore path expects plain SQL. Prove the dump is
    # readable by loading it into a throwaway database in the same isolated
    # PostgreSQL container, then remove that database.
    local verify_db="nukelab_checkpoint_verify_$$"
    if ! _compose exec -T postgres psql -U "$DB_USER" -d postgres \
        -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS ${verify_db}" > /dev/null 2>&1 \
        || ! _compose exec -T postgres psql -U "$DB_USER" -d postgres \
            -v ON_ERROR_STOP=1 -c "CREATE DATABASE ${verify_db}" > /dev/null 2>&1; then
        rm -f "$path"
        _record_check checkpoint_verified fail
        die "Checkpoint verification database could not be created; refusing to start a candidate writer"
    fi
    if ! _compose exec -T postgres psql -U "$DB_USER" -d "$verify_db" \
        -v ON_ERROR_STOP=1 -q -f - < "$path" > /dev/null 2>&1; then
        _compose exec -T postgres psql -U "$DB_USER" -d postgres \
            -c "DROP DATABASE IF EXISTS ${verify_db}" > /dev/null 2>&1 || true
        rm -f "$path"
        _record_check checkpoint_verified fail
        die "Checkpoint archive is not readable; refusing to start a candidate writer"
    fi
    _compose exec -T postgres psql -U "$DB_USER" -d postgres \
        -c "DROP DATABASE IF EXISTS ${verify_db}" > /dev/null 2>&1 || true

    local hash
    hash="$(sha256sum "$path" | awk '{ print $1 }')"
    _summary_set REHEARSAL_CHECKPOINT_FILE "$CHECKPOINT_FILE"
    _summary_set REHEARSAL_CHECKPOINT_SHA256 "$hash"
    _summary_set REHEARSAL_CHECKPOINT_VERIFIED pass
    _record_check checkpoint pass
    _record_check checkpoint_verified pass
    ok "Checkpoint verified: ${CHECKPOINT_FILE} (sha256 ${hash})"
}

cmd_forward() {
    MUTATING=true
    _resolve_identity
    _prepare_workdir
    _require_summary
    _validate_inputs forward
    _resolve_pgbouncer
    _record_capabilities
    _require_engine
    _require_strict_shipped_path
    _write_env_file
    _write_overlays

    local status
    status="$(_summary_get REHEARSAL_STATUS)"
    case "$status" in
        prepared) ;;
        failed)
            if [ "$(_summary_get REHEARSAL_CHECK_PREPARE || true)" = "pass" ] \
                && [ "$(_summary_get REHEARSAL_CHECK_FORWARD || true)" != "pass" ]; then
                warn "Retrying forward after a failed attempt"
                _summary_set REHEARSAL_STATUS prepared
            else
                die "Forward cannot resume from the recorded failed state"
            fi
            ;;
        forwarded)
            warn "Forward phase already recorded; refusing a second migration"
            return 0
            ;;
        *) die "Forward requires a prepared rehearsal; current status is ${status}" ;;
    esac

    local started
    started="$(_now)"
    CURRENT_PHASE=forward

    if _ctl_enabled; then
        say "Forward: capturing previous release identity and overlay snapshot"
        _resolve_previous_images
        _env_set NUKELAB_VERSION "$REHEARSAL_CANDIDATE_VERSION"
        _env_set NUKELAB_IMAGE_TAG "rehearsal-${PROJECT}-candidate"
        if [ ! -f "$UPGRADE_RECORD_DIR/state.env" ]; then
            _run_logged "$EVIDENCE_DIR/upgrade-prepare.log" _run_upgrade_prepare \
                || die "Shipped upgrade controller --prepare failed; see ${EVIDENCE_DIR}/upgrade-prepare.log"
        fi
        local capture_state capture_previous capture_source capture_agree capture_env_pin
        local capture_snapshot capture_config capture_app_version capture_backend_ref
        capture_state="$(_upgrade_record_state)"
        [ -f "$capture_state" ] || die "Shipped upgrade controller --prepare left no record at ${capture_state}"
        capture_previous="$(_upgrade_record_value "$capture_state" PREVIOUS_RELEASE)"
        capture_source="$(_upgrade_record_value "$capture_state" PREVIOUS_VERSION_SOURCE)"
        capture_agree="$(_upgrade_record_value "$capture_state" PREVIOUS_ENV_PINS_AGREE)"
        capture_env_pin="$(_upgrade_record_value "$capture_state" PREVIOUS_ENV_PIN_VERSION)"
        capture_snapshot="$(_upgrade_record_value "$capture_state" OVERLAY_MANIFEST_PATH)"
        capture_config="$(_upgrade_record_value "$capture_state" CONFIG_MANIFEST_PATH)"
        capture_app_version="$(_upgrade_record_value "$capture_state" PREVIOUS_BACKEND_APP_VERSION)"
        capture_backend_ref="$(_upgrade_record_value "$capture_state" PREV_BACKEND_REF)"
        [ "$capture_previous" = "$REHEARSAL_PREVIOUS_VERSION" ] \
            || die "Previous capture did not use the running release: expected ${REHEARSAL_PREVIOUS_VERSION}, observed ${capture_previous:-none}"
        case "$capture_source" in
            running-backend | running-ref) ;;
            *) die "Previous capture did not use running state (source=${capture_source:-none})" ;;
        esac
        [ "$capture_agree" = "false" ] \
            || die "Pre-edited env pin disagreement was not recorded (agree=${capture_agree:-none})"
        [ "$capture_env_pin" = "$REHEARSAL_CANDIDATE_VERSION" ] \
            || die "Previous capture did not record the pre-edited env pin"
        [ "$capture_app_version" = "$REHEARSAL_PREVIOUS_VERSION" ] \
            || die "Previous capture did not record the running APP_VERSION (${capture_app_version:-none})"
        [ -n "$capture_snapshot" ] && [ -f "$UPGRADE_RECORD_DIR/$capture_snapshot" ] \
            || die "Previous capture did not write an overlay manifest"
        [ -n "$capture_config" ] && [ -f "$UPGRADE_RECORD_DIR/$capture_config" ] \
            || die "Previous capture did not write a config manifest"
        grep -R -F -q -- "$PREVIOUS_BACKEND_DIGEST_REF" "$UPGRADE_RECORD_DIR/overlays" \
            || die "Previous overlay snapshot does not contain the running previous backend ref"
        grep -R -F -q -- "$PREVIOUS_FRONTEND_DIGEST_REF" "$UPGRADE_RECORD_DIR/overlays" \
            || die "Previous overlay snapshot does not contain the running previous frontend ref"
        _assert_upgrade_record_no_secrets
        _summary_set REHEARSAL_UPGRADE_PREVIOUS_CAPTURED true
        _summary_set REHEARSAL_UPGRADE_PREVIOUS_SOURCE "$capture_source"
        _summary_set REHEARSAL_UPGRADE_PREVIOUS_ENV_PINS_AGREE "$capture_agree"
        _summary_set REHEARSAL_UPGRADE_PREVIOUS_ENV_PIN "$capture_env_pin"
        _summary_set REHEARSAL_UPGRADE_PREVIOUS_BACKEND_REF "$capture_backend_ref"
        _record_check previous_release_capture pass

        say "Forward: dry-run names the previous digest overlay before candidate staging"
        local old_overlay_log="$EVIDENCE_DIR/upgrade-dry-run-old-overlay.log"
        local old_overlay_rc=0
        _run_logged "$old_overlay_log" _run_upgrade_dry_run || old_overlay_rc=$?
        [ "$old_overlay_rc" -ne 0 ] \
            || die "upgrade --dry-run unexpectedly passed while the site overlay still pinned the previous release"
        grep -Fq -- "$SITE_OVERLAY" "$old_overlay_log" \
            || die "upgrade --dry-run did not name the offending site overlay ${SITE_OVERLAY}"
        grep -Fq -- "$PREVIOUS_BACKEND_DIGEST_REF" "$old_overlay_log" \
            || die "upgrade --dry-run did not show the effective previous backend ref"
        _summary_set REHEARSAL_UPGRADE_DRY_RUN_OLD_OVERLAY pass
        _record_check dry_run_offending_overlay pass
    fi

    say "Forward: candidate preflight"
    _forward_prepare_images
    if _ctl_enabled; then
        if grep -R -F -q -- "$CANDIDATE_BACKEND_DIGEST_REF" "$UPGRADE_RECORD_DIR/overlays"; then
            die "Previous overlay snapshot was overwritten with the candidate digest"
        fi
        _assert_upgrade_record_no_secrets
        _record_check overlay_snapshot_preserved pass
    fi
    _check_production_settings_contract
    _inject_failed_startup

    local live_rows
    live_rows="$(_live_work_rows || true)"
    _summary_set REHEARSAL_DIAGNOSTIC_LIVE_WORK_ROWS_BEFORE "${live_rows:-unknown}"

    if _ctl_enabled; then
        say "Forward: shipped pre-upgrade against busy fixtures"
        local busy_log="$EVIDENCE_DIR/doctor-pre-upgrade-busy.log"
        local busy_rc=0
        _run_logged "$busy_log" _run_ctl_bounded "${REHEARSAL_PUBLIC_TIMEOUT_SECONDS}" \
            doctor --pre-upgrade --expected-version "$REHEARSAL_CANDIDATE_VERSION" \
            || busy_rc=$?
        if [ "$busy_rc" -eq 0 ]; then
            _record_check live_work_guard_block fail
            die "doctor --pre-upgrade unexpectedly passed with seeded live work"
        fi
        if _preflight_log_shows_busy "$busy_log"; then
            _record_check live_work_guard_block pass
            ok "Shipped preflight blocked the cutover because of the busy fixture"
        else
            _record_check live_work_guard_block fail
            if _is_true "$REHEARSAL_STRICT"; then
                die "doctor --pre-upgrade failed for a reason other than the busy fixture; see ${busy_log}"
            fi
            warn "doctor --pre-upgrade failed without the expected live-work marker; see ${busy_log}"
        fi
    else
        if _is_true "$REHEARSAL_STRICT"; then
            _record_check live_work_guard_block fail
            die "Strict rehearsal requires the shipped doctor --pre-upgrade busy-fixture guard"
        fi
        _record_check live_work_guard_block skipped
        if [ "${live_rows:-0}" -gt 0 ]; then
            ok "Diagnostic internal live-work rows before drain: ${live_rows}"
        else
            warn "Diagnostic internal live-work rows did not see the seeded work"
        fi
    fi
    _drain_fixture_work
    live_rows="$(_live_work_rows || true)"
    _summary_set REHEARSAL_DIAGNOSTIC_LIVE_WORK_ROWS_AFTER "${live_rows:-unknown}"
    if [ "${live_rows:-1}" -eq 0 ]; then
        ok "Diagnostic internal live-work rows after drain: 0"
    else
        die "Fixture work was not drained (internal rows: ${live_rows:-unknown})"
    fi

    if _ctl_enabled; then
        say "Forward: dry-run with the candidate digest overlay"
        local candidate_dry_log="$EVIDENCE_DIR/upgrade-dry-run-candidate.log"
        if ! _run_logged "$candidate_dry_log" _run_upgrade_dry_run; then
            _record_check dry_run_candidate fail
            die "upgrade --dry-run failed with the candidate digest overlay; see ${candidate_dry_log}"
        fi
        grep -Fq "Candidate Alembic head: ${REHEARSAL_EXPECTED_HEAD}" "$candidate_dry_log" \
            || die "upgrade --dry-run did not report the candidate Alembic head ${REHEARSAL_EXPECTED_HEAD}"
        grep -Fq -- "$SITE_OVERLAY" "$candidate_dry_log" \
            || die "upgrade --dry-run did not report the candidate overlay source ${SITE_OVERLAY}"
        grep -Fq -- "$CANDIDATE_BACKEND_DIGEST_REF" "$candidate_dry_log" \
            || die "upgrade --dry-run did not report the candidate effective backend ref"
        _summary_set REHEARSAL_UPGRADE_DRY_RUN_CANDIDATE pass
        _record_check dry_run_candidate pass

        say "Forward: shipped pre-upgrade preflight"
        if _run_logged "$EVIDENCE_DIR/doctor-pre-upgrade.log" \
            _run_ctl_bounded "${REHEARSAL_PUBLIC_TIMEOUT_SECONDS}" \
            doctor --pre-upgrade --expected-version "$REHEARSAL_CANDIDATE_VERSION"; then
            _record_check pre_upgrade pass
        else
            _record_check pre_upgrade fail
            die "doctor --pre-upgrade failed before the checkpoint was taken"
        fi
    else
        if _is_true "$REHEARSAL_STRICT"; then
            _record_check pre_upgrade fail
            die "Strict rehearsal requires the shipped doctor --pre-upgrade path"
        fi
        _record_check pre_upgrade skipped
    fi

    if _is_true "$REHEARSAL_STRICT"; then
        # Strict release rehearsal: the shipped controller owns the
        # barrier, checkpoint, migration, readiness and open phases.
        _forward_via_upgrade_controller
        _require_revision "$REHEARSAL_EXPECTED_HEAD" FORWARD
    else
        _require_strict_for_controller_injections
        _summary_set REHEARSAL_UPGRADE_CONTROLLER_MODE hand-stepped-diagnostic
        _summary_set REHEARSAL_PRE_FORWARD_REVISION "$(_db_revision)"
        local pre_counts_diag
        pre_counts_diag="$(_psql_file "$FIXTURE_DIR/fixture-counts.sql" | tr '\n' ' ')"
        _summary_set REHEARSAL_PRE_FORWARD_FIXTURE_COUNTS "$pre_counts_diag"
        say "Forward: persisting maintenance and taking a checkpoint (diagnostic)"
        _persist_maintenance || die "Could not persist maintenance before the cutover"
        _stop_writers
        _capture_checkpoint
        _summary_set REHEARSAL_CHECKPOINT_TAKEN_EPOCH "$(_now)"

        say "Forward: preparing and applying the candidate migration (diagnostic)"
        local revision_before
        revision_before="$(_db_revision)"
        local expected_before=""
        expected_before="$(_summary_get REHEARSAL_INITIAL_REVISION_OBSERVED || true)"
        [ -n "$expected_before" ] || expected_before="$REHEARSAL_PREVIOUS_HEAD"
        [ "$revision_before" = "$expected_before" ] \
            || die "Primary fixture is not at ${expected_before}; observed ${revision_before}"
        _run_db_migrate || die "Candidate migration failed; the checkpoint is ${CHECKPOINT_FILE}"
        _require_revision "$REHEARSAL_EXPECTED_HEAD" FORWARD
        _record_check candidate_migration pass

        say "Forward: cold maintenance startup (diagnostic)"
        _cold_start_maintenance \
            || die "Cold maintenance startup or private clearing failed; the checkpoint is ${CHECKPOINT_FILE}"
    fi
    _wait_public "$REHEARSAL_CANDIDATE_VERSION" "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
        || die "Candidate stack did not answer public health/version checks after the forward phase"

    if _verify_fixture_file; then
        _record_check forward_fixture_write pass
        _summary_set REHEARSAL_FORWARD_FIXTURE_SHA256 "$(_fixture_file_sha256)"
        ok "Fixture volume write survived the candidate upgrade"
    else
        _record_check forward_fixture_write fail
        die "Fixture volume write did not survive the candidate upgrade"
    fi

    local first_stop verified
    first_stop="$(_summary_get REHEARSAL_FIRST_WRITER_STOP_EPOCH)"
    verified="$(_summary_get REHEARSAL_FIRST_VERIFIED_EPOCH)"
    if [ -n "$first_stop" ] && [ -n "$verified" ]; then
        _summary_set REHEARSAL_OUTAGE_SECONDS "$(_elapsed "$first_stop" "$verified")"
    fi
    _wait_worker_heartbeat "$REHEARSAL_WORKER_TIMEOUT_SECONDS" \
        || die "Candidate worker did not record a fresh heartbeat"
    _record_check worker_heartbeat pass
    _record_check public_version pass

    _inject_interrupted
    _inject_transient_ingress
    _inject_missing_home

    say "Forward: post-upgrade verification"
    if _run_doctor "$REHEARSAL_CANDIDATE_VERSION" forward false; then
        _record_check forward pass
    else
        _record_check forward fail
        die "Forward verification failed; the checkpoint is ${CHECKPOINT_FILE}"
    fi
    if [ "$(_summary_get REHEARSAL_DOCTOR_FORWARD_DIRECT_MODE || true)" = "compose-supplemental-pass" ]; then
        _record_check direct_verify pass
    else
        _record_check direct_verify warn
    fi
    _record_check schema_head pass

    _summary_set REHEARSAL_FORWARD_SECONDS "$(_elapsed "$started" "$(_now)")"
    _summary_set REHEARSAL_STATUS forwarded
    _write_summary_json
    ok "Forward phase complete"
}

cmd_fallback() {
    MUTATING=true
    _resolve_identity
    _prepare_workdir
    _require_summary
    _validate_inputs fallback
    _resolve_pgbouncer
    _record_capabilities
    _require_engine
    _require_strict_shipped_path

    local status
    status="$(_summary_get REHEARSAL_STATUS)"
    case "$status" in
        forwarded) ;;
        fallback | verified)
            warn "Fallback already recorded"
            return 0
            ;;
        *) die "Fallback requires a forwarded rehearsal; current status is ${status}" ;;
    esac

    local started
    started="$(_now)"
    CURRENT_PHASE=fallback

    # Heads come from the recorded evidence when present so a fallback
    # resumed in a fresh process does not depend on shell defaults.
    local previous_head candidate_head
    previous_head="$(_summary_get REHEARSAL_PREVIOUS_HEAD || true)"
    [ -n "$previous_head" ] || previous_head="$REHEARSAL_PREVIOUS_HEAD"
    candidate_head="$(_summary_get REHEARSAL_EXPECTED_HEAD || true)"
    [ -n "$candidate_head" ] || candidate_head="$REHEARSAL_EXPECTED_HEAD"
    REHEARSAL_PREVIOUS_HEAD="$previous_head"
    REHEARSAL_EXPECTED_HEAD="$candidate_head"
    FALLBACK_MODE="$(_rehearsal_fallback_mode "$previous_head" "$candidate_head")"
    _summary_set REHEARSAL_PREVIOUS_HEAD "$previous_head"
    _summary_set REHEARSAL_FALLBACK_MODE "$FALLBACK_MODE"
    if [ "$FALLBACK_MODE" = "checkpoint-restore" ]; then
        say "Fallback: restoring the forward checkpoint (${previous_head} -> ${candidate_head} heads differ)"
        _summary_set REHEARSAL_FALLBACK_LOST_WRITES post-checkpoint-db-writes-discarded
        _resolve_fallback_checkpoint \
            || die "Refusing checkpoint-restore fallback: forward checkpoint is missing or its hash does not match the recorded evidence"
        _summary_set REHEARSAL_FALLBACK_CHECKPOINT_STAMP "$FALLBACK_CHECKPOINT_STAMP"
    else
        say "Fallback: switching to the previous images on the same schema"
        _summary_set REHEARSAL_FALLBACK_LOST_WRITES none-db-writes-preserved
    fi

    local migrated
    migrated="$(_summary_get REHEARSAL_FORWARD_REVISION_OBSERVED)"
    [ "$migrated" = "$candidate_head" ] \
        || die "Refusing fallback: schema is not at the expected head (${migrated:-unknown})"
    local live_revision
    live_revision="$(_db_revision)"
    [ "$live_revision" = "$candidate_head" ] \
        || die "Refusing fallback: the live schema changed (${live_revision:-unknown})"
    _summary_set REHEARSAL_FALLBACK_SCHEMA_REVISION "$live_revision"

    if _ctl_enabled; then
        local rollback_state rollback_previous_tag
        rollback_state="$(_upgrade_record_state)"
        if [ "$FALLBACK_MODE" = "image-only" ]; then
            say "Fallback: shipped controller image-only rollback with overlay/pin restore"
            _run_logged "$EVIDENCE_DIR/upgrade-rollback.log" _run_upgrade_controller_rollback \
                || die "Shipped image-only rollback failed; see ${EVIDENCE_DIR}/upgrade-rollback.log"
            [ "$(_upgrade_record_value "$rollback_state" PHASE)" = "rolled-back" ] \
                || die "Shipped image-only rollback record is not rolled-back"
            [ "$(_upgrade_record_value "$rollback_state" ROLLBACK_OVERLAYS_RESTORED)" = "true" ] \
                || die "Shipped image-only rollback did not restore the recorded overlays"
            [ "$(_upgrade_record_value "$rollback_state" ROLLBACK_REFERENCE_VERIFIED)" = "true" ] \
                || die "Shipped image-only rollback did not verify the recorded previous images"
            grep -Fq -- "$PREVIOUS_BACKEND_DIGEST_REF" "$SITE_OVERLAY" \
                || die "Shipped image-only rollback did not restore the previous digest overlay"
            if grep -Fq -- "${CANDIDATE_BACKEND_DIGEST_REF:-unlikely-candidate-ref}" "$SITE_OVERLAY"; then
                die "Shipped image-only rollback left the candidate digest overlay active"
            fi
            rollback_previous_tag="$(_upgrade_record_value "$rollback_state" PREVIOUS_NUKELAB_IMAGE_TAG)"
            grep -F -x -q "NUKELAB_VERSION=${REHEARSAL_PREVIOUS_VERSION}" "$ENV_FILE" \
                || die "Shipped image-only rollback did not restore the previous version pin"
            if [ -z "$rollback_previous_tag" ] \
                || ! grep -F -x -q "NUKELAB_IMAGE_TAG=${rollback_previous_tag}" "$ENV_FILE"; then
                die "Shipped image-only rollback did not restore the previous image tag pin"
            fi
            _assert_upgrade_record_no_secrets
            _summary_set REHEARSAL_UPGRADE_ROLLBACK_MODE nukelabctl-rollback
            _record_check rollback_overlay_restore pass
            _record_check rollback_pin_restore pass
            _record_check rollback_agreement_verified pass
            ok "Shipped controller restored previous overlay/pins and verified image agreement"
        else
            say "Fallback: verifying image-only rollback refuses a schema-changing checkpoint restore"
            local refusal_log="$EVIDENCE_DIR/upgrade-rollback-schema-refusal.log"
            local refusal_rc=0
            _run_logged "$refusal_log" _run_upgrade_controller_rollback || refusal_rc=$?
            [ "$refusal_rc" -ne 0 ] \
                || die "Image-only rollback unexpectedly succeeded with differing Alembic heads"
            grep -Eqi 'checkpoint|schema' "$refusal_log" \
                || die "Image-only rollback refusal did not explain the schema/checkpoint requirement"
            _summary_set REHEARSAL_UPGRADE_ROLLBACK_REFUSAL checkpoint-restore-required
            _record_check rollback_schema_refusal pass
        fi
    fi

    _write_env_file
    _write_overlays
    _env_set NUKELAB_VERSION "$REHEARSAL_PREVIOUS_VERSION"
    _env_set NUKELAB_IMAGE_TAG "rehearsal-${PROJECT}-previous"

    _resolve_previous_images
    _require_image_head "$PINNED_PREVIOUS_BACKEND" previous "$previous_head"
    _write_images_overlay previous
    _configure_worker_session_compat
    _compose config --quiet
    _verify_rendered_overlay
    _require_worker_session_secret

    _compose stop -t 10 traefik
    _assert_stopped fallback_ingress traefik
    _persist_maintenance "$EVIDENCE_DIR/fallback-maintenance-persist.log" \
        || die "Could not persist maintenance before fallback"
    _compose stop -t 20 frontend celery-beat celery-worker backend
    _assert_stopped fallback_writers frontend celery-beat celery-worker backend
    if [ "$FALLBACK_MODE" = "checkpoint-restore" ]; then
        # Data services stay up; only the database contents roll back to
        # the checkpoint taken before the candidate migration. The
        # fixture rows/counts below were seeded and drained before that
        # checkpoint, so they survive; any DB writes made after the
        # checkpoint are discarded (recorded in the summary).
        if ! _container_running "${PROJECT}-postgres"; then
            die "Refusing checkpoint restore: PostgreSQL is not running"
        fi
        _env_set NUKELAB_VERSION "$REHEARSAL_PREVIOUS_VERSION"
        say "Fallback: restoring checkpoint ${FALLBACK_CHECKPOINT_PATH} (stamp ${FALLBACK_CHECKPOINT_STAMP})"
        _run_logged "$EVIDENCE_DIR/fallback-restore.log" \
            _run_ctl_bounded "${REHEARSAL_DB_MIGRATE_TIMEOUT_SECONDS}" \
            restore --yes --stamp "$FALLBACK_CHECKPOINT_STAMP" "$FALLBACK_CHECKPOINT_PATH" \
            || die "Checkpoint restore failed; ingress stays closed and the previous release was not started"
        _require_revision "$FALLBACK_CHECKPOINT_STAMP" FALLBACK_SCHEMA
        local restored_counts
        restored_counts="$(_psql_file "$FIXTURE_DIR/fixture-counts.sql" | tr '\n' ' ')"
        _summary_set REHEARSAL_FALLBACK_FIXTURE_COUNTS "$restored_counts"
        ok "Checkpoint restored at revision ${FALLBACK_CHECKPOINT_STAMP}: ${restored_counts}"
    fi
    _compose up -d --wait --wait-timeout 180 --no-deps --no-build --pull never --force-recreate backend
    if [ "$FALLBACK_MODE" = "checkpoint-restore" ]; then
        local restored_maintenance
        restored_maintenance="$(_psql_scalar "SELECT value FROM system_settings WHERE key = 'maintenance_mode' LIMIT 1" || true)"
        if [ "$restored_maintenance" != "true" ]; then
            _persist_maintenance "$EVIDENCE_DIR/fallback-maintenance-repersist.log" \
                || die "Could not persist maintenance on the restored previous backend"
            _compose up -d --no-deps --no-build --pull never --force-recreate backend
        fi
    fi
    _wait_backend_maintenance 60 || die "Previous backend did not report maintenance"
    _compose up -d --no-deps --no-build --pull never --force-recreate celery-worker celery-beat
    _wait_running 180 \
        "${PROJECT}-celery-worker" "${PROJECT}-celery-beat" || die "Previous Celery services did not start"
    _wait_worker_heartbeat "$REHEARSAL_WORKER_TIMEOUT_SECONDS" \
        || die "Previous worker did not record a fresh heartbeat"
    _record_check fallback_worker_heartbeat pass
    if _ctl_enabled; then
        _run_logged "$EVIDENCE_DIR/doctor-fallback-maintenance.log" \
            _run_ctl_bounded_local "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
            doctor --post-upgrade --allow-maintenance --expected-version "$REHEARSAL_PREVIOUS_VERSION" \
            || die "Fallback local verification failed in maintenance"
    fi
    _clear_maintenance_private "$EVIDENCE_DIR/fallback-maintenance-clear.log" \
        || die "Previous backend did not clear maintenance"
    _assert_ingress_stopped
    if _ctl_enabled; then
        _run_logged "$EVIDENCE_DIR/doctor-fallback-local.log" \
            _run_ctl_bounded_local "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
            doctor --post-upgrade --expected-version "$REHEARSAL_PREVIOUS_VERSION" \
            || die "Fallback local verification failed after maintenance cleared"
        _record_check fallback_local_verification pass
    fi
    _compose up -d --no-deps --no-build --pull never --force-recreate frontend
    _wait_container_healthy 180 "${PROJECT}-frontend" || die "Previous frontend did not report healthy"
    if _start_traefik \
        && _wait_public "$REHEARSAL_PREVIOUS_VERSION" "$REHEARSAL_PUBLIC_TIMEOUT_SECONDS" \
        && _run_doctor "$REHEARSAL_PREVIOUS_VERSION" fallback false; then
        _record_check fallback_public_version pass
        _record_check fallback pass
    else
        _record_check fallback fail
        _compose stop -t 10 traefik || die "Fallback failed and Traefik could not be stopped"
        _assert_stopped fallback_failed traefik
        die "Fallback verification failed with ingress closed"
    fi

    if _verify_fixture_file; then
        _record_check fallback_fixture_write pass
        _summary_set REHEARSAL_FALLBACK_FIXTURE_SHA256 "$(_fixture_file_sha256)"
        ok "Fixture volume write survived the fallback"
    else
        _record_check fallback_fixture_write fail
        die "Fixture volume write did not survive the fallback"
    fi
    if [ "$FALLBACK_MODE" = "checkpoint-restore" ]; then
        _require_revision "$FALLBACK_CHECKPOINT_STAMP" FALLBACK_SCHEMA
    else
        _require_revision "$candidate_head" FALLBACK_SCHEMA
    fi
    _record_check fallback_schema_head pass
    local fixture_volume_row
    fixture_volume_row="$(_psql_scalar "SELECT count(*) FROM volumes WHERE id = '55555555-5555-4555-8555-555555555555'")"
    if [ "$fixture_volume_row" = "1" ]; then
        _record_check fallback_fixture_row pass
    else
        _record_check fallback_fixture_row fail
        die "Fixture volume row is missing after fallback"
    fi
    if [ "$FALLBACK_MODE" = "checkpoint-restore" ]; then
        local restored_users
        restored_users="$(_psql_scalar "SELECT count(*) FROM users WHERE username LIKE 'rehearsal-%'" || true)"
        if [ "$restored_users" = "2" ]; then
            _record_check fallback_fixture_counts pass
        else
            _record_check fallback_fixture_counts fail
            die "Fixture counts do not match the pre-checkpoint fixture after restore (users=${restored_users:-unknown})"
        fi
        _record_check checkpoint_restore pass
    else
        _record_check no_restore pass
    fi
    if _has_injection writer-failure; then
        # The poisoned candidate never opened ingress; the rehearsal
        # fallback (checkpoint-restore when heads differ) has now booted
        # the previous release successfully on the restored checkpoint.
        _record_check writer_failure_fallback_boot pass
        _record_injection writer-failure RECOVERED pass
    fi
    _summary_set REHEARSAL_FALLBACK_SECONDS "$(_elapsed "$started" "$(_now)")"
    _summary_set REHEARSAL_STATUS fallback
    _write_summary_json
    if [ "$FALLBACK_MODE" = "checkpoint-restore" ]; then
        ok "Fallback phase complete via checkpoint restore"
    else
        ok "Fallback phase complete on the same schema"
    fi
}

# ─── Evidence verification ─────────────────────────────────────────────────

_verify_summary_files() {
    local failures=0
    local summary_status project schema expected_head baseline previous_head
    local key value

    for key in \
        REHEARSAL_SCHEMA_VERSION \
        REHEARSAL_STATUS \
        REHEARSAL_PROJECT \
        REHEARSAL_WORK_DIR \
        REHEARSAL_PREVIOUS_VERSION \
        REHEARSAL_CANDIDATE_VERSION \
        REHEARSAL_BASELINE_REVISION \
        REHEARSAL_EXPECTED_HEAD \
        REHEARSAL_STRICT \
        REHEARSAL_COMMIT; do
        value="$(_summary_get "$key" || true)"
        if [ -z "$value" ]; then
            printf '[FAIL] missing evidence key: %s\n' "$key"
            failures=$((failures + 1))
        fi
    done

    summary_status="$(_summary_get REHEARSAL_STATUS || true)"
    project="$(_summary_get REHEARSAL_PROJECT || true)"
    schema="$(_summary_get REHEARSAL_SCHEMA_VERSION || true)"
    expected_head="$(_summary_get REHEARSAL_EXPECTED_HEAD || true)"
    baseline="$(_summary_get REHEARSAL_BASELINE_REVISION || true)"
    previous_head="$(_summary_get REHEARSAL_PREVIOUS_HEAD || true)"

    if [ "$schema" = "1" ]; then
        printf '[PASS] evidence schema: 1\n'
    else
        printf '[FAIL] evidence schema: expected=1 observed=%s\n' "${schema:-none}"
        failures=$((failures + 1))
    fi
    if [[ "$project" =~ ^nukelab-rehearsal- ]]; then
        printf '[PASS] isolated project: %s\n' "$project"
    else
        printf '[FAIL] unsafe project in evidence: %s\n' "${project:-none}"
        failures=$((failures + 1))
    fi
    case "$summary_status" in
        prepared | forwarded | fallback | verified | cleaned)
            printf '[PASS] evidence status: %s\n' "$summary_status"
            ;;
        *)
            printf '[FAIL] unexpected evidence status: %s\n' "${summary_status:-none}"
            failures=$((failures + 1))
            ;;
    esac
    if [ "$summary_status" = "cleaned" ] \
        && [ "$(_summary_get REHEARSAL_STATUS_BEFORE_CLEANUP || true)" = "failed" ]; then
        printf '[FAIL] cleanup preserved a failed rehearsal; the release result is failed\n'
        failures=$((failures + 1))
    fi

    if [ -f "$SUMMARY_JSON" ]; then
        if python3 "$FIXTURE_DIR/summary_to_json.py" --check "$SUMMARY_ENV" "$SUMMARY_JSON" > /dev/null 2>&1; then
            printf '[PASS] summary.json matches summary.env\n'
        else
            printf '[FAIL] summary.json does not match summary.env\n'
            failures=$((failures + 1))
        fi
    else
        printf '[FAIL] summary.json is missing\n'
        failures=$((failures + 1))
    fi

    if [ -n "$baseline" ] && [[ ! "$baseline" =~ ^[a-f0-9]{12}$ ]]; then
        printf '[FAIL] baseline revision is malformed: %s\n' "$baseline"
        failures=$((failures + 1))
    fi
    if [ -n "$expected_head" ] && [[ ! "$expected_head" =~ ^[a-f0-9]{12}$ ]]; then
        printf '[FAIL] expected head is malformed: %s\n' "$expected_head"
        failures=$((failures + 1))
    fi
    if [ -n "$previous_head" ] && [[ ! "$previous_head" =~ ^[a-f0-9]{12}$ ]]; then
        printf '[FAIL] previous head is malformed: %s\n' "$previous_head"
        failures=$((failures + 1))
    fi

    local strict_value dry_run needs_compose compose_exec compose_version commit
    strict_value="$(_summary_get REHEARSAL_STRICT || true)"
    case "$strict_value" in
        true | false) printf '[PASS] strict mode: %s\n' "$strict_value" ;;
        *)
            printf '[FAIL] strict mode is missing or invalid: %s\n' "${strict_value:-none}"
            failures=$((failures + 1))
            ;;
    esac
    commit="$(_summary_get REHEARSAL_COMMIT || true)"
    if [[ "$commit" =~ ^[a-f0-9]{40}$ ]]; then
        printf '[PASS] commit: %s\n' "$commit"
    else
        printf '[FAIL] commit is missing or malformed: %s\n' "${commit:-none}"
        failures=$((failures + 1))
    fi

    needs_compose=false
    case "$summary_status" in
        forwarded | fallback | verified | cleaned) needs_compose=true ;;
        prepared)
            dry_run="$(_summary_get REHEARSAL_DRY_RUN || true)"
            if ! _is_true "$dry_run"; then
                needs_compose=true
            fi
            ;;
    esac
    if $needs_compose; then
        compose_exec="$(_summary_get REHEARSAL_COMPOSE_EXECUTABLE || true)"
        compose_version="$(_summary_get REHEARSAL_COMPOSE_VERSION || true)"
        if [ -n "$compose_exec" ]; then
            printf '[PASS] compose executable: %s\n' "$compose_exec"
        else
            printf '[FAIL] compose executable evidence is missing\n'
            failures=$((failures + 1))
        fi
        if [ -n "$compose_version" ]; then
            printf '[PASS] compose version: %s\n' "$compose_version"
        else
            printf '[FAIL] compose version evidence is missing\n'
            failures=$((failures + 1))
        fi
    fi

    local checkpoint_file checkpoint_hash
    checkpoint_file="$(_summary_get REHEARSAL_CHECKPOINT_FILE || true)"
    checkpoint_hash="$(_summary_get REHEARSAL_CHECKPOINT_SHA256 || true)"
    if [ -n "$checkpoint_file" ]; then
        local path="$checkpoint_file"
        case "$path" in
            /*) ;;
            *) path="$WORK_DIR/$checkpoint_file" ;;
        esac
        if [ ! -f "$path" ]; then
            printf '[FAIL] checkpoint file is missing: %s\n' "$path"
            failures=$((failures + 1))
        elif [ ! -s "$path" ]; then
            printf '[FAIL] checkpoint file is empty: %s\n' "$path"
            failures=$((failures + 1))
        else
            local observed_hash
            observed_hash="$(sha256sum "$path" | awk '{ print $1 }')"
            if [ "$observed_hash" = "$checkpoint_hash" ]; then
                printf '[PASS] checkpoint hash: %s\n' "$observed_hash"
            else
                printf '[FAIL] checkpoint hash: expected=%s observed=%s\n' "${checkpoint_hash:-none}" "$observed_hash"
                failures=$((failures + 1))
            fi
        fi
    fi

    local fixture_hash forward_fixture_hash fallback_fixture_hash
    fixture_hash="$(_summary_get REHEARSAL_FIXTURE_WRITE_SHA256 || true)"
    case "$summary_status" in
        forwarded | fallback | verified | cleaned)
            forward_fixture_hash="$(_summary_get REHEARSAL_FORWARD_FIXTURE_SHA256 || true)"
            if [ -n "$fixture_hash" ] && [ "$forward_fixture_hash" = "$fixture_hash" ]; then
                printf '[PASS] forward fixture hash: %s\n' "$forward_fixture_hash"
            else
                printf '[FAIL] forward fixture hash: expected=%s observed=%s\n' "${fixture_hash:-none}" "${forward_fixture_hash:-none}"
                failures=$((failures + 1))
            fi
            ;;
    esac
    case "$summary_status" in
        fallback | verified | cleaned)
            fallback_fixture_hash="$(_summary_get REHEARSAL_FALLBACK_FIXTURE_SHA256 || true)"
            if [ -n "$fixture_hash" ] && [ "$fallback_fixture_hash" = "$fixture_hash" ]; then
                printf '[PASS] fallback fixture hash: %s\n' "$fallback_fixture_hash"
            else
                printf '[FAIL] fallback fixture hash: expected=%s observed=%s\n' "${fixture_hash:-none}" "${fallback_fixture_hash:-none}"
                failures=$((failures + 1))
            fi
            ;;
    esac

    case "$summary_status" in
        forwarded | fallback | verified | cleaned)
            local forward_rev initial_observed
            forward_rev="$(_summary_get REHEARSAL_FORWARD_REVISION_OBSERVED || true)"
            initial_observed="$(_summary_get REHEARSAL_INITIAL_REVISION_OBSERVED || true)"
            if [ "$forward_rev" = "$expected_head" ]; then
                printf '[PASS] forward revision: %s\n' "$forward_rev"
            else
                printf '[FAIL] forward revision: expected=%s observed=%s\n' "${expected_head:-none}" "${forward_rev:-none}"
                failures=$((failures + 1))
            fi
            local expected_initial="$expected_head"
            if [ "$(_summary_get REHEARSAL_MODE || true)" != "fresh-install" ] \
                && [ -n "$previous_head" ]; then
                expected_initial="$previous_head"
            fi
            if [ "$initial_observed" = "$expected_initial" ]; then
                printf '[PASS] initial schema revision: %s\n' "$initial_observed"
            else
                printf '[FAIL] initial schema revision: expected=%s observed=%s\n' "${expected_initial:-none}" "${initial_observed:-none}"
                failures=$((failures + 1))
            fi
            local required_check
            local -a required_checks=(
                prepare initial_schema forward worker_heartbeat public_version
                checkpoint checkpoint_verified schema_head settings_contract
                worker_session_config candidate_migration live_work_guard_block
                ingress_stop cold_maintenance maintenance_persisted
                maintenance_backend_health maintenance_celery_start
                maintenance_worker_heartbeat maintenance_private_clear
                maintenance_public_closed maintenance_public_verified
                maintenance_frontend_ready
                forward_fixture_write
            )
            if [ "$strict_value" = "true" ]; then
                required_checks+=(pre_upgrade maintenance_local_doctor maintenance_local_doctor_strict)
                if [ "$(_summary_get REHEARSAL_INJECT_HISTORICAL_HEARTBEAT || true)" = "true" ]; then
                    required_checks+=(historical_heartbeat_rejected historical_heartbeat_registered)
                fi
                local shipped db_mode doctor_forward_mode doctor_fallback_mode
                shipped="$(_summary_get REHEARSAL_SHIPPED_PATH || true)"
                if [ "$shipped" = "available" ]; then
                    printf '[PASS] strict shipped path: %s\n' "$shipped"
                else
                    printf '[FAIL] strict shipped path: %s\n' "${shipped:-missing}"
                    failures=$((failures + 1))
                fi
                db_mode="$(_summary_get REHEARSAL_DB_MIGRATE_MODE || true)"
                if [ "$db_mode" = "nukelabctl" ]; then
                    printf '[PASS] strict db-migrate mode: %s\n' "$db_mode"
                else
                    printf '[FAIL] strict db-migrate mode: %s\n' "${db_mode:-missing}"
                    failures=$((failures + 1))
                fi
                doctor_forward_mode="$(_summary_get REHEARSAL_DOCTOR_FORWARD_MODE || true)"
                if [ "$doctor_forward_mode" = "nukelabctl" ]; then
                    printf '[PASS] strict forward doctor mode: %s\n' "$doctor_forward_mode"
                else
                    printf '[FAIL] strict forward doctor mode: %s\n' "${doctor_forward_mode:-missing}"
                    failures=$((failures + 1))
                fi
                doctor_fallback_mode="$(_summary_get REHEARSAL_DOCTOR_FALLBACK_MODE || true)"
                if [ "$doctor_fallback_mode" = "nukelabctl" ] || [ "$summary_status" = "forwarded" ]; then
                    printf '[PASS] strict fallback doctor mode: %s\n' "${doctor_fallback_mode:-not-run}"
                else
                    printf '[FAIL] strict fallback doctor mode: %s\n' "${doctor_fallback_mode:-missing}"
                    failures=$((failures + 1))
                fi
                # Extended evidence: when the shipped controller drove the
                # forward phase, its record must agree with the summary.
                # Legacy evidence without these keys keeps the checks above.
                local upgrade_mode
                upgrade_mode="$(_summary_get REHEARSAL_UPGRADE_CONTROLLER_MODE || true)"
                if [ -n "$upgrade_mode" ]; then
                    if [ "$upgrade_mode" = "nukelabctl-upgrade" ]; then
                        printf '[PASS] strict upgrade controller mode: %s\n' "$upgrade_mode"
                    else
                        printf '[FAIL] strict upgrade controller mode: %s\n' "$upgrade_mode"
                        failures=$((failures + 1))
                    fi
                    local upgrade_phase upgrade_pre upgrade_post upgrade_record
                    upgrade_phase="$(_summary_get REHEARSAL_UPGRADE_PHASE || true)"
                    upgrade_pre="$(_summary_get REHEARSAL_UPGRADE_PRE_REVISION || true)"
                    upgrade_post="$(_summary_get REHEARSAL_UPGRADE_POST_MIGRATE_REVISION || true)"
                    upgrade_record="$(_summary_get REHEARSAL_UPGRADE_RECORD_DIR || true)"
                    if [ "$upgrade_phase" = "complete" ]; then
                        printf '[PASS] upgrade controller phase: %s\n' "$upgrade_phase"
                    else
                        printf '[FAIL] upgrade controller phase: %s\n' "${upgrade_phase:-missing}"
                        failures=$((failures + 1))
                    fi
                    if [ "$upgrade_post" = "$expected_head" ]; then
                        printf '[PASS] upgrade controller post-migration revision: %s\n' "$upgrade_post"
                    else
                        printf '[FAIL] upgrade controller post-migration revision: expected=%s observed=%s\n' "${expected_head:-none}" "${upgrade_post:-none}"
                        failures=$((failures + 1))
                    fi
                    if [ -z "$upgrade_pre" ] || [ "$upgrade_pre" = "$expected_initial" ]; then
                        printf '[PASS] upgrade controller pre-migration revision: %s\n' "${upgrade_pre:-not-recorded}"
                    else
                        printf '[FAIL] upgrade controller pre-migration revision: expected=%s observed=%s\n' "$expected_initial" "$upgrade_pre"
                        failures=$((failures + 1))
                    fi
                    case "$upgrade_record" in
                        "$WORK_DIR"/*) printf '[PASS] upgrade controller record under work dir: %s\n' "$upgrade_record" ;;
                        *)
                            printf '[FAIL] upgrade controller record is outside the work dir: %s\n' "${upgrade_record:-missing}"
                            failures=$((failures + 1))
                            ;;
                    esac
                    value="$(_summary_get REHEARSAL_CHECK_FORWARD_CONTROLLER || true)"
                    if [ "$value" = "pass" ]; then
                        printf '[PASS] check forward_controller\n'
                    else
                        printf '[FAIL] check forward_controller: %s\n' "${value:-missing}"
                        failures=$((failures + 1))
                    fi
                fi
            elif [ "$(_summary_get REHEARSAL_CTL_ISOLATION || true)" = "supported" ] \
                && [ "$(_summary_get REHEARSAL_CTL_MODE || true)" != "compose" ]; then
                required_checks+=(pre_upgrade)
            fi
            for required_check in "${required_checks[@]}"; do
                value="$(_summary_get "REHEARSAL_CHECK_${required_check^^}" || true)"
                if [ "$value" = "pass" ]; then
                    printf '[PASS] check %s\n' "$required_check"
                else
                    printf '[FAIL] check %s: %s\n' "$required_check" "${value:-missing}"
                    failures=$((failures + 1))
                fi
            done
            local older_schema
            older_schema="$(_summary_get REHEARSAL_OLDER_SCHEMA_CHECK || true)"
            if [ "$older_schema" = "fail" ]; then
                printf '[FAIL] optional older-schema check failed\n'
                failures=$((failures + 1))
            elif [ -n "$older_schema" ]; then
                printf '[PASS] optional older-schema check: %s\n' "$older_schema"
            fi
            ;;
    esac

    case "$summary_status" in
        fallback | verified | cleaned)
            local required_check
            local -a fallback_checks=(
                fallback fallback_worker_heartbeat fallback_fixture_write
                fallback_fixture_row fallback_schema_head
            )
            local fallback_mode fallback_schema_observed
            fallback_mode="$(_summary_get REHEARSAL_FALLBACK_MODE || true)"
            fallback_schema_observed="$(_summary_get REHEARSAL_FALLBACK_SCHEMA_REVISION_OBSERVED || true)"
            if [ "$fallback_mode" = "checkpoint-restore" ]; then
                fallback_checks+=(checkpoint_restore fallback_fixture_counts)
                if [ -n "$previous_head" ] && [ "$previous_head" = "$expected_head" ]; then
                    printf '[FAIL] checkpoint-restore fallback recorded for equal heads (%s)\n' "$expected_head"
                    failures=$((failures + 1))
                fi
                if [ -n "$previous_head" ] && [ "$fallback_schema_observed" = "$previous_head" ]; then
                    printf '[PASS] fallback schema revision after restore: %s\n' "$fallback_schema_observed"
                else
                    printf '[FAIL] fallback schema revision after restore: expected=%s observed=%s\n' "${previous_head:-none}" "${fallback_schema_observed:-none}"
                    failures=$((failures + 1))
                fi
                local lost_writes
                lost_writes="$(_summary_get REHEARSAL_FALLBACK_LOST_WRITES || true)"
                if [ -n "$lost_writes" ]; then
                    printf '[PASS] fallback lost-writes disposition: %s\n' "$lost_writes"
                else
                    printf '[FAIL] fallback lost-writes disposition is missing\n'
                    failures=$((failures + 1))
                fi
            else
                # Image-only (including legacy evidence with no mode key).
                fallback_checks+=(no_restore)
                if [ -n "$previous_head" ] && [ "$previous_head" != "$expected_head" ] \
                    && [ "$(_summary_get REHEARSAL_MODE || true)" != "fresh-install" ] \
                    && [ -n "$fallback_mode" ]; then
                    printf '[FAIL] image-only fallback recorded for differing heads (%s -> %s)\n' "$previous_head" "$expected_head"
                    failures=$((failures + 1))
                elif [ -n "$fallback_schema_observed" ] && [ "$fallback_schema_observed" != "$expected_head" ]; then
                    printf '[FAIL] fallback schema revision: expected=%s observed=%s\n' "$expected_head" "$fallback_schema_observed"
                    failures=$((failures + 1))
                fi
            fi
            if [ "$(_summary_get REHEARSAL_INJECTION_WRITER_FAILURE_VERIFIER || true)" = "pass" ]; then
                fallback_checks+=(writer_failure_fallback_boot)
            fi
            for required_check in "${fallback_checks[@]}"; do
                value="$(_summary_get "REHEARSAL_CHECK_${required_check^^}" || true)"
                if [ "$value" = "pass" ]; then
                    printf '[PASS] check %s\n' "$required_check"
                else
                    printf '[FAIL] check %s: %s\n' "$required_check" "${value:-missing}"
                    failures=$((failures + 1))
                fi
            done
            ;;
    esac

    local numeric_key
    for numeric_key in REHEARSAL_PREPARE_SECONDS REHEARSAL_FORWARD_SECONDS REHEARSAL_FALLBACK_SECONDS REHEARSAL_OUTAGE_SECONDS; do
        value="$(_summary_get "$numeric_key" || true)"
        if [ -n "$value" ]; then
            if [[ "$value" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
                printf '[PASS] timing %s=%s\n' "$numeric_key" "$value"
            else
                printf '[FAIL] timing %s is not numeric: %s\n' "$numeric_key" "$value"
                failures=$((failures + 1))
            fi
        fi
    done

    local injection
    for injection in $(_injections); do
        local upper="${injection^^}"
        upper="${upper//-/_}"
        local bounded recovered verifier
        bounded="$(_summary_get "REHEARSAL_INJECTION_${upper}_BOUNDED" || true)"
        recovered="$(_summary_get "REHEARSAL_INJECTION_${upper}_RECOVERED" || true)"
        verifier="$(_summary_get "REHEARSAL_INJECTION_${upper}_VERIFIER" || true)"
        if [ "$bounded" = "pass" ]; then
            printf '[PASS] injection %s bounded\n' "$injection"
        else
            printf '[FAIL] injection %s bounded: %s\n' "$injection" "${bounded:-missing}"
            failures=$((failures + 1))
        fi
        if [ "$recovered" = "pass" ]; then
            printf '[PASS] injection %s recovered\n' "$injection"
        else
            printf '[FAIL] injection %s recovered: %s\n' "$injection" "${recovered:-missing}"
            failures=$((failures + 1))
        fi
        if [ "$injection" = "interrupted" ] && [ "$(_summary_get REHEARSAL_INJECTION_INTERRUPTED_EXIT_STATUS || true)" != "143" ]; then
            printf '[FAIL] interruption did not record termination by SIGTERM\n'
            failures=$((failures + 1))
        fi
        if [ "$injection" = "migration-kill" ]; then
            local kill_revision kill_counts
            kill_revision="$(_summary_get REHEARSAL_INJECTION_MIGRATION_KILL_REVISION_AFTER_KILL || true)"
            if [ "$kill_revision" != "$previous_head" ] && [ "$kill_revision" != "$expected_head" ]; then
                printf '[FAIL] migration-kill revision after kill: expected=%s or %s observed=%s\n' \
                    "${previous_head:-none}" "${expected_head:-none}" "${kill_revision:-missing}"
                failures=$((failures + 1))
            fi
            kill_counts="$(_summary_get REHEARSAL_INJECTION_MIGRATION_KILL_FIXTURE_COUNTS_MATCH || true)"
            if [ "$kill_counts" != "pass" ]; then
                printf '[FAIL] migration-kill fixture counts after resume: %s\n' "${kill_counts:-missing}"
                failures=$((failures + 1))
            fi
        fi
        if [ "$injection" = "writer-failure" ]; then
            local writer_phase writer_revision
            writer_phase="$(_summary_get REHEARSAL_INJECTION_WRITER_FAILURE_PHASE_AT_FAILURE || true)"
            case "$writer_phase" in
                migrate | readiness)
                    printf '[PASS] writer-failure phase at failure: %s\n' "$writer_phase"
                    ;;
                *)
                    printf '[FAIL] writer-failure phase at failure: expected migrate or readiness observed=%s\n' "${writer_phase:-missing}"
                    failures=$((failures + 1))
                    ;;
            esac
            writer_revision="$(_summary_get REHEARSAL_INJECTION_WRITER_FAILURE_REVISION_AFTER_FAILURE || true)"
            if [ -n "$previous_head" ] && [ "$writer_revision" != "$previous_head" ]; then
                printf '[FAIL] writer-failure revision after failure: expected=%s observed=%s\n' \
                    "$previous_head" "${writer_revision:-missing}"
                failures=$((failures + 1))
            fi
        fi
        if [ "$injection" = "session-loss" ]; then
            local session_job_pid
            session_job_pid="$(_summary_get REHEARSAL_INJECTION_SESSION_LOSS_JOB_PID || true)"
            if [[ ! "$session_job_pid" =~ ^[0-9]+$ ]]; then
                printf '[FAIL] session-loss job pid is missing or invalid: %s\n' "${session_job_pid:-missing}"
                failures=$((failures + 1))
            fi
        fi
        if _is_true "$REHEARSAL_REQUIRE_INJECTION_PASS"; then
            if [ "$verifier" = "pass" ]; then
                printf '[PASS] injection %s verifier\n' "$injection"
            else
                printf '[FAIL] injection %s verifier: %s\n' "$injection" "${verifier:-missing}"
                failures=$((failures + 1))
            fi
        fi
    done

    if _is_true "$REHEARSAL_REQUIRE_SHARED_OVERRIDES"; then
        local isolation
        isolation="$(_summary_get REHEARSAL_CTL_ISOLATION || true)"
        if [ "$isolation" = "supported" ]; then
            printf '[PASS] shared nukelabctl isolation overrides\n'
        else
            printf '[FAIL] shared nukelabctl isolation overrides: %s\n' "${isolation:-missing}"
            failures=$((failures + 1))
        fi
    fi

    if [ "$failures" -gt 0 ]; then
        printf '[FAIL] evidence verification found %s problem(s)\n' "$failures"
        return 1
    fi
    printf '[PASS] evidence verification passed\n'
    return 0
}

_verify_live() {
    local status phase expected_version
    status="$(_summary_get REHEARSAL_STATUS || true)"
    case "$status" in
        cleaned)
            say "Rehearsal resources are cleaned; skipping live verification"
            return 0
            ;;
        forwarded)
            phase=forward
            expected_version="$(_summary_get REHEARSAL_CANDIDATE_VERSION)"
            ;;
        fallback | verified)
            phase=fallback
            expected_version="$(_summary_get REHEARSAL_PREVIOUS_VERSION)"
            ;;
        prepared)
            say "Prepared evidence only; no live forward phase to verify"
            return 0
            ;;
        *)
            return 0
            ;;
    esac
    CURRENT_PHASE="$phase"
    _verify_direct "$expected_version" false
}

cmd_verify() {
    MUTATING=false
    _resolve_identity
    _require_summary
    local failures=0
    if ! _verify_summary_files; then
        failures=1
    fi

    if _is_true "$REHEARSAL_VERIFY_FILES_ONLY"; then
        [ "$failures" -eq 0 ] && ok "Evidence files verified" && return 0
        return 1
    fi
    if [ "$REHEARSAL_VERIFY_LIVE" = "false" ]; then
        [ "$failures" -eq 0 ] && ok "Evidence files verified (live checks disabled)" && return 0
        return 1
    fi

    _init_engine
    local status
    status="$(_summary_get REHEARSAL_STATUS || true)"
    if [ "$status" = "cleaned" ]; then
        [ "$failures" -eq 0 ] && ok "Evidence verified; stack already cleaned" && return 0
        return 1
    fi
    if ! "$ENGINE" info > /dev/null 2>&1; then
        warn "Container engine unavailable; validated evidence files only"
        [ "$failures" -eq 0 ] && ok "Evidence files verified" && return 0
        return 1
    fi
    _resolve_pgbouncer
    # Re-resolve image IDs from the evidence so the live checks compare against
    # the exact recorded identities.
    PREVIOUS_BACKEND_ID="$(_summary_get REHEARSAL_PREVIOUS_BACKEND_IMAGE_ID || true)"
    PREVIOUS_FRONTEND_ID="$(_summary_get REHEARSAL_PREVIOUS_FRONTEND_IMAGE_ID || true)"
    CANDIDATE_BACKEND_ID="$(_summary_get REHEARSAL_CANDIDATE_BACKEND_IMAGE_ID || true)"
    CANDIDATE_FRONTEND_ID="$(_summary_get REHEARSAL_CANDIDATE_FRONTEND_IMAGE_ID || true)"
    if ! _verify_live; then
        failures=1
    fi
    [ "$failures" -eq 0 ] && ok "Rehearsal evidence and live state verified"
    [ "$failures" -eq 0 ]
}

# ─── Cleanup ───────────────────────────────────────────────────────────────

_cleanup_containers() {
    local -a ids=()
    local id name
    while IFS= read -r id; do
        [ -n "$id" ] && ids+=("$id")
    done < <(
        {
            "$ENGINE" ps -aq --filter "label=com.docker.compose.project=${PROJECT}" || true
            "$ENGINE" ps -aq --filter "label=com.docker.rehearsal.project=${PROJECT}" || true
            "$ENGINE" ps -aq --filter "name=^${PROJECT}-" || true
        } 2> /dev/null | sort -u
    )

    # Containers spawned by this stack join ${PROJECT}-network. Include them
    # even though the application names server containers without the project
    # prefix; production server containers stay on the production network.
    local managed
    while IFS= read -r managed; do
        [ -n "$managed" ] || continue
        local networks
        networks="$(_container_networks "$managed" 2> /dev/null || true)"
        if grep -Fxq "${PROJECT}-network" <<< "$networks"; then
            ids+=("$managed")
        fi
    done < <("$ENGINE" ps -aq --filter "label=nukelab.managed=true" 2> /dev/null || true)

    if [ ${#ids[@]} -eq 0 ]; then
        say "No rehearsal containers to remove"
        return 0
    fi
    mapfile -t ids < <(printf '%s\n' "${ids[@]}" | sort -u)
    for id in "${ids[@]}"; do
        name="$("$ENGINE" inspect "$id" --format '{{.Name}}' 2> /dev/null | sed 's#^/##')"
        [ -n "$name" ] || continue
        if [[ "$name" != "${PROJECT}-"* ]] \
            && ! grep -Fxq "${PROJECT}-network" <<< "$(_container_networks "$id" 2> /dev/null || true)"; then
            warn "Skipping unexpected container during cleanup: ${name}"
            continue
        fi
        say "docker rm -f ${name}"
        "$ENGINE" rm -f "$id" > /dev/null 2>&1 || true
    done
}

_cleanup_volumes() {
    local -a volumes=()
    local name
    while IFS= read -r name; do
        [ -n "$name" ] && volumes+=("$name")
    done < <(
        {
            "$ENGINE" volume ls -q --filter "label=com.docker.compose.project=${PROJECT}" || true
            "$ENGINE" volume ls -q --filter "label=com.docker.rehearsal.project=${PROJECT}" || true
            _expected_volume_names
            "$ENGINE" volume ls -q 2> /dev/null | grep -E "^${PROJECT}-" || true
        } 2> /dev/null | sort -u
    )
    if [ ${#volumes[@]} -eq 0 ]; then
        say "No rehearsal volumes to remove"
        return 0
    fi
    for name in "${volumes[@]}"; do
        if [[ "$name" != "${PROJECT}-"* ]]; then
            warn "Skipping unexpected volume during cleanup: ${name}"
            continue
        fi
        say "docker volume rm ${name}"
        "$ENGINE" volume rm "$name" > /dev/null 2>&1 || true
    done
}

_cleanup_networks() {
    local -a networks=()
    local name
    while IFS= read -r name; do
        [ -n "$name" ] && networks+=("$name")
    done < <(
        {
            "$ENGINE" network ls --format '{{.Name}}' --filter "label=com.docker.compose.project=${PROJECT}" || true
            "$ENGINE" network ls --format '{{.Name}}' | grep -E "^${PROJECT}(-|_)" || true
        } 2> /dev/null | sort -u
    )
    if [ ${#networks[@]} -eq 0 ]; then
        say "No rehearsal networks to remove"
        return 0
    fi
    for name in "${networks[@]}"; do
        if [[ "$name" != "${PROJECT}-"* && "$name" != "${PROJECT}_"* ]]; then
            warn "Skipping unexpected network during cleanup: ${name}"
            continue
        fi
        say "docker network rm ${name}"
        "$ENGINE" network rm "$name" > /dev/null 2>&1 || true
    done
}

_cleanup_image_tags() {
    local tag
    for tag in \
        "ghcr.io/nukehub-dev/nukelab-backend:rehearsal-${PROJECT}-previous" \
        "ghcr.io/nukehub-dev/nukelab-backend:rehearsal-${PROJECT}-candidate" \
        "ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-${PROJECT}-previous" \
        "ghcr.io/nukehub-dev/nukelab-frontend:rehearsal-${PROJECT}-candidate"; do
        if "$ENGINE" image inspect "$tag" > /dev/null 2>&1; then
            say "docker rmi ${tag}"
            "$ENGINE" rmi "$tag" > /dev/null 2>&1 || true
        fi
    done
}

cmd_cleanup() {
    MUTATING=false
    _resolve_identity
    _init_engine
    say "Cleanup for rehearsal project ${PROJECT}"
    _cleanup_containers
    _cleanup_volumes
    _cleanup_networks
    _cleanup_image_tags

    local scratch
    for scratch in \
        "$WORK_DIR/volumes" \
        "$WORK_DIR/volume-backups" \
        "$WORK_DIR/traefik" \
        "$WORK_DIR/settings-keys" \
        "$WORK_DIR/rehearsal.env" \
        "$WORK_DIR/.worker-secret-check.json" \
        "$WORK_DIR/rendered-compose.json" \
        "$WORK_DIR/.nukelab-state.sh" \
        "$WORK_DIR/.probe-health" \
        "$WORK_DIR/.probe-version" \
        "$WORK_DIR/.probe-maintenance" \
        "$WORK_DIR/.existing-containers" \
        "$WORK_DIR/.existing-volumes" \
        "$WORK_DIR/.existing-networks"; do
        if [ -e "$scratch" ]; then
            say "rm -rf ${scratch}"
            rm -rf "$scratch"
        fi
    done
    local negative
    for negative in "$WORK_DIR"/.settings-negative.* "$WORK_DIR"/.failed-startup.*; do
        [ -e "$negative" ] || continue
        say "rm -f ${negative}"
        rm -f "$negative"
    done

    if [ -f "$SUMMARY_ENV" ]; then
        _summary_set REHEARSAL_STATUS_BEFORE_CLEANUP "$(_summary_get REHEARSAL_STATUS || true)"
        _summary_set REHEARSAL_STATUS cleaned
        _summary_set REHEARSAL_CLEANED_EPOCH "$(_now)"
        _record_check cleanup pass
        _write_summary_json 2> /dev/null || true
    fi

    ok "Rehearsal project ${PROJECT} cleaned; evidence preserved at ${WORK_DIR}"
}

# ─── Dispatch ──────────────────────────────────────────────────────────────

# Hermetic contract tests source this file to exercise the Compose and
# shipped-path helpers; only direct execution dispatches a phase.
if [ "${BASH_SOURCE[0]}" = "$0" ]; then
    case "${1:-}" in
        prepare | forward | fallback | verify | cleanup | all)
            CMD="$1"
            shift
            ;;
        -h | --help | help)
            usage
            exit 0
            ;;
        "")
            usage >&2
            exit 2
            ;;
        *)
            err "Unknown subcommand: $1"
            usage >&2
            exit 2
            ;;
    esac
    [ $# -eq 0 ] || die "Unknown argument for ${CMD}: $1"

    case "$CMD" in
        prepare) cmd_prepare ;;
        forward) cmd_forward ;;
        fallback) cmd_fallback ;;
        verify) cmd_verify ;;
        cleanup) cmd_cleanup ;;
        all)
            cmd_prepare
            cmd_forward
            cmd_fallback
            cmd_verify
            _summary_set REHEARSAL_STATUS verified
            _write_summary_json
            cmd_cleanup
            ;;
    esac
fi
