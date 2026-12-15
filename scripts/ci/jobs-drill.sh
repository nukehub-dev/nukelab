#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Opt-in interruption drill for single-run batch jobs.
#
# Starts or assumes a dedicated disposable stack, submits one real job, and
# proves from PostgreSQL, the API and Docker events that an interruption at a
# selected execution checkpoint leaves exactly one job row, no duplicate
# runtime, one terminal result or one honestly retained recovery guard, and no
# duplicate billing.
#
# This is intentionally not part of the default PR path: it kills worker or
# broker processes and must only run against a dedicated disposable stack.
#
# Usage: scripts/ci/jobs-drill.sh [options]
#
# Options:
#   --scenario running           Reach running, interrupt, settle (default).
#   --scenario reserved          Interrupt after admission before preparation.
#   --scenario helper_present    Interrupt while the preparation helper is running.
#   --scenario prepared          Interrupt after the helper exits, before create.
#   --scenario created           Interrupt after create, before start.
#   --scenario start_requested   Interrupt after the observed start.
#   --scenario missing_start     Retain a paid hold after losing start evidence.
#   --scenario watchdog          Leave the controller offline through the deadline.
#   --scenario post_execution    Interrupt after exit, before terminal recording.
#   --scenario before_admission  Broker loss while the job is still queued.
#   --scenario all               Run the checkpoint sequence in one invocation.
#   --billing zero_cost          Submit the zero-cost fixture plan (default).
#   --billing paid               Submit the seeded paid plan (running scenarios).
#   --interrupt worker           Hard-kill and restart celery-worker (default).
#   --interrupt broker           Restart redis, then restart celery-worker.
#   --evidence-dir <dir>         Write one JSON evidence file per scenario.
#   --dry-run                    Validate the engine, stack, login and gates only.
#   --start                      Start an already-built disposable stack and wait.
#   --build                      Build the stack images, then start and wait.
#   --stop                       Stop the disposable stack after the drill.
#   -h, --help                   Show this help.
#
# Environment:
#   BASE_URL                    Stack origin (default: http://127.0.0.1:8080)
#   TEST_ADMIN_USERNAME         Admin login user (default: admin)
#   TEST_ADMIN_PASSWORD         Admin password (default: admin123)
#   E2E_RUNTIME_IMAGE           Seeded local fixture image (default:
#                               nukelab-e2e-runtime:a)
#   CONTAINER_ENGINE            docker (default) or an explicit engine binary
#   JOBS_DRILL_TIMEOUT_SECONDS  Terminal deadline (default: 300)
#   JOBS_DRILL_POLL_SECONDS     API terminal poll interval (default: 1)
#   JOBS_DRILL_WATCH_SECONDS    Checkpoint poll interval (default: 0.05)
#   JOBS_DRILL_EVIDENCE_DIR     Same as --evidence-dir
#   JOBS_DRILL_SOURCE_COMMIT    Source SHA when running an archive checkout
#
# Example (disposable host or CI runner):
#   ./scripts/ci/jobs-drill.sh --build --stop
#   ./scripts/ci/jobs-drill.sh --scenario created --interrupt worker
#   ./scripts/ci/jobs-drill.sh --scenario running --billing paid
#   ./scripts/ci/jobs-drill.sh --scenario all --evidence-dir /tmp/jobs-evidence

set -euo pipefail
set -E

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" > /dev/null 2>&1 && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." > /dev/null 2>&1 && pwd)"
# DIR is consumed by scripts/lib.sh when it defines shared paths.
# shellcheck disable=SC2034
DIR="$REPO_ROOT"
cd "$REPO_ROOT"

# shellcheck source=scripts/lib.sh
source "$REPO_ROOT/scripts/lib.sh"

BASE_URL="${BASE_URL:-http://127.0.0.1:8080}"
ADMIN_USERNAME="${TEST_ADMIN_USERNAME:-admin}"
ADMIN_PASSWORD="${TEST_ADMIN_PASSWORD:-admin123}"
RUNTIME_IMAGE="${E2E_RUNTIME_IMAGE:-nukelab-e2e-runtime:a}"
DRILL_TIMEOUT_SECONDS="${JOBS_DRILL_TIMEOUT_SECONDS:-300}"
POLL_INTERVAL_SECONDS="${JOBS_DRILL_POLL_SECONDS:-1}"
WATCH_INTERVAL_SECONDS="${JOBS_DRILL_WATCH_SECONDS:-0.05}"
ENGINE="${CONTAINER_ENGINE:-docker}"

# backend/app/services/admission_service.py: ADMISSION_LOCK_KEY = 0x4E554B454C4142.
# The drill only takes this lock on a disposable stack to stop the runtime at a
# known checkpoint. The worker always takes it again before create/persist, so
# every gate transition is observable in PostgreSQL.
ADMISSION_LOCK_KEY=22048829956964674
ADMISSION_LOCK_CLASSID=5133643
ADMISSION_LOCK_OBJID=1162625346

DRY_RUN=false
START_STACK=false
BUILD_STACK=false
STOP_STACK=false
INTERRUPT_TARGET="worker"
SCENARIO="running"
BILLING="zero_cost"
EVIDENCE_DIR="${JOBS_DRILL_EVIDENCE_DIR:-}"
SOURCE_COMMIT="${JOBS_DRILL_SOURCE_COMMIT:-$(git rev-parse HEAD 2> /dev/null || echo unknown)}"
ZERO_COST_SCENARIOS=(running reserved helper_present prepared created start_requested post_execution watchdog before_admission)

TMP_DIR=""
EVENTS_PID=""
EVENTS_FILE=""
ADMIN_TOKEN=""
VOLUME_ID=""
VOLUME_NAME=""
JOB_ID=""
JOB_KEY=""
JOB_BODY=""
CONTAINER_ID=""
PLAN_ID=""
PAID_PLAN_ID=""
PAID_RATE_PER_HOUR=""
ENVIRONMENT_ID=""
REVISION_ID=""
STAMP=""
PG_USER=""
PG_DB=""
HTTP_STATUS=""
HTTP_BODY=""
SUBMIT_AT_MS=0
RUNNING_AT_MS=0
INTERRUPT_AT_MS=0
TERMINAL_AT_MS=0
WORKER_INTERRUPTED=false
BEAT_INTERRUPTED=false
REDIS_INTERRUPTED=false
PREP_IMAGE=""
HELPER_ID=""
ACTIVE_LABEL=""
GATE_ACTIVE=false
GATE_FIFO=""
GATE_PID=""
STATE_AT_INTERRUPT=""
DB_STATE=""
DB_RESERVED=""
DB_RESERVED_AT=""
DB_CREATE_AT=""
DB_START_AT=""
DB_CONTAINER=""
DB_STARTED_AT=""
DB_RESULT_AT=""
DB_OUTCOME=""
DB_EXIT=""
DB_BILLING=""
DB_AUTHORIZED=""
DB_CHARGED=""
DB_RATE=""
DB_MAX_RUNTIME=""
DB_TXN=""
DB_BILLING_STATE=""
DB_CLEANUP=""
DB_REASON=""
DB_GUARDS=""
DB_GUARD_STATE=""
DB_GUARD_COMPLETED=""
DB_GUARD_KIND=""
DB_HOLD_STATE=""
DB_HOLD_AMOUNT=""
DB_HOLD_CHARGED=""
DB_HOLD_UNPAID=""
DB_HOLD_TXN=""
DB_HOLD_SETTLED_AT=""
DB_USAGE_COUNT=""
DB_USAGE_AMOUNT=""
DB_USAGE_BALANCE=""
DB_USAGE_REFUND=""
DB_BALANCE=""
DB_NEGATIVE_BALANCE_TXNS=""
DB_NEGATIVE_TRANSACTIONS=""
DB_UNEXPECTED_NEGATIVE=""
EVENT_CREATES=""
EVENT_STARTS=""
EVENT_DIES=""
EVENT_DESTROYS=""

usage() {
    cat <<- EOF
${BOLD}Usage:${RESET} scripts/ci/jobs-drill.sh [options]

Run the opt-in batch-job interruption drill against a dedicated disposable stack.

${BOLD}Scenarios:${RESET}
  running           Interrupt after the job reaches running (default).
  reserved          Interrupt after admission, before preparation/create.
  helper_present    Interrupt while the preparation helper is running.
  prepared          Interrupt after the helper exits, before create.
  created           Interrupt after create, before start.
  start_requested   Interrupt after the observed start.
  missing_start     Retain a paid hold after losing start evidence.
  watchdog          Leave the controller offline through the deadline.
  post_execution    Interrupt after exit, before terminal recording.
  before_admission  Broker loss while the job is still queued.
  all               Run the checkpoint sequence in one invocation.

${BOLD}Options:${RESET}
  --scenario <name>     Scenario to run (default: ${SCENARIO}).
  --checkpoint <name>   Alias for --scenario.
  --billing zero_cost   Submit the zero-cost fixture plan (default).
  --billing paid        Submit the seeded paid plan (running only).
  --interrupt worker    Hard-kill and restart celery-worker (default).
  --interrupt broker    Restart redis, then restart celery-worker.
  --evidence-dir <dir>  Write one JSON evidence file per scenario.
  --dry-run             Validate engine, stack, login and job gates only.
  --start               Start an already-built disposable stack and wait.
  --build               Build the stack images, then start and wait.
  --stop                Stop the disposable stack after the drill.
  -h, --help            Show this help.

${BOLD}Environment:${RESET}
  BASE_URL                    Stack origin (default: ${BASE_URL})
  TEST_ADMIN_USERNAME         Admin login user (default: ${ADMIN_USERNAME})
  TEST_ADMIN_PASSWORD         Admin password
  E2E_RUNTIME_IMAGE           Seeded local fixture image (default: ${RUNTIME_IMAGE})
  CONTAINER_ENGINE            Engine binary (default: docker)
  JOBS_DRILL_TIMEOUT_SECONDS  Terminal deadline (default: ${DRILL_TIMEOUT_SECONDS})
  JOBS_DRILL_POLL_SECONDS     API terminal poll interval (default: ${POLL_INTERVAL_SECONDS})
  JOBS_DRILL_WATCH_SECONDS    Checkpoint poll interval (default: ${WATCH_INTERVAL_SECONDS})
  JOBS_DRILL_EVIDENCE_DIR     Same as --evidence-dir
  JOBS_DRILL_SOURCE_COMMIT    Source SHA when running an archive checkout

${BOLD}Examples:${RESET}
  ./scripts/ci/jobs-drill.sh --build --stop
  ./scripts/ci/jobs-drill.sh --interrupt broker
  ./scripts/ci/jobs-drill.sh --scenario created
  ./scripts/ci/jobs-drill.sh --scenario running --billing paid
EOF
}

_slug() {
    printf '%s' "$1" | tr '_' '-'
}

_scenario_label() {
    local scenario="$1"
    local billing="$2"
    if [ "$billing" = "paid" ]; then
        printf '%s-paid' "$(_slug "$scenario")"
    else
        printf '%s' "$(_slug "$scenario")"
    fi
}

_cleanup() {
    local status=$?
    set +e
    _stop_events

    if [ "$GATE_ACTIVE" = true ] || [ -n "$GATE_PID" ]; then
        _gate_stop
    fi

    if [ "$REDIS_INTERRUPTED" = true ]; then
        _start_redis
    fi

    if [ "$DRY_RUN" = false ] && [ "$STOP_STACK" = false ]; then
        _ensure_worker_running
    fi

    if [ "$DRY_RUN" = false ] && [ -n "$ADMIN_TOKEN" ] && [ -n "$JOB_ID" ]; then
        _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN" || true
        if [ "$HTTP_STATUS" = "200" ]; then
            local job_state=""
            job_state="$(_json_path "$HTTP_BODY" state || true)"
            if [ "$status" -ne 0 ] && [ -n "$ACTIVE_LABEL" ]; then
                _write_evidence "${ACTIVE_LABEL}-failure" \
                    "commit=${SOURCE_COMMIT}" \
                    "job=${JOB_ID}" \
                    "observed_state=${job_state}" \
                    "reason_code=$(_json_path "$HTTP_BODY" reason_code || true)" \
                    "guard_state=$(_db_scalar "SELECT state FROM volume_operations WHERE operation_id = '${JOB_ID}'" || true)" \
                    "hold_state=$(_db_scalar "SELECT state FROM credit_holds WHERE job_id = '${JOB_ID}'" || true)" \
                    "failed=true"
            fi
            case "$job_state" in
                queued | starting | running | cancelling)
                    warn "Cancelling drill job ${JOB_ID} during cleanup"
                    _api POST "/api/jobs/${JOB_ID}/cancel" "$ADMIN_TOKEN" "" || true
                    _wait_job_state "succeeded failed cancelled timed_out expired" 90 > /dev/null 2>&1 || true
                    _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN" || true
                    if [ "$HTTP_STATUS" = "200" ] && [ "$(_json_path "$HTTP_BODY" state)" = "recovery_required" ]; then
                        warn "Purging retained recovery drill job ${JOB_ID} during cleanup"
                        _remove_job_containers || true
                        _purge_job || true
                    fi
                    ;;
                recovery_required)
                    warn "Purging retained recovery drill job ${JOB_ID} during cleanup"
                    _remove_job_containers || true
                    _purge_job || true
                    ;;
            esac
        fi
    fi
    if [ "$DRY_RUN" = false ] && [ -n "$VOLUME_ID" ] && [ -n "$ADMIN_TOKEN" ]; then
        _delete_volume || warn "Drill volume ${VOLUME_ID} was not removed; the disposable stack owns it"
    fi
    if [ -n "$PREP_IMAGE" ]; then
        "$ENGINE" image rm "$PREP_IMAGE" > /dev/null 2>&1 || true
    fi
    if [ -n "$TMP_DIR" ] && [ -d "$TMP_DIR" ]; then
        rm -rf "$TMP_DIR"
    fi
    if [ "$STOP_STACK" = true ] && [ "$DRY_RUN" = false ]; then
        ./scripts/ci/e2e-stack.sh stop || warn "Stack stop reported an error"
    fi
    exit "$status"
}

_api() {
    local method="$1"
    local path="$2"
    local token="${3:-}"
    local data="${4:-}"
    local -a args=(--silent --show-error --max-time 60 --request "$method")
    args+=(--header "Accept: application/json")
    if [ -n "$token" ]; then
        args+=(--header "Authorization: Bearer ${token}")
    fi
    if [ -n "$data" ]; then
        args+=(--header "Content-Type: application/json" --data "$data")
    fi
    local response=""
    response="$(curl "${args[@]}" --write-out $'\n%{http_code}' "${BASE_URL}${path}")"
    HTTP_STATUS="${response##*$'\n'}"
    HTTP_BODY="${response%$'\n'*}"
}

_json_path() {
    python3 -c '
import json
import sys

value = json.loads(sys.argv[1])
try:
    for part in sys.argv[2].split("."):
        value = value[part] if isinstance(value, dict) else value[int(part)]
except (KeyError, IndexError, TypeError):
    print("")
    raise SystemExit(0)
if value is None:
    print("")
elif isinstance(value, bool):
    print("true" if value else "false")
else:
    print(value)
' "$1" "$2"
}

_now_ms() {
    date -u +%s%3N
}

_assert_eq() {
    local label="$1"
    local actual="$2"
    local expected="$3"
    if [ "$actual" != "$expected" ]; then
        die "${label}: expected '${expected}', got '${actual}'"
    fi
}

_assert_nonempty() {
    local label="$1"
    local value="$2"
    if [ -z "$value" ]; then
        die "${label}: expected a non-empty value"
    fi
}

_assert_integer() {
    local label="$1"
    local value="$2"
    if ! [[ "$value" =~ ^[0-9]+$ ]]; then
        die "${label}: expected a non-negative integer, got '${value}'"
    fi
}

_require_engine() {
    if ! command -v "$ENGINE" > /dev/null 2>&1; then
        die "Container engine '${ENGINE}' is not installed"
    fi
    if ! "$ENGINE" version --format '{{.Server.Version}}' > /dev/null 2>&1; then
        die "Container engine '${ENGINE}' is not reachable"
    fi
}

_require_running_container() {
    local name="$1"
    local running=""
    running="$("$ENGINE" inspect --format '{{.State.Running}}' "$name" 2> /dev/null || true)"
    if [ "$running" != "true" ]; then
        die "Container ${name} is not running; start the disposable stack first"
    fi
}

_login() {
    local login=""
    login="$(
        curl --silent --show-error --max-time 30 \
            --request POST \
            --header 'Content-Type: application/x-www-form-urlencoded' \
            --data-urlencode "username=${ADMIN_USERNAME}" \
            --data-urlencode "password=${ADMIN_PASSWORD}" \
            "${BASE_URL}/api/auth/login"
    )"
    ADMIN_TOKEN="$(_json_path "$login" access_token)"
    _assert_nonempty "admin login" "$ADMIN_TOKEN"
}

_preflight() {
    step "Preflight"
    _require_engine
    _require_running_container nukelab-postgres
    _require_running_container nukelab-redis
    _require_running_container nukelab-backend
    _require_running_container nukelab-celery-worker
    _require_running_container nukelab-celery-beat

    _login

    _api GET "/api/jobs/capabilities" "$ADMIN_TOKEN"
    _assert_eq "job capabilities status" "$HTTP_STATUS" "200"
    _assert_eq "job submission enabled" "$(_json_path "$HTTP_BODY" enabled)" "true"
    _assert_eq "job submission allowed" "$(_json_path "$HTTP_BODY" can_submit)" "true"
    case "$(_json_path "$HTTP_BODY" billing_mode)" in
        zero_cost | paid) ;;
        *) die "job billing mode: expected zero_cost or paid" ;;
    esac
    if [ "$BILLING" = "paid" ] || [ "$SCENARIO" = "missing_start" ]; then
        _assert_eq "paid job capability" "$(_json_path "$HTTP_BODY" billing_mode)" "paid"
    fi

    PG_USER="$("$ENGINE" exec nukelab-postgres printenv POSTGRES_USER)"
    PG_DB="$("$ENGINE" exec nukelab-postgres printenv POSTGRES_DB)"
    _assert_nonempty "postgres user" "$PG_USER"
    _assert_nonempty "postgres database" "$PG_DB"

    local lock_key=""
    if ! lock_key="$(
        "$ENGINE" exec nukelab-backend python -c \
            'from app.services.admission_service import ADMISSION_LOCK_KEY; print(ADMISSION_LOCK_KEY)'
    )"; then
        die "Could not resolve the admission lock key from the backend image"
    fi
    _assert_nonempty "admission lock key" "$lock_key"
    if ! [[ "$lock_key" =~ ^[0-9]+$ ]]; then
        die "admission lock key is not an integer"
    fi
    ADMISSION_LOCK_KEY="$lock_key"
    ADMISSION_LOCK_CLASSID=$((ADMISSION_LOCK_KEY >> 32))
    ADMISSION_LOCK_OBJID=$((ADMISSION_LOCK_KEY & 4294967295))

    local image_id=""
    image_id="$(image_identity)"
    if [ "$image_id" = "missing" ]; then
        die "Runtime fixture image ${RUNTIME_IMAGE} is not available locally"
    fi
    log "Preflight passed: engine=$("$ENGINE" version --format '{{.Server.Version}}') image=${image_id}"
}

image_identity() {
    "$ENGINE" image inspect --format '{{.Id}}' "$RUNTIME_IMAGE" 2> /dev/null || echo "missing"
}

_seed_fixture() {
    step "Seeding the disposable job fixture"
    local output=""
    output="$(
        "$ENGINE" exec -i \
            -e NUKELAB_JOBS_SEED_ALLOW=1 \
            -e "TEST_ADMIN_USERNAME=${ADMIN_USERNAME}" \
            -e "E2E_RUNTIME_IMAGE=${RUNTIME_IMAGE}" \
            nukelab-backend python - < "$REPO_ROOT/scripts/ci/seed-jobs-fixture.py"
    )"
    _assert_eq "seed result" "$(_json_path "$output" ok)" "true"
    PLAN_ID="$(_json_path "$output" plan_id)"
    PAID_PLAN_ID="$(_json_path "$output" paid_plan_id)"
    PAID_RATE_PER_HOUR="$(_json_path "$output" paid_rate_per_hour)"
    ENVIRONMENT_ID="$(_json_path "$output" environment_id)"
    REVISION_ID="$(_json_path "$output" revision_id)"
    _assert_nonempty "seed plan" "$PLAN_ID"
    _assert_nonempty "seed paid plan" "$PAID_PLAN_ID"
    _assert_nonempty "seed paid rate" "$PAID_RATE_PER_HOUR"
    _assert_nonempty "seed environment" "$ENVIRONMENT_ID"
    _assert_nonempty "seed revision" "$REVISION_ID"
    log "Seeded plan=${PLAN_ID} paid_plan=${PAID_PLAN_ID} environment=${ENVIRONMENT_ID} revision=${REVISION_ID}"
}

_create_volume() {
    local label="$1"
    step "Creating a private drill volume for ${label}"
    local body=""
    body="$(printf '{"display_name":"Jobs drill %s %s","description":"Disposable interruption drill volume","max_size_bytes":67108864}' "$label" "$STAMP")"
    _api POST "/api/volumes/" "$ADMIN_TOKEN" "$body"
    _assert_eq "volume create status" "$HTTP_STATUS" "201"
    VOLUME_ID="$(_json_path "$HTTP_BODY" id)"
    VOLUME_NAME="$(_json_path "$HTTP_BODY" name)"
    _assert_nonempty "volume id" "$VOLUME_ID"
    _assert_nonempty "volume name" "$VOLUME_NAME"

    "$ENGINE" run --rm --network none --user 0:0 \
        -v "${VOLUME_NAME}:/work" --entrypoint /bin/chmod \
        "$RUNTIME_IMAGE" 0777 /work > /dev/null
    "$ENGINE" run --rm --network none --user 65532:65532 \
        -v "${VOLUME_NAME}:/work" --entrypoint /bin/sh \
        "$RUNTIME_IMAGE" -c "printf 'jobs-drill-input-%s' '${STAMP}' > /work/input.txt" > /dev/null
}

_start_events() {
    EVENTS_FILE="${TMP_DIR}/events.jsonl"
    "$ENGINE" events \
        --filter type=container \
        --filter 'label=nukelab.managed=true' \
        --format '{{json .}}' > "$EVENTS_FILE" 2> /dev/null &
    EVENTS_PID=$!
    sleep 1
    if ! kill -0 "$EVENTS_PID" 2> /dev/null; then
        die "Container event capture did not start"
    fi
}

_stop_events() {
    if [ -n "$EVENTS_PID" ]; then
        kill "$EVENTS_PID" 2> /dev/null || true
        wait "$EVENTS_PID" 2> /dev/null || true
        EVENTS_PID=""
    fi
}

_submit_job() {
    local label="$1"
    local plan_id="$2"
    local max_runtime="$3"
    local argv_json="$4"
    step "Submitting one real job for ${label}"
    SUBMIT_AT_MS="$(_now_ms)"
    JOB_KEY="jobs-drill-${label}-${STAMP}"
    JOB_BODY="$(
        cat <<- EOF
{"name":"jobs-drill-${label}-${STAMP}","revision_id":"${REVISION_ID}","plan_id":"${plan_id}","volume_id":"${VOLUME_ID}","argv":${argv_json},"max_runtime_seconds":${max_runtime}}
EOF
    )"
    local response=""
    response="$(
        curl --silent --show-error --max-time 60 \
            --request POST \
            --header "Authorization: Bearer ${ADMIN_TOKEN}" \
            --header 'Content-Type: application/json' \
            --header "Idempotency-Key: ${JOB_KEY}" \
            --data "$JOB_BODY" \
            --write-out $'\n%{http_code}' \
            "${BASE_URL}/api/jobs"
    )"
    HTTP_STATUS="${response##*$'\n'}"
    HTTP_BODY="${response%$'\n'*}"
    _assert_eq "job submit status" "$HTTP_STATUS" "202"
    JOB_ID="$(_json_path "$HTTP_BODY" id)"
    _assert_nonempty "job id" "$JOB_ID"
    _assert_eq "submitted job state" "$(_json_path "$HTTP_BODY" state)" "queued"
    log "Submitted job ${JOB_ID}"
}

_wait_job_state() {
    local wanted="$1"
    local timeout="${2:-$DRILL_TIMEOUT_SECONDS}"
    local deadline=$((SECONDS + timeout))
    local job_state=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN"
        if [ "$HTTP_STATUS" = "200" ]; then
            job_state="$(_json_path "$HTTP_BODY" state)"
            case " ${wanted} " in
                *" ${job_state} "*)
                    return 0
                    ;;
            esac
            case "$job_state" in
                failed | cancelled | timed_out | expired | recovery_required)
                    return 1
                    ;;
            esac
        fi
        sleep "$POLL_INTERVAL_SECONDS"
    done
    return 1
}

_wait_terminal_result() {
    local timeout="${1:-$DRILL_TIMEOUT_SECONDS}"
    local deadline=$((SECONDS + timeout))
    local job_state=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN"
        if [ "$HTTP_STATUS" = "200" ]; then
            job_state="$(_json_path "$HTTP_BODY" state)"
            case "$job_state" in
                succeeded | failed | cancelled | timed_out | expired)
                    return 0
                    ;;
            esac
        fi
        sleep "$POLL_INTERVAL_SECONDS"
    done
    return 1
}

_wait_container_running() {
    local name="$1"
    local timeout="${2:-120}"
    local deadline=$((SECONDS + timeout))
    local running=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        running="$("$ENGINE" inspect --format '{{.State.Running}}' "$name" 2> /dev/null || true)"
        if [ "$running" = "true" ]; then
            return 0
        fi
        sleep 1
    done
    return 1
}

_wait_container_stopped() {
    local name="$1"
    local timeout="${2:-60}"
    local deadline=$((SECONDS + timeout))
    local running=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        running="$("$ENGINE" inspect --format '{{.State.Running}}' "$name" 2> /dev/null || true)"
        if [ "$running" != "true" ]; then
            return 0
        fi
        sleep 0.2
    done
    return 1
}

_wait_redis_ready() {
    local deadline=$((SECONDS + 120))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if "$ENGINE" exec nukelab-redis redis-cli ping 2> /dev/null | grep -q PONG; then
            return 0
        fi
        sleep 1
    done
    return 1
}

_worker_running() {
    local running=""
    running="$("$ENGINE" inspect --format '{{.State.Running}}' nukelab-celery-worker 2> /dev/null || true)"
    [ "$running" = "true" ]
}

_ensure_worker_running() {
    if [ "$WORKER_INTERRUPTED" = true ] || ! _worker_running; then
        "$ENGINE" start nukelab-celery-worker > /dev/null 2>&1 || true
        _wait_container_running nukelab-celery-worker 120 \
            || warn "celery-worker did not restart during cleanup"
        WORKER_INTERRUPTED=false
    fi
    if [ "$BEAT_INTERRUPTED" = true ] && [ "$STOP_STACK" = false ]; then
        "$ENGINE" start nukelab-celery-beat > /dev/null 2>&1 || true
        _wait_container_running nukelab-celery-beat 120 \
            || warn "celery-beat did not restart during cleanup"
        BEAT_INTERRUPTED=false
    fi
}

_stop_beat() {
    step "Stopping celery-beat so only the controlled runtime task runs"
    "$ENGINE" stop --time 5 nukelab-celery-beat > /dev/null
    _wait_container_stopped nukelab-celery-beat 60 || die "celery-beat did not stop"
    BEAT_INTERRUPTED=true
}

_start_beat() {
    "$ENGINE" start nukelab-celery-beat > /dev/null
    _wait_container_running nukelab-celery-beat 120 \
        || die "celery-beat did not start"
    BEAT_INTERRUPTED=false
}

_reset_broker() {
    step "Restarting redis to clear queued worker and scheduler tasks"
    "$ENGINE" restart --time 1 nukelab-redis > /dev/null
    _wait_redis_ready || die "redis did not become ready after the controlled reset"
    sleep 1
}

_stop_redis() {
    REDIS_INTERRUPTED=true
    "$ENGINE" stop --time 1 nukelab-redis > /dev/null
    _wait_container_stopped nukelab-redis 60 || die "redis did not stop"
}

_start_redis() {
    "$ENGINE" start nukelab-redis > /dev/null
    _wait_redis_ready || die "redis did not become ready after the interruption"
    REDIS_INTERRUPTED=false
}

_stop_worker() {
    step "Stopping celery-worker for controlled admission"
    "$ENGINE" stop --time 5 nukelab-celery-worker > /dev/null
    _wait_container_stopped nukelab-celery-worker 60 || die "celery-worker did not stop"
    WORKER_INTERRUPTED=true
}

_start_worker() {
    "$ENGINE" start nukelab-celery-worker > /dev/null
    _wait_container_running nukelab-celery-worker 120 \
        || die "celery-worker did not start"
    WORKER_INTERRUPTED=false
}

_stop_worker_for_checkpoint() {
    step "Hard-killing celery-worker at the recorded checkpoint"
    "$ENGINE" stop --signal KILL --time 0 nukelab-celery-worker > /dev/null
    _wait_container_stopped nukelab-celery-worker 60 \
        || die "celery-worker did not stop at the recorded checkpoint"
    _assert_eq "interrupted worker exit" "$("$ENGINE" inspect --format '{{.State.ExitCode}}' nukelab-celery-worker)" "137"
    WORKER_INTERRUPTED=true
}

_find_job_container() {
    local -a ids=()
    local id=""
    while IFS= read -r id; do
        [ -n "$id" ] && ids+=("$id")
    done < <(
        "$ENGINE" ps -a --no-trunc \
            --filter "label=nukelab.job.id=${JOB_ID}" \
            --format '{{.ID}}'
    )
    if [ ${#ids[@]} -ne 1 ]; then
        die "Expected exactly one workload container for job ${JOB_ID}, found ${#ids[@]}"
    fi
    CONTAINER_ID="${ids[0]}"
}

_wait_job_container_exists() {
    local timeout="${1:-90}"
    local deadline=$((SECONDS + timeout))
    local -a ids=()
    local id=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        ids=()
        while IFS= read -r id; do
            [ -n "$id" ] && ids+=("$id")
        done < <(
            "$ENGINE" ps -a --no-trunc \
                --filter "label=nukelab.job.id=${JOB_ID}" \
                --format '{{.ID}}'
        )
        if [ ${#ids[@]} -gt 0 ]; then
            CONTAINER_ID="${ids[0]}"
            return 0
        fi
        sleep "$WATCH_INTERVAL_SECONDS"
    done
    return 1
}

_wait_job_container_running() {
    local timeout="${1:-90}"
    local deadline=$((SECONDS + timeout))
    local running=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        running="$("$ENGINE" inspect --format '{{.State.Running}}' "${CONTAINER_ID}" 2> /dev/null || true)"
        if [ "$running" = "true" ]; then
            return 0
        fi
        sleep "$WATCH_INTERVAL_SECONDS"
    done
    return 1
}

_wait_job_container_exited() {
    local timeout="${1:-120}"
    local deadline=$((SECONDS + timeout))
    local running=""
    local finished=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        running="$("$ENGINE" inspect --format '{{.State.Running}}' "${CONTAINER_ID}" 2> /dev/null || true)"
        finished="$("$ENGINE" inspect --format '{{.State.FinishedAt}}' "${CONTAINER_ID}" 2> /dev/null || true)"
        if [ "$running" = "false" ] && [ -n "$finished" ] && [[ "$finished" != 0001-* ]]; then
            return 0
        fi
        sleep "$WATCH_INTERVAL_SECONDS"
    done
    return 1
}

_interrupt() {
    step "Interrupting ${INTERRUPT_TARGET}"
    INTERRUPT_AT_MS="$(_now_ms)"
    case "$INTERRUPT_TARGET" in
        worker)
            "$ENGINE" kill nukelab-celery-worker > /dev/null
            WORKER_INTERRUPTED=true
            sleep 2
            "$ENGINE" start nukelab-celery-worker > /dev/null 2>&1 || true
            _wait_container_running nukelab-celery-worker \
                || die "celery-worker did not restart"
            WORKER_INTERRUPTED=false
            ;;
        broker)
            "$ENGINE" restart --time 1 nukelab-redis > /dev/null
            _wait_redis_ready || die "redis did not become ready after restart"
            "$ENGINE" restart --time 1 nukelab-celery-worker > /dev/null
            WORKER_INTERRUPTED=true
            _wait_container_running nukelab-celery-worker \
                || die "celery-worker did not reconnect after the broker restart"
            WORKER_INTERRUPTED=false
            ;;
        *)
            die "Unsupported interrupt target: ${INTERRUPT_TARGET}"
            ;;
    esac
    log "Restarted ${INTERRUPT_TARGET}; waiting for the durable monitor to settle the job"
}

_db_scalar() {
    "$ENGINE" exec nukelab-postgres \
        psql -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 -tAc "$1"
}

_db_exec() {
    "$ENGINE" exec -i nukelab-postgres \
        psql -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 -q -c "$1" > /dev/null
}

_wait_cleanup() {
    local deadline=$((SECONDS + 90))
    local cleanup=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        cleanup="$(_db_scalar "SELECT cleanup_state FROM batch_jobs WHERE id = '${JOB_ID}'")"
        if [ "$cleanup" = "complete" ]; then
            return 0
        fi
        sleep 1
    done
    return 1
}

_events_summary() {
    python3 - "$EVENTS_FILE" "$JOB_ID" << 'PY'
import json
import sys

path, job_id = sys.argv[1], sys.argv[2]
create_ids = set()
start_ids = set()
create = 0
start = 0
die = 0
destroy = 0
helper = {"create": 0, "start": 0, "die": 0, "destroy": 0}
with open(path, encoding="utf-8") as handle:
    for line in handle:
        line = line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        actor = event.get("Actor") or {}
        attributes = actor.get("Attributes") or {}
        action = event.get("Action")
        if attributes.get("nukelab.batch.prep") == job_id:
            if action in helper:
                helper[action] += 1
            continue
        event_job_id = attributes.get("nukelab.job.id")
        if not event_job_id:
            name = (attributes.get("name") or "").lstrip("/")
            prefix = "nukelab-job-"
            if name.startswith(prefix):
                event_job_id = name[len(prefix) :]
        if event_job_id != job_id:
            continue
        actor_id = actor.get("ID")
        if action == "create":
            create += 1
            create_ids.add(actor_id)
        elif action == "start":
            start += 1
            start_ids.add(actor_id)
        elif action == "die":
            die += 1
        elif action == "destroy":
            destroy += 1
print(
    json.dumps(
        {
            "create": create,
            "start": start,
            "die": die,
            "destroy": destroy,
            "helper": helper,
            "create_ids": sorted(value for value in create_ids if value),
            "start_ids": sorted(value for value in start_ids if value),
        },
        sort_keys=True,
    )
)
PY
}

_job_facts() {
    local row=""
    row="$(
        _db_scalar "SELECT j.state || '|' || j.reservation_active::text || '|' || coalesce(j.reserved_at::text, '') || '|' || coalesce(j.create_requested_at::text, '') || '|' || coalesce(j.start_requested_at::text, '') || '|' || coalesce(j.container_id, '') || '|' || coalesce(j.started_at::text, '') || '|' || coalesce(j.result_recorded_at::text, '') || '|' || coalesce(j.outcome_code, '') || '|' || coalesce(j.exit_code::text, '') || '|' || j.billing_mode || '|' || j.authorized_credits::text || '|' || j.charged_credits::text || '|' || coalesce(j.billing_transaction_id::text, '') || '|' || j.billing_state || '|' || j.cleanup_state || '|' || coalesce(j.reason_code, '') FROM batch_jobs j WHERE j.id = '${JOB_ID}'"
    )"
    _assert_nonempty "database job row" "$row"
    IFS='|' read -r DB_STATE DB_RESERVED DB_RESERVED_AT DB_CREATE_AT DB_START_AT DB_CONTAINER DB_STARTED_AT DB_RESULT_AT DB_OUTCOME DB_EXIT DB_BILLING DB_AUTHORIZED DB_CHARGED DB_TXN DB_BILLING_STATE DB_CLEANUP DB_REASON <<< "$row"
    DB_RATE="$(
        _db_scalar "SELECT billing_rate_per_hour::text FROM batch_jobs WHERE id = '${JOB_ID}'"
    )"
    DB_MAX_RUNTIME="$(
        _db_scalar "SELECT max_runtime_seconds::text FROM batch_jobs WHERE id = '${JOB_ID}'"
    )"

    DB_GUARDS="$(
        _db_scalar "SELECT count(*) FROM volume_operations WHERE operation_id = '${JOB_ID}'"
    )"
    DB_GUARD_STATE="$(
        _db_scalar "SELECT coalesce((SELECT state FROM volume_operations WHERE operation_id = '${JOB_ID}'), '')"
    )"
    DB_GUARD_KIND="$(
        _db_scalar "SELECT coalesce((SELECT kind FROM volume_operations WHERE operation_id = '${JOB_ID}'), '')"
    )"
    DB_GUARD_COMPLETED="$(
        _db_scalar "SELECT coalesce((SELECT completed_at::text FROM volume_operations WHERE operation_id = '${JOB_ID}'), '')"
    )"

    DB_HOLD_STATE="$(
        _db_scalar "SELECT coalesce((SELECT state FROM credit_holds WHERE job_id = '${JOB_ID}'), '')"
    )"
    DB_HOLD_AMOUNT="$(
        _db_scalar "SELECT coalesce((SELECT amount::text FROM credit_holds WHERE job_id = '${JOB_ID}'), '')"
    )"
    DB_HOLD_CHARGED="$(
        _db_scalar "SELECT coalesce((SELECT charged_credits::text FROM credit_holds WHERE job_id = '${JOB_ID}'), '')"
    )"
    DB_HOLD_UNPAID="$(
        _db_scalar "SELECT coalesce((SELECT unpaid_credits::text FROM credit_holds WHERE job_id = '${JOB_ID}'), '')"
    )"
    DB_HOLD_TXN="$(
        _db_scalar "SELECT coalesce((SELECT transaction_id::text FROM credit_holds WHERE job_id = '${JOB_ID}'), '')"
    )"
    DB_HOLD_SETTLED_AT="$(
        _db_scalar "SELECT coalesce((SELECT settled_at::text FROM credit_holds WHERE job_id = '${JOB_ID}'), '')"
    )"
    DB_USAGE_COUNT="$(
        _db_scalar "SELECT count(*) FROM credit_transactions WHERE user_id = (SELECT user_id FROM batch_jobs WHERE id = '${JOB_ID}') AND type = 'batch_job_usage' AND meta->>'job_id' = '${JOB_ID}'"
    )"
    DB_USAGE_AMOUNT="$(
        _db_scalar "SELECT coalesce(min(amount)::text, '') FROM credit_transactions WHERE user_id = (SELECT user_id FROM batch_jobs WHERE id = '${JOB_ID}') AND type = 'batch_job_usage' AND meta->>'job_id' = '${JOB_ID}'"
    )"
    DB_USAGE_BALANCE="$(
        _db_scalar "SELECT coalesce(min(balance_after)::text, '') FROM credit_transactions WHERE user_id = (SELECT user_id FROM batch_jobs WHERE id = '${JOB_ID}') AND type = 'batch_job_usage' AND meta->>'job_id' = '${JOB_ID}'"
    )"
    DB_USAGE_REFUND="$(
        _db_scalar "SELECT coalesce(min(meta->>'refunded'), '') FROM credit_transactions WHERE user_id = (SELECT user_id FROM batch_jobs WHERE id = '${JOB_ID}') AND type = 'batch_job_usage' AND meta->>'job_id' = '${JOB_ID}'"
    )"
    DB_BALANCE="$(
        _db_scalar "SELECT coalesce((SELECT nuke_balance::text FROM users WHERE id = (SELECT user_id FROM batch_jobs WHERE id = '${JOB_ID}')), '')"
    )"
    DB_NEGATIVE_BALANCE_TXNS="$(
        _db_scalar "SELECT count(*) FROM credit_transactions WHERE user_id = (SELECT user_id FROM batch_jobs WHERE id = '${JOB_ID}') AND balance_after < 0 AND created_at >= (SELECT created_at FROM batch_jobs WHERE id = '${JOB_ID}')"
    )"
    DB_NEGATIVE_TRANSACTIONS="$(
        _db_scalar "SELECT count(*) FROM credit_transactions WHERE user_id = (SELECT user_id FROM batch_jobs WHERE id = '${JOB_ID}') AND amount < 0 AND created_at >= (SELECT created_at FROM batch_jobs WHERE id = '${JOB_ID}')"
    )"
    DB_UNEXPECTED_NEGATIVE="$(
        _db_scalar "SELECT count(*) FROM credit_transactions WHERE user_id = (SELECT user_id FROM batch_jobs WHERE id = '${JOB_ID}') AND amount < 0 AND created_at >= (SELECT created_at FROM batch_jobs WHERE id = '${JOB_ID}') AND NOT (type = 'batch_job_usage' AND meta->>'job_id' = '${JOB_ID}')"
    )"
}

_assert_zero_cost_billing() {
    _assert_eq "database billing mode" "$DB_BILLING" "zero_cost"
    _assert_eq "database authorized credits" "$DB_AUTHORIZED" "0"
    _assert_eq "database charged credits" "$DB_CHARGED" "0"
    _assert_eq "database billing transaction" "$DB_TXN" ""
    _assert_eq "database billing state" "$DB_BILLING_STATE" "none"
    _assert_eq "credit hold rows" "$DB_HOLD_STATE" ""
    _assert_eq "batch job usage ledger entries" "$DB_USAGE_COUNT" "0"
    _assert_eq "negative balance transactions" "$DB_NEGATIVE_BALANCE_TXNS" "0"
    _assert_eq "unexpected negative transactions" "$DB_UNEXPECTED_NEGATIVE" "0"
}

_assert_paid_billing() {
    _assert_eq "database billing mode" "$DB_BILLING" "paid"
    _assert_integer "authorized credits" "$DB_AUTHORIZED"
    _assert_integer "charged credits" "$DB_CHARGED"
    _assert_integer "billing rate" "$DB_RATE"
    _assert_integer "maximum runtime" "$DB_MAX_RUNTIME"
    _assert_eq "billing rate" "$DB_RATE" "$PAID_RATE_PER_HOUR"
    local expected_authorized=$(((DB_RATE * DB_MAX_RUNTIME + 3599) / 3600))
    if [ "$expected_authorized" -lt 1 ]; then
        expected_authorized=1
    fi
    _assert_eq "authorized credits" "$DB_AUTHORIZED" "$expected_authorized"
    _assert_eq "database billing state" "$DB_BILLING_STATE" "settled"
    _assert_nonempty "database billing transaction" "$DB_TXN"
    _assert_eq "credit hold state" "$DB_HOLD_STATE" "settled"
    _assert_eq "credit hold amount" "$DB_HOLD_AMOUNT" "$DB_AUTHORIZED"
    _assert_eq "credit hold charged" "$DB_HOLD_CHARGED" "$DB_CHARGED"
    _assert_eq "credit hold unpaid" "$DB_HOLD_UNPAID" "0"
    _assert_eq "credit hold transaction" "$DB_HOLD_TXN" "$DB_TXN"
    _assert_nonempty "credit hold settled timestamp" "$DB_HOLD_SETTLED_AT"
    _assert_eq "batch job usage ledger entries" "$DB_USAGE_COUNT" "1"
    _assert_eq "batch job usage ledger amount" "$DB_USAGE_AMOUNT" "-${DB_CHARGED}"
    _assert_eq "batch job usage ledger refund" "$DB_USAGE_REFUND" "$((DB_AUTHORIZED - DB_CHARGED))"
    _assert_integer "usage ledger balance" "$DB_USAGE_BALANCE"
    _assert_integer "user credit balance" "$DB_BALANCE"
    if [ "$DB_CHARGED" -lt 1 ] || [ "$DB_CHARGED" -gt "$DB_AUTHORIZED" ]; then
        die "paid settlement charged ${DB_CHARGED} outside authorized range 1..${DB_AUTHORIZED}"
    fi
    if [ "$DB_USAGE_BALANCE" -lt 0 ] || [ "$DB_BALANCE" -lt 0 ]; then
        die "paid settlement produced a negative credit balance"
    fi
    _assert_eq "negative balance transactions" "$DB_NEGATIVE_BALANCE_TXNS" "0"
    _assert_eq "negative credit transactions" "$DB_NEGATIVE_TRANSACTIONS" "1"
    _assert_eq "unexpected negative transactions" "$DB_UNEXPECTED_NEGATIVE" "0"
}

_remove_job_containers() {
    local -a ids=()
    local id=""
    while IFS= read -r id; do
        [ -n "$id" ] && ids+=("$id")
    done < <(
        {
            "$ENGINE" ps -aq --filter "label=nukelab.job.id=${JOB_ID}"
            "$ENGINE" ps -aq --filter "label=nukelab.batch.prep=${JOB_ID}"
        } 2> /dev/null | sort -u
    )
    if [ ${#ids[@]} -gt 0 ]; then
        "$ENGINE" rm -f "${ids[@]}" > /dev/null 2>&1 || true
    fi
    "$ENGINE" rm -f "nukelab-job-${JOB_ID}" "nukelab-job-prep-${JOB_ID}" \
        > /dev/null 2>&1 || true
}

_purge_job() {
    _db_exec "BEGIN; DELETE FROM volume_operations WHERE operation_id = '${JOB_ID}'; DELETE FROM credit_holds WHERE job_id = '${JOB_ID}'; DELETE FROM batch_job_logs WHERE job_id = '${JOB_ID}'; DELETE FROM batch_jobs WHERE id = '${JOB_ID}'; COMMIT;"
    local rows=""
    rows="$(_db_scalar "SELECT count(*) FROM batch_jobs WHERE id = '${JOB_ID}'")"
    [ "$rows" = "0" ]
}

_delete_volume() {
    local deadline=$((SECONDS + 60))
    while [ "$SECONDS" -lt "$deadline" ]; do
        _api DELETE "/api/volumes/${VOLUME_ID}" "$ADMIN_TOKEN"
        case "$HTTP_STATUS" in
            200 | 204 | 404)
                VOLUME_ID=""
                VOLUME_NAME=""
                return 0
                ;;
            409 | 400)
                sleep 2
                ;;
            *)
                return 1
                ;;
        esac
    done
    return 1
}

_cleanup_job_resources() {
    local disposition="$1"
    if [ "$disposition" = "purge" ]; then
        _remove_job_containers || true
        _purge_job
    else
        _wait_cleanup || die "Job ${JOB_ID} cleanup did not complete"
        local container_count=""
        container_count="$("$ENGINE" ps -a --filter "label=nukelab.job.id=${JOB_ID}" --format '{{.ID}}' | wc -l | tr -d ' ')"
        _assert_eq "remaining workload containers" "$container_count" "0"
    fi
    if [ -n "$VOLUME_ID" ]; then
        _delete_volume || warn "Drill volume ${VOLUME_ID} was not removed; the disposable stack will own it"
    fi
    JOB_ID=""
}

_evidence() {
    python3 - "$@" << 'PY'
import json
import sys

payload = {}
for item in sys.argv[1:]:
    key, _, value = item.partition("=")
    payload[key] = value
print(json.dumps(payload, sort_keys=True))
PY
}

_write_evidence() {
    local label="$1"
    shift
    local payload=""
    payload="$(_evidence "scope=jobs-drill-scenario" "label=${label}" "$@")"
    printf '%s\n' "$payload"
    if [ -n "$EVIDENCE_DIR" ]; then
        mkdir -p "$EVIDENCE_DIR"
        printf '%s\n' "$payload" > "${EVIDENCE_DIR}/${label}.json"
    fi
}

# ── Admission-lock checkpoint gate ─────────────────────────────────────────
#
# The production admission lock is the only checkpoint signal stable enough to
# interrupt created-before-start without a production pause hook. The gate holds
# that lock while the worker is stopped; when the worker starts it blocks on the
# lock at _checkpoint_create. Releasing and immediately re-requesting the lock
# lets the worker pass one checkpoint and then blocks it at the next one.

_gate_start() {
    if [ "$GATE_ACTIVE" = true ]; then
        return 0
    fi
    GATE_FIFO="${TMP_DIR}/admission-gate.fifo"
    mkfifo "$GATE_FIFO"
    (
        "$ENGINE" exec -i -e PGAPPNAME=jobs-drill-gate nukelab-postgres \
            psql -U "$PG_USER" -d "$PG_DB" -At -v ON_ERROR_STOP=1 < "$GATE_FIFO" \
            > /dev/null 2>&1
    ) &
    GATE_PID=$!
    exec 8> "$GATE_FIFO"
    GATE_ACTIVE=true
}

_gate_write() {
    if [ "$GATE_ACTIVE" != true ]; then
        die "Admission gate is not active"
    fi
    printf '%s\n' "$1" >&8
}

_gate_held() {
    local count=""
    count="$(
        _db_scalar "SELECT count(*) FROM pg_locks l JOIN pg_stat_activity a ON a.pid = l.pid WHERE l.locktype = 'advisory' AND l.classid = ${ADMISSION_LOCK_CLASSID} AND l.objid = ${ADMISSION_LOCK_OBJID} AND l.objsubid = 1 AND l.granted AND a.application_name = 'jobs-drill-gate'"
    )"
    [ "$count" = "1" ]
}

_gate_waiting() {
    local count=""
    count="$(
        _db_scalar "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = ${ADMISSION_LOCK_CLASSID} AND objid = ${ADMISSION_LOCK_OBJID} AND objsubid = 1 AND NOT granted"
    )"
    [ "$count" != "0" ]
}

_wait_gate_held() {
    local timeout="${1:-30}"
    local deadline=$((SECONDS + timeout))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if _gate_held; then
            return 0
        fi
        sleep "$WATCH_INTERVAL_SECONDS"
    done
    return 1
}

_wait_gate_waiting() {
    local timeout="${1:-90}"
    local deadline=$((SECONDS + timeout))
    while [ "$SECONDS" -lt "$deadline" ]; do
        if _gate_waiting; then
            return 0
        fi
        sleep "$WATCH_INTERVAL_SECONDS"
    done
    return 1
}

_gate_acquire() {
    _gate_write "SELECT pg_advisory_lock(${ADMISSION_LOCK_KEY});"
    _wait_gate_held 30 || die "Admission gate did not acquire the shared lock"
}

_gate_release_and_reacquire() {
    _gate_write "SELECT pg_advisory_unlock(${ADMISSION_LOCK_KEY}); SELECT pg_advisory_lock(${ADMISSION_LOCK_KEY});"
}

_gate_release() {
    _gate_write "SELECT pg_advisory_unlock(${ADMISSION_LOCK_KEY});"
}

_gate_stop() {
    if [ -n "$PG_USER" ] && [ -n "$PG_DB" ]; then
        _db_scalar "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE application_name = 'jobs-drill-gate'" \
            > /dev/null 2>&1 || true
    fi
    if [ "$GATE_ACTIVE" = true ]; then
        exec 8>&- 2> /dev/null || true
        GATE_ACTIVE=false
    fi
    if [ -n "$GATE_PID" ]; then
        kill "$GATE_PID" 2> /dev/null || true
        wait "$GATE_PID" 2> /dev/null || true
        GATE_PID=""
    fi
    if [ -n "$GATE_FIFO" ] && [ -e "$GATE_FIFO" ]; then
        rm -f "$GATE_FIFO" || true
    fi
    GATE_FIFO=""
}

_manual_dispatch() {
    step "Driving one admission cycle outside the stopped worker"
    local output=""
    if ! output="$(
        timeout 60 "$ENGINE" exec -i nukelab-backend timeout 55 python - << 'PY'
import asyncio
import json
import logging

logging.disable(logging.CRITICAL)


async def main():
    from app.container.factory import get_fresh_driver
    from app.db.session import AsyncSessionLocal
    from app.services.batch_job_dispatch_service import BatchJobDispatchService

    driver = await get_fresh_driver()
    try:
        async with AsyncSessionLocal() as db:
            report = await BatchJobDispatchService(db, driver).dispatch(limit=10)
        return {"ok": True, "report": report.as_dict()}
    finally:
        await driver.close()


try:
    print(json.dumps(asyncio.run(main()), sort_keys=True))
except Exception as exc:
    print(json.dumps({"ok": False, "error": type(exc).__name__}), sort_keys=True)
    raise SystemExit(1)
PY
    )"; then
        die "Manual dispatch failed: ${output:-no output}"
    fi
    _assert_eq "manual dispatch result" "$(_json_path "$output" ok)" "true"
    local admitted=""
    admitted="$(_json_path "$output" report.admitted)"
    _assert_nonempty "manual dispatch admitted count" "$admitted"
    if [ "$admitted" -lt 1 ]; then
        die "Manual dispatch admitted no job: ${output}"
    fi
    local enqueued=""
    enqueued="$(_json_path "$output" report.enqueued)"
    _assert_nonempty "manual dispatch enqueued count" "$enqueued"
    if [ "$enqueued" -lt 1 ]; then
        die "Manual dispatch admitted a job but enqueued no runtime task: ${output}"
    fi
    log "Manual dispatch admitted ${admitted} job(s) and enqueued ${enqueued} runtime task(s)"
}

_wait_reserved_checkpoint() {
    local timeout="${1:-90}"
    local deadline=$((SECONDS + timeout))
    local row=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        row="$(_db_scalar "SELECT state || '|' || reservation_active::text || '|' || coalesce(prepare_requested_at::text, '') || '|' || coalesce(create_requested_at::text, '') || '|' || coalesce(container_id, '') FROM batch_jobs WHERE id = '${JOB_ID}'")"
        if [ "$row" = "starting|true|||" ]; then
            return 0
        fi
        sleep "$WATCH_INTERVAL_SECONDS"
    done
    return 1
}

# ── Scenario runners ────────────────────────────────────────────────────────

_run_running_scenario() {
    local label="$1"
    local plan_id="$2"
    local billing="$3"
    local job_argv='["/bin/sh","-c","echo drill-started; sleep 45; printf drill-ok > /work/drill-output.txt"]'

    _create_volume "$label"
    _submit_job "$label" "$plan_id" 300 "$job_argv"

    _wait_job_state "running" 180 \
        || die "Job ${JOB_ID} did not reach running"
    RUNNING_AT_MS="$(_now_ms)"
    _find_job_container
    local state_before=""
    state_before="$(_json_path "$HTTP_BODY" state)"
    STATE_AT_INTERRUPT="$state_before"
    log "Job reached ${state_before} with container ${CONTAINER_ID}"

    if [ "$billing" = "paid" ]; then
        _job_facts
        _assert_eq "paid hold state while running" "$DB_HOLD_STATE" "held"
        _assert_nonempty "paid hold authorized amount" "$DB_HOLD_AMOUNT"
    fi

    _interrupt

    _wait_job_state "succeeded failed cancelled timed_out expired" "$DRILL_TIMEOUT_SECONDS" \
        || die "Job ${JOB_ID} did not reach a terminal state after the interruption"
    TERMINAL_AT_MS="$(_now_ms)"

    _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN"
    _assert_eq "final job status" "$HTTP_STATUS" "200"
    _assert_eq "final job state" "$(_json_path "$HTTP_BODY" state)" "succeeded"
    _assert_eq "final job outcome" "$(_json_path "$HTTP_BODY" result.outcome_code)" "succeeded"
    _assert_eq "final job exit code" "$(_json_path "$HTTP_BODY" result.exit_code)" "0"
    _assert_eq "final job billing mode" "$(_json_path "$HTTP_BODY" billing.mode)" "$billing"

    _wait_cleanup || die "Job ${JOB_ID} cleanup did not complete"
    _job_facts
    _assert_eq "job rows" "$(_db_scalar "SELECT count(*) FROM batch_jobs WHERE id = '${JOB_ID}'")" "1"
    _assert_eq "database job state" "$DB_STATE" "succeeded"
    _assert_eq "database outcome" "$DB_OUTCOME" "succeeded"
    _assert_eq "database exit code" "$DB_EXIT" "0"
    _assert_nonempty "database result timestamp" "$DB_RESULT_AT"
    _assert_eq "reservation released" "$DB_RESERVED" "false"
    _assert_eq "database cleanup state" "$DB_CLEANUP" "complete"
    _assert_nonempty "database container identity" "$DB_CONTAINER"
    _assert_eq "volume guard rows" "$DB_GUARDS" "1"
    _assert_eq "volume guard kind" "$DB_GUARD_KIND" "job_writer"
    _assert_eq "volume guard state" "$DB_GUARD_STATE" "succeeded"
    _assert_nonempty "volume guard completion" "$DB_GUARD_COMPLETED"
    if [ "$billing" = "paid" ]; then
        _assert_paid_billing
        _assert_eq "API authorized credits" "$(_json_path "$HTTP_BODY" billing.authorized)" "$DB_AUTHORIZED"
        _assert_eq "API charged credits" "$(_json_path "$HTTP_BODY" billing.charged)" "$DB_CHARGED"
        _assert_eq "API billing state" "$(_json_path "$HTTP_BODY" billing.state)" "$DB_BILLING_STATE"
    else
        _assert_zero_cost_billing
        _assert_eq "negative credit transactions" "$DB_NEGATIVE_TRANSACTIONS" "0"
    fi

    _stop_events
    sleep 0.5
    local event_summary=""
    local event_container=""
    local event_start_container=""
    event_summary="$(_events_summary)"
    EVENT_CREATES="$(_json_path "$event_summary" create)"
    EVENT_STARTS="$(_json_path "$event_summary" start)"
    _assert_eq "runtime create events" "$EVENT_CREATES" "1"
    _assert_eq "runtime start events" "$EVENT_STARTS" "1"
    event_container="$(
        python3 -c '
import json
import sys

print((json.loads(sys.argv[1]).get("create_ids") or [""])[0])
' "$event_summary"
    )"
    event_start_container="$(
        python3 -c '
import json
import sys

print((json.loads(sys.argv[1]).get("start_ids") or [""])[0])
' "$event_summary"
    )"
    _assert_eq "created runtime identity" "$event_container" "$DB_CONTAINER"
    _assert_eq "started runtime identity" "$event_start_container" "$event_container"
    _assert_eq "recorded and observed runtime" "$event_container" "$CONTAINER_ID"

    local total_ms=$((TERMINAL_AT_MS - SUBMIT_AT_MS))
    local running_ms=$((RUNNING_AT_MS - SUBMIT_AT_MS))
    local settle_ms=$((TERMINAL_AT_MS - INTERRUPT_AT_MS))
    _write_evidence "$label" \
        "scenario=running" \
        "billing=${billing}" \
        "interrupt=${INTERRUPT_TARGET}" \
        "checkpoint=running" \
        "commit=${SOURCE_COMMIT}" \
        "engine=${ENGINE}" \
        "engine_version=$("$ENGINE" version --format '{{.Server.Version}}')" \
        "image=${RUNTIME_IMAGE}" \
        "image_id=$(image_identity)" \
        "job=${JOB_ID}" \
        "submit_to_running_ms=${running_ms}" \
        "interrupt_to_terminal_ms=${settle_ms}" \
        "submit_to_terminal_ms=${total_ms}" \
        "job_rows=1" \
        "create_events=${EVENT_CREATES}" \
        "start_events=${EVENT_STARTS}" \
        "terminal_results=1" \
        "observed_state=${DB_STATE}" \
        "state_at_interrupt=${STATE_AT_INTERRUPT}" \
        "create_requested_at=${DB_CREATE_AT:+true}" \
        "start_requested_at=${DB_START_AT:+true}" \
        "settlement=terminal" \
        "volume_guards=${DB_GUARDS}" \
        "guard_state=${DB_GUARD_STATE}" \
        "negative_credit_transactions=${DB_NEGATIVE_TRANSACTIONS}" \
        "unexpected_negative_transactions=${DB_UNEXPECTED_NEGATIVE}" \
        "negative_balance_transactions=${DB_NEGATIVE_BALANCE_TXNS}" \
        "authorized_credits=${DB_AUTHORIZED}" \
        "charged_credits=${DB_CHARGED}" \
        "credit_hold_state=${DB_HOLD_STATE}" \
        "usage_ledger_entries=${DB_USAGE_COUNT}" \
        "cleanup_state=${DB_CLEANUP}"
    _cleanup_job_resources "terminal"
    ok "Scenario ${label} passed: one runtime, one terminal result, one released guard"
}

_build_prep_fixture() {
    local context="${TMP_DIR}/helper-image"
    mkdir -p "$context"
    PREP_IMAGE="nukelab-e2e-runtime:jobs-prep-${STAMP,,}"
    cat > "${context}/Dockerfile" << 'EOF'
ARG RUNTIME_IMAGE
FROM ${RUNTIME_IMAGE}
USER root
RUN mv /bin/chmod /bin/chmod-real
COPY --chmod=0755 chmod /bin/chmod
EOF
    cat > "${context}/chmod" << 'EOF'
#!/bin/sh
if [ "$#" = 2 ] && [ "$1" = 0777 ] && [ "$2" = /work ]; then
    trap 'exit 0' TERM INT
    sleep 300 &
    wait
    exit 1
fi
exec /bin/chmod-real "$@"
EOF
    "$ENGINE" build --build-arg "RUNTIME_IMAGE=${RUNTIME_IMAGE}" -t "$PREP_IMAGE" "$context" > /dev/null
}

_advance_checkpoint() {
    local target="$1"
    local deadline=$((SECONDS + 90))
    local reached=""
    while [ "$SECONDS" -lt "$deadline" ]; do
        case "$target" in
            helper_present)
                HELPER_ID="$("$ENGINE" ps --no-trunc --filter "label=nukelab.batch.prep=${JOB_ID}" --format '{{.ID}}')"
                [ -z "$HELPER_ID" ] || return 0
                ;;
            prepared)
                reached="$(_db_scalar "SELECT count(*) FROM batch_jobs WHERE id = '${JOB_ID}' AND prepared_at IS NOT NULL AND create_requested_at IS NULL")"
                [ "$reached" != 1 ] || return 0
                ;;
            created)
                if _wait_job_container_exists 1; then
                    return 0
                fi
                ;;
            missing_start)
                reached="$(_db_scalar "SELECT count(*) FROM batch_jobs WHERE id = '${JOB_ID}' AND start_requested_at IS NOT NULL AND started_at IS NULL")"
                if [ "$reached" = 1 ] && _wait_job_container_running 1; then
                    return 0
                fi
                ;;
        esac
        if _wait_gate_waiting 2; then
            _gate_release_and_reacquire
            _wait_gate_held 30 || die "Admission gate did not reacquire while seeking ${target}"
        fi
    done
    die "Job ${JOB_ID} did not reach the ${target} checkpoint"
}

_run_gated_scenario() {
    local label="$1"
    local stage="$2"
    local plan_id="$3"
    local job_argv='["/bin/sh","-c","printf drill-gated-ok > /work/drill-output.txt"]'
    local max_runtime=60
    if [ "$stage" = "start_requested" ] || [ "$stage" = "missing_start" ]; then
        job_argv='["/bin/sh","-c","sleep 20; printf drill-start-requested-ok > /work/start-requested.txt"]'
    fi

    _create_volume "$label"
    if [ "$stage" = "helper_present" ]; then
        _build_prep_fixture
        RUNTIME_IMAGE="$PREP_IMAGE" _seed_fixture
    fi
    _stop_worker
    _stop_beat
    _reset_broker
    _submit_job "$label" "$plan_id" "$max_runtime" "$job_argv"
    _manual_dispatch
    _wait_reserved_checkpoint 90 \
        || die "Job ${JOB_ID} did not reach the reserved checkpoint"

    _gate_start
    _gate_acquire
    _start_worker

    _wait_gate_waiting 90 \
        || die "Worker did not block on the admission gate at the reserved checkpoint"
    _wait_reserved_checkpoint 30 \
        || die "Reserved checkpoint changed while the worker was gated"

    local checkpoint="$stage"
    case "$stage" in
        helper_present | prepared | created)
            _advance_checkpoint "$stage"
            ;;
        start_requested | missing_start)
            _advance_checkpoint "created"
            if [ "$stage" = "missing_start" ]; then
                _advance_checkpoint "missing_start"
            else
                checkpoint="created"
            fi
            ;;
    esac

    local cp_row=""
    local cp_state=""
    local cp_reserved=""
    local cp_prepare=""
    local cp_prepared=""
    local cp_create=""
    local cp_start=""
    local cp_container=""
    local cp_started=""
    cp_row="$(
        _db_scalar "SELECT state || '|' || reservation_active::text || '|' || coalesce(prepare_requested_at::text, '') || '|' || coalesce(prepared_at::text, '') || '|' || coalesce(create_requested_at::text, '') || '|' || coalesce(start_requested_at::text, '') || '|' || coalesce(container_id, '') || '|' || coalesce(started_at::text, '') FROM batch_jobs WHERE id = '${JOB_ID}'"
    )"
    _assert_nonempty "checkpoint job row" "$cp_row"
    IFS='|' read -r cp_state cp_reserved cp_prepare cp_prepared cp_create cp_start cp_container cp_started <<< "$cp_row"
    _assert_eq "checkpoint job state" "$cp_state" "starting"
    _assert_eq "checkpoint observed start" "$cp_started" ""
    if [ "$stage" != "missing_start" ]; then
        _assert_eq "checkpoint start request" "$cp_start" ""
    fi
    _assert_eq "checkpoint reservation" "$cp_reserved" "true"
    case "$stage" in
        reserved)
            _assert_eq "reserved preparation request" "$cp_prepare" ""
            _assert_eq "reserved create request" "$cp_create" ""
            _assert_eq "reserved container identity" "$cp_container" ""
            ;;
        helper_present)
            _assert_nonempty "helper preparation request" "$cp_prepare"
            _assert_eq "preparation acknowledgement" "$cp_prepared" ""
            _assert_eq "helper checkpoint main create request" "$cp_create" ""
            _assert_eq "helper checkpoint main identity" "$cp_container" ""
            ;;
        prepared)
            _assert_nonempty "prepared preparation request" "$cp_prepare"
            _assert_nonempty "preparation acknowledgement" "$cp_prepared"
            _assert_eq "prepared main create request" "$cp_create" ""
            _assert_eq "prepared main identity" "$cp_container" ""
            _assert_eq "prepared helper count" "$("$ENGINE" ps -aq --filter "label=nukelab.batch.prep=${JOB_ID}")" ""
            ;;
        created | start_requested | missing_start)
            _assert_nonempty "created main create request" "$cp_create"
            if [ "$stage" = "missing_start" ]; then
                _assert_nonempty "unobserved start request" "$cp_start"
                _assert_eq "recorded runtime identity" "$cp_container" "$CONTAINER_ID"
            fi
            ;;
    esac

    if [ "$stage" = "start_requested" ]; then
        _gate_release
        _gate_stop
        _wait_job_container_running 90 \
            || die "Job ${JOB_ID} did not start the main container after the gate release"
        local started_row=""
        started_row="$(_db_scalar "SELECT coalesce(start_requested_at::text, '') FROM batch_jobs WHERE id = '${JOB_ID}'")"
        _assert_nonempty "start request before interruption" "$started_row"
        STATE_AT_INTERRUPT="$(_db_scalar "SELECT state FROM batch_jobs WHERE id = '${JOB_ID}'")"
        INTERRUPT_AT_MS="$(_now_ms)"
        _interrupt
        _start_beat
        _wait_job_state "succeeded failed cancelled timed_out expired" "$DRILL_TIMEOUT_SECONDS" \
            || die "Job ${JOB_ID} did not reach a terminal state after the start interruption"
        TERMINAL_AT_MS="$(_now_ms)"
        _finish_started_scenario "$label" "start_requested"
        return 0
    fi

    # Keep new daemon requests behind the gate until the interrupted worker is gone.
    INTERRUPT_AT_MS="$(_now_ms)"
    _stop_worker_for_checkpoint
    _gate_stop

    if [ "$stage" = "missing_start" ]; then
        _finish_missing_start "$label"
        return
    fi
    if [ "$stage" = "helper_present" ]; then
        _assert_eq "orphan helper still running" "$("$ENGINE" inspect --format '{{.State.Running}}' "$HELPER_ID")" "true"
    fi

    _api POST "/api/jobs/${JOB_ID}/cancel" "$ADMIN_TOKEN" ""
    _assert_eq "job cancel status" "$HTTP_STATUS" "200"
    _start_worker
    _start_beat

    _wait_terminal_result "$DRILL_TIMEOUT_SECONDS" \
        || die "Job ${JOB_ID} did not prove a terminal result after the ${stage} interruption"
    TERMINAL_AT_MS="$(_now_ms)"

    _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN"
    _assert_eq "decision job status" "$HTTP_STATUS" "200"
    local decision_state=""
    decision_state="$(_json_path "$HTTP_BODY" state)"
    case "$decision_state" in
        succeeded | failed | cancelled | timed_out | expired)
            _wait_cleanup || die "Job ${JOB_ID} cleanup did not complete after the ${stage} interruption"
            ;;
    esac

    _stop_events
    sleep 0.5
    local event_summary=""
    event_summary="$(_events_summary)"
    EVENT_CREATES="$(_json_path "$event_summary" create)"
    EVENT_STARTS="$(_json_path "$event_summary" start)"
    EVENT_DIES="$(_json_path "$event_summary" die)"
    EVENT_DESTROYS="$(_json_path "$event_summary" destroy)"
    _assert_eq "runtime start events" "$EVENT_STARTS" "0"

    _job_facts
    _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN"
    _assert_eq "final job status" "$HTTP_STATUS" "200"
    _assert_eq "final job state" "$(_json_path "$HTTP_BODY" state)" "$DB_STATE"
    case "$DB_STATE" in
        cancelled | failed) ;;
        *) die "Unexpected job state after ${stage} interruption: ${DB_STATE}" ;;
    esac
    _assert_eq "job rows" "$(_db_scalar "SELECT count(*) FROM batch_jobs WHERE id = '${JOB_ID}'")" "1"
    _assert_eq "volume guard rows" "$DB_GUARDS" "1"
    _assert_eq "volume guard kind" "$DB_GUARD_KIND" "job_writer"

    _assert_nonempty "database result timestamp" "$DB_RESULT_AT"
    _assert_eq "reservation released" "$DB_RESERVED" "false"
    _assert_zero_cost_billing
    _assert_eq "negative credit transactions" "$DB_NEGATIVE_TRANSACTIONS" "0"
    _assert_nonempty "volume guard completion" "$DB_GUARD_COMPLETED"
    _assert_eq "volume guard state" "$DB_GUARD_STATE" "failed"
    _assert_eq "database cleanup state" "$DB_CLEANUP" "complete"
    if [ "$stage" = "helper_present" ] || [ "$stage" = "prepared" ]; then
        _assert_eq "helper create events" "$(_json_path "$event_summary" helper.create)" "1"
        _assert_eq "helper start events" "$(_json_path "$event_summary" helper.start)" "1"
        _assert_eq "helper destroy events" "$(_json_path "$event_summary" helper.destroy)" "1"
        _assert_eq "remaining helper containers" "$("$ENGINE" ps -aq --filter "label=nukelab.batch.prep=${JOB_ID}")" ""
    fi

    if [ "$stage" = "created" ]; then
        _assert_eq "runtime create events" "$EVENT_CREATES" "1"
    else
        _assert_eq "runtime create events" "$EVENT_CREATES" "0"
    fi

    _write_evidence "$label" \
        "scenario=${stage}" \
        "billing=zero_cost" \
        "interrupt=worker" \
        "interrupt_method=kill" \
        "checkpoint=${checkpoint}" \
        "commit=${SOURCE_COMMIT}" \
        "engine=${ENGINE}" \
        "engine_version=$("$ENGINE" version --format '{{.Server.Version}}')" \
        "image=${PREP_IMAGE:-$RUNTIME_IMAGE}" \
        "image_id=$(RUNTIME_IMAGE="${PREP_IMAGE:-$RUNTIME_IMAGE}" image_identity)" \
        "job=${JOB_ID}" \
        "state_at_interrupt=${cp_state}" \
        "prepare_requested_at=${cp_prepare:+true}" \
        "prepare_acknowledged=${cp_prepared:+true}" \
        "helper_present_at_interrupt=${HELPER_ID:+true}" \
        "helper_destroy_events=$(_json_path "$event_summary" helper.destroy)" \
        "create_requested_at=${cp_create:+true}" \
        "container_id_recorded=${cp_container:+true}" \
        "docker_container_present=${CONTAINER_ID:+true}" \
        "start_requested_at=${cp_start:+true}" \
        "started_at_interrupt=${cp_started:+true}" \
        "reason_code=${DB_REASON}" \
        "negative_credit_transactions=${DB_NEGATIVE_TRANSACTIONS}" \
        "unexpected_negative_transactions=${DB_UNEXPECTED_NEGATIVE}" \
        "interrupt_to_decision_ms=$((TERMINAL_AT_MS - INTERRUPT_AT_MS))" \
        "job_rows=1" \
        "create_events=${EVENT_CREATES}" \
        "start_events=${EVENT_STARTS}" \
        "die_events=${EVENT_DIES}" \
        "destroy_events=${EVENT_DESTROYS}" \
        "terminal_results=1" \
        "observed_state=${DB_STATE}" \
        "settlement=terminal" \
        "volume_guards=${DB_GUARDS}" \
        "guard_state=${DB_GUARD_STATE}" \
        "cleanup=terminal"

    _cleanup_job_resources "terminal"
    if [ "$stage" = "helper_present" ]; then
        "$ENGINE" image rm "$PREP_IMAGE" > /dev/null
        PREP_IMAGE=""
        _seed_fixture
    fi
    ok "Scenario ${label} passed: zero workload starts, one terminal result, one released guard"
}

_finish_started_scenario() {
    local label="$1"
    local checkpoint="$2"

    _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN"
    _assert_eq "final job status" "$HTTP_STATUS" "200"
    _assert_eq "final job state" "$(_json_path "$HTTP_BODY" state)" "succeeded"
    _assert_eq "final job outcome" "$(_json_path "$HTTP_BODY" result.outcome_code)" "succeeded"
    _assert_eq "final job exit code" "$(_json_path "$HTTP_BODY" result.exit_code)" "0"

    _wait_cleanup || die "Job ${JOB_ID} cleanup did not complete"
    _job_facts
    _assert_eq "job rows" "$(_db_scalar "SELECT count(*) FROM batch_jobs WHERE id = '${JOB_ID}'")" "1"
    _assert_eq "database job state" "$DB_STATE" "succeeded"
    _assert_eq "database outcome" "$DB_OUTCOME" "succeeded"
    _assert_eq "database exit code" "$DB_EXIT" "0"
    _assert_nonempty "database result timestamp" "$DB_RESULT_AT"
    _assert_nonempty "database start timestamp" "$DB_STARTED_AT"
    _assert_eq "reservation released" "$DB_RESERVED" "false"
    _assert_eq "volume guard rows" "$DB_GUARDS" "1"
    _assert_eq "volume guard state" "$DB_GUARD_STATE" "succeeded"
    _assert_nonempty "volume guard completion" "$DB_GUARD_COMPLETED"
    _assert_eq "database cleanup state" "$DB_CLEANUP" "complete"
    _assert_zero_cost_billing
    _assert_eq "negative credit transactions" "$DB_NEGATIVE_TRANSACTIONS" "0"

    _stop_events
    sleep 0.5
    local event_summary=""
    event_summary="$(_events_summary)"
    EVENT_CREATES="$(_json_path "$event_summary" create)"
    EVENT_STARTS="$(_json_path "$event_summary" start)"
    _assert_eq "runtime create events" "$EVENT_CREATES" "1"
    _assert_eq "runtime start events" "$EVENT_STARTS" "1"

    _write_evidence "$label" \
        "scenario=${checkpoint}" \
        "billing=zero_cost" \
        "interrupt=${INTERRUPT_TARGET}" \
        "checkpoint=${checkpoint}" \
        "commit=${SOURCE_COMMIT}" \
        "engine=${ENGINE}" \
        "engine_version=$("$ENGINE" version --format '{{.Server.Version}}')" \
        "image=${RUNTIME_IMAGE}" \
        "image_id=$(image_identity)" \
        "job=${JOB_ID}" \
        "interrupt_to_terminal_ms=$((TERMINAL_AT_MS - INTERRUPT_AT_MS))" \
        "job_rows=1" \
        "create_events=${EVENT_CREATES}" \
        "start_events=${EVENT_STARTS}" \
        "terminal_results=1" \
        "observed_state=${DB_STATE}" \
        "state_at_interrupt=${STATE_AT_INTERRUPT:-running}" \
        "create_requested_at=${DB_CREATE_AT:+true}" \
        "start_requested_at=${DB_START_AT:+true}" \
        "settlement=terminal" \
        "volume_guards=${DB_GUARDS}" \
        "guard_state=${DB_GUARD_STATE}" \
        "cleanup_state=${DB_CLEANUP}"
    _cleanup_job_resources "terminal"
    ok "Scenario ${label} passed: one start, one terminal result, one released guard"
}

_finish_missing_start() {
    local label="$1"
    _job_facts
    local original_hold="$DB_HOLD_AMOUNT"
    local original_balance="$DB_BALANCE"
    _assert_eq "paid hold exists before runtime loss" "$DB_HOLD_STATE" "held"

    step "Simulating loss of a runtime with a recorded but unobserved start"
    "$ENGINE" rm -f "$CONTAINER_ID" > /dev/null
    _start_worker
    _start_beat
    _wait_job_state "recovery_required" "$DRILL_TIMEOUT_SECONDS" \
        || die "Job ${JOB_ID} did not retain paid recovery protection"
    TERMINAL_AT_MS="$(_now_ms)"

    _api POST "/api/admin/jobs/${JOB_ID}/reconcile" "$ADMIN_TOKEN" '{"reason":"Check unavailable runtime for this disposable drill"}'
    _assert_eq "proof-only reconciliation status" "$HTTP_STATUS" "409"
    _assert_eq "proof-only reconciliation code" "$(_json_path "$HTTP_BODY" detail.code)" "proof_insufficient"
    _job_facts
    _assert_eq "retained reason" "$DB_REASON" "settlement_evidence_untrusted"
    _assert_eq "retained reservation" "$DB_RESERVED" "true"
    _assert_eq "retained result timestamp" "$DB_RESULT_AT" ""
    _assert_eq "retained guard count" "$DB_GUARDS" "1"
    _assert_eq "retained guard kind" "$DB_GUARD_KIND" "job_writer"
    _assert_eq "retained guard state" "$DB_GUARD_STATE" "reserved"
    _assert_eq "retained guard completion" "$DB_GUARD_COMPLETED" ""
    _assert_eq "retained billing state" "$DB_BILLING_STATE" "held"
    _assert_eq "retained hold state" "$DB_HOLD_STATE" "held"
    _assert_eq "retained hold amount" "$DB_HOLD_AMOUNT" "$original_hold"
    _assert_eq "unchanged credit balance" "$DB_BALANCE" "$original_balance"
    _assert_eq "job usage ledger entries" "$DB_USAGE_COUNT" "0"

    _stop_events
    local event_summary=""
    event_summary="$(_events_summary)"
    _assert_eq "runtime create events" "$(_json_path "$event_summary" create)" "1"
    _assert_eq "runtime start events" "$(_json_path "$event_summary" start)" "1"
    _assert_eq "runtime destroy events" "$(_json_path "$event_summary" destroy)" "1"
    _write_evidence "$label" \
        "scenario=missing_start" \
        "billing=paid" \
        "interrupt=worker" \
        "commit=${SOURCE_COMMIT}" \
        "job=${JOB_ID}" \
        "start_requested_at=true" \
        "started_at_interrupt=false" \
        "create_events=1" \
        "start_events=1" \
        "destroy_events=1" \
        "admin_reconcile_code=proof_insufficient" \
        "interrupt_to_decision_ms=$((TERMINAL_AT_MS - INTERRUPT_AT_MS))" \
        "observed_state=${DB_STATE}" \
        "reason_code=${DB_REASON}" \
        "reservation_active=${DB_RESERVED}" \
        "hold_amount=${DB_HOLD_AMOUNT}" \
        "hold_state=${DB_HOLD_STATE}" \
        "balance_unchanged=true" \
        "usage_count=${DB_USAGE_COUNT}" \
        "guard_state=${DB_GUARD_STATE}" \
        "terminal_results=0" \
        "cleanup=purged_recovery"
    _cleanup_job_resources "purge"
    ok "Scenario ${label} passed: missing start evidence retained reservation, guard, balance, and hold"
}

_run_post_execution_scenario() {
    local label="$1"
    local plan_id="$2"
    local scenario="$3"
    local job_argv='["/bin/sh","-c","sleep 10; printf drill-post-execution-ok > /work/post-execution.txt"]'
    local state="succeeded"
    local guard_state="succeeded"
    local expected_reason=""
    local expected_exit=0
    local interrupt="worker"
    local watchdog_runtime=""
    local max_runtime=60
    if [ "$scenario" = "watchdog" ]; then
        job_argv='["/bin/sleep","300"]'
        state="failed"
        guard_state="failed"
        expected_reason="runtime_unverifiable"
        interrupt="worker_beat_broker"
    fi

    _create_volume "$label"
    _stop_worker
    _stop_beat
    _reset_broker
    _submit_job "$label" "$plan_id" "$max_runtime" "$job_argv"
    _manual_dispatch
    _wait_reserved_checkpoint 90 \
        || die "Job ${JOB_ID} did not reach the reserved checkpoint"
    _start_worker
    _wait_job_container_exists 120 \
        || die "Job ${JOB_ID} did not create a runtime"
    _wait_job_container_running 120 \
        || die "Job ${JOB_ID} did not start a runtime"

    if [ "$scenario" = "watchdog" ]; then
        _wait_job_state "running" 30 || die "Job ${JOB_ID} start was not observed"
        STATE_AT_INTERRUPT="running"
        INTERRUPT_AT_MS="$(_now_ms)"
        _stop_worker_for_checkpoint
        _stop_redis
    fi
    _wait_job_container_exited 120 \
        || die "Job ${JOB_ID} did not exit at the ${scenario} checkpoint"

    if [ "$scenario" = "watchdog" ]; then
        local watchdog_row=""
        local watchdog_start=""
        local watchdog_finish=""
        watchdog_row="$("$ENGINE" inspect --format '{{.State.ExitCode}}|{{.State.StartedAt}}|{{.State.FinishedAt}}' "$CONTAINER_ID")"
        IFS='|' read -r expected_exit watchdog_start watchdog_finish <<< "$watchdog_row"
        case "$expected_exit" in
            124 | 137) ;;
            *) die "Expected a watchdog-compatible daemon exit, got ${expected_exit}" ;;
        esac
        watchdog_runtime="$(
            python3 - "$watchdog_start" "$watchdog_finish" "$max_runtime" << 'PY'
from datetime import datetime
from sys import argv

started = datetime.fromisoformat(argv[1])
finished = datetime.fromisoformat(argv[2])
limit = int(argv[3])
seconds = (finished - started).total_seconds()
if not limit - 1 <= seconds <= limit + 15:
    raise SystemExit(f"Watchdog runtime {seconds:.3f}s outside bounded deadline window")
print(f"{seconds:.3f}")
PY
        )"
        _wait_container_stopped nukelab-celery-worker 5 || die "Worker restarted during watchdog observation"
        _wait_container_stopped nukelab-celery-beat 5 || die "Beat restarted during watchdog observation"
        _wait_container_stopped nukelab-redis 5 || die "Redis restarted during watchdog observation"
    fi

    local result_before=""
    result_before="$(_db_scalar "SELECT coalesce(result_recorded_at::text, '') FROM batch_jobs WHERE id = '${JOB_ID}'")"
    _assert_eq "terminal result before interruption" "$result_before" ""
    if [ "$scenario" = "watchdog" ]; then
        _start_redis
    else
        STATE_AT_INTERRUPT="$(_db_scalar "SELECT state FROM batch_jobs WHERE id = '${JOB_ID}'")"
        INTERRUPT_AT_MS="$(_now_ms)"
        _stop_worker_for_checkpoint
    fi
    _start_worker
    _start_beat

    _wait_job_state "succeeded failed cancelled timed_out expired" "$DRILL_TIMEOUT_SECONDS" \
        || die "Job ${JOB_ID} did not reach a terminal state after post-execution interruption"
    TERMINAL_AT_MS="$(_now_ms)"

    _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN"
    _assert_eq "final job status" "$HTTP_STATUS" "200"
    _assert_eq "final job state" "$(_json_path "$HTTP_BODY" state)" "$state"
    _assert_eq "final job outcome" "$(_json_path "$HTTP_BODY" result.outcome_code)" "$state"
    _assert_eq "final job exit code" "$(_json_path "$HTTP_BODY" result.exit_code)" "$expected_exit"

    _wait_cleanup || die "Job ${JOB_ID} cleanup did not complete"
    _job_facts
    _assert_eq "job rows" "$(_db_scalar "SELECT count(*) FROM batch_jobs WHERE id = '${JOB_ID}'")" "1"
    _assert_eq "database job state" "$DB_STATE" "$state"
    _assert_eq "database outcome" "$DB_OUTCOME" "$state"
    _assert_eq "database exit code" "$DB_EXIT" "$expected_exit"
    _assert_eq "database terminal reason" "$DB_REASON" "$expected_reason"
    _assert_nonempty "database result timestamp" "$DB_RESULT_AT"
    _assert_nonempty "database start timestamp" "$DB_STARTED_AT"
    _assert_eq "reservation released" "$DB_RESERVED" "false"
    _assert_eq "volume guard rows" "$DB_GUARDS" "1"
    _assert_eq "volume guard state" "$DB_GUARD_STATE" "$guard_state"
    _assert_nonempty "volume guard completion" "$DB_GUARD_COMPLETED"
    _assert_eq "database cleanup state" "$DB_CLEANUP" "complete"
    _assert_zero_cost_billing
    _assert_eq "negative credit transactions" "$DB_NEGATIVE_TRANSACTIONS" "0"

    _stop_events
    sleep 0.5
    local event_summary=""
    event_summary="$(_events_summary)"
    EVENT_CREATES="$(_json_path "$event_summary" create)"
    EVENT_STARTS="$(_json_path "$event_summary" start)"
    EVENT_DIES="$(_json_path "$event_summary" die)"
    _assert_eq "runtime create events" "$EVENT_CREATES" "1"
    _assert_eq "runtime start events" "$EVENT_STARTS" "1"
    _assert_eq "runtime die events" "$EVENT_DIES" "1"

    _write_evidence "$label" \
        "scenario=${scenario}" \
        "billing=zero_cost" \
        "interrupt=${interrupt}" \
        "interrupt_method=kill" \
        "checkpoint=${scenario}" \
        "commit=${SOURCE_COMMIT}" \
        "engine=${ENGINE}" \
        "engine_version=$("$ENGINE" version --format '{{.Server.Version}}')" \
        "image=${RUNTIME_IMAGE}" \
        "image_id=$(image_identity)" \
        "job=${JOB_ID}" \
        "result_recorded_before_interrupt=false" \
        "interrupt_to_terminal_ms=$((TERMINAL_AT_MS - INTERRUPT_AT_MS))" \
        "job_rows=1" \
        "create_events=${EVENT_CREATES}" \
        "start_events=${EVENT_STARTS}" \
        "die_events=${EVENT_DIES}" \
        "terminal_results=1" \
        "observed_state=${DB_STATE}" \
        "reason_code=${DB_REASON}" \
        "exit_code=${DB_EXIT}" \
        "watchdog_runtime_seconds=${watchdog_runtime}" \
        "state_at_interrupt=${STATE_AT_INTERRUPT:-running}" \
        "create_requested_at=${DB_CREATE_AT:+true}" \
        "start_requested_at=${DB_START_AT:+true}" \
        "settlement=terminal" \
        "volume_guards=${DB_GUARDS}" \
        "guard_state=${DB_GUARD_STATE}" \
        "cleanup_state=${DB_CLEANUP}"
    _cleanup_job_resources "terminal"
    ok "Scenario ${label} passed: one start, one terminal result, one released guard"
}

_run_before_admission_scenario() {
    local label="$1"
    local plan_id="$2"
    local job_argv='["/bin/sh","-c","printf drill-before-admission-ok > /work/before-admission.txt"]'

    _create_volume "$label"
    _stop_worker
    _submit_job "$label" "$plan_id" 60 "$job_argv"
    _assert_eq "queued job state before broker loss" "$(_json_path "$HTTP_BODY" state)" "queued"
    local queued_row=""
    queued_row="$(_db_scalar "SELECT state || '|' || reservation_active::text || '|' || coalesce(create_requested_at::text, '') || '|' || coalesce(container_id, '') FROM batch_jobs WHERE id = '${JOB_ID}'")"
    _assert_eq "database queued state before broker loss" "$queued_row" "queued|false||"

    step "Restarting redis before dispatch"
    "$ENGINE" restart --time 1 nukelab-redis > /dev/null
    _wait_redis_ready || die "redis did not become ready after restart"
    local broker_loss_at=""
    broker_loss_at="$(_db_scalar "SELECT (now() AT TIME ZONE 'UTC')::text")"
    _start_worker

    _wait_job_state "succeeded failed cancelled timed_out expired" "$DRILL_TIMEOUT_SECONDS" \
        || die "Queued job ${JOB_ID} did not finalize after the pre-admission broker loss"
    TERMINAL_AT_MS="$(_now_ms)"

    _api GET "/api/jobs/${JOB_ID}" "$ADMIN_TOKEN"
    _assert_eq "final job status" "$HTTP_STATUS" "200"
    _assert_eq "final job state" "$(_json_path "$HTTP_BODY" state)" "succeeded"
    _assert_eq "final job outcome" "$(_json_path "$HTTP_BODY" result.outcome_code)" "succeeded"
    _assert_eq "final job exit code" "$(_json_path "$HTTP_BODY" result.exit_code)" "0"

    _wait_cleanup || die "Job ${JOB_ID} cleanup did not complete"
    _job_facts
    _assert_eq "job rows" "$(_db_scalar "SELECT count(*) FROM batch_jobs WHERE id = '${JOB_ID}'")" "1"
    _assert_eq "database job state" "$DB_STATE" "succeeded"
    _assert_eq "database outcome" "$DB_OUTCOME" "succeeded"
    _assert_nonempty "database reservation timestamp" "$DB_RESERVED_AT"
    local admitted_after=""
    admitted_after="$(_db_scalar "SELECT (reserved_at >= '${broker_loss_at}'::timestamp)::text FROM batch_jobs WHERE id = '${JOB_ID}'")"
    _assert_eq "job admitted after broker loss" "$admitted_after" "true"
    _assert_eq "reservation released" "$DB_RESERVED" "false"
    _assert_eq "volume guard rows" "$DB_GUARDS" "1"
    _assert_eq "volume guard state" "$DB_GUARD_STATE" "succeeded"
    _assert_nonempty "volume guard completion" "$DB_GUARD_COMPLETED"
    _assert_eq "database cleanup state" "$DB_CLEANUP" "complete"
    _assert_zero_cost_billing
    _assert_eq "negative credit transactions" "$DB_NEGATIVE_TRANSACTIONS" "0"

    _stop_events
    sleep 0.5
    local event_summary=""
    event_summary="$(_events_summary)"
    EVENT_CREATES="$(_json_path "$event_summary" create)"
    EVENT_STARTS="$(_json_path "$event_summary" start)"
    _assert_eq "runtime create events" "$EVENT_CREATES" "1"
    _assert_eq "runtime start events" "$EVENT_STARTS" "1"

    _write_evidence "$label" \
        "scenario=before_admission" \
        "billing=zero_cost" \
        "interrupt=broker_before_admission" \
        "checkpoint=before_admission" \
        "commit=${SOURCE_COMMIT}" \
        "engine=${ENGINE}" \
        "engine_version=$("$ENGINE" version --format '{{.Server.Version}}')" \
        "image=${RUNTIME_IMAGE}" \
        "image_id=$(image_identity)" \
        "job=${JOB_ID}" \
        "state_at_interrupt=queued" \
        "admitted_after_broker_loss=true" \
        "job_rows=1" \
        "create_events=${EVENT_CREATES}" \
        "start_events=${EVENT_STARTS}" \
        "terminal_results=1" \
        "observed_state=${DB_STATE}" \
        "create_requested_at=${DB_CREATE_AT:+true}" \
        "start_requested_at=${DB_START_AT:+true}" \
        "settlement=terminal" \
        "volume_guards=${DB_GUARDS}" \
        "guard_state=${DB_GUARD_STATE}" \
        "cleanup_state=${DB_CLEANUP}"
    _cleanup_job_resources "terminal"
    ok "Scenario ${label} passed: queued job survived broker loss and ran exactly once"
}

_run_one_scenario() {
    local scenario="$1"
    local billing="$2"
    local label=""
    label="$(_scenario_label "$scenario" "$billing")"
    ACTIVE_LABEL="$label"

    _login
    _start_events
    CONTAINER_ID=""
    HELPER_ID=""
    STATE_AT_INTERRUPT=""
    case "$scenario" in
        running)
            local plan_id="$PLAN_ID"
            if [ "$billing" = "paid" ]; then
                plan_id="$PAID_PLAN_ID"
            fi
            _run_running_scenario "$label" "$plan_id" "$billing"
            ;;
        reserved | helper_present | prepared | created | start_requested)
            _run_gated_scenario "$label" "$scenario" "$PLAN_ID"
            ;;
        missing_start)
            _run_gated_scenario "$label" "$scenario" "$PAID_PLAN_ID"
            ;;
        post_execution | watchdog)
            _run_post_execution_scenario "$label" "$PLAN_ID" "$scenario"
            ;;
        before_admission)
            _run_before_admission_scenario "$label" "$PLAN_ID"
            ;;
        *)
            die "Unsupported scenario: ${scenario}"
            ;;
    esac
    _stop_events
}

_run_all_scenarios() {
    local scenario=""
    for scenario in "${ZERO_COST_SCENARIOS[@]}"; do
        _run_one_scenario "$scenario" "zero_cost"
    done

    _api GET "/api/jobs/capabilities" "$ADMIN_TOKEN"
    if [ "$(_json_path "$HTTP_BODY" billing_mode)" = "paid" ]; then
        _run_one_scenario "running" "paid"
        _run_one_scenario "missing_start" "paid"
    else
        warn "Skipping the paid interruption scenario: paid plans are disabled on this stack"
        _write_evidence "running-paid" \
            "scenario=running" \
            "billing=paid" \
            "skipped=true" \
            "reason=paid_plans_disabled" \
            "commit=${SOURCE_COMMIT}"
    fi
}

_validate_selection() {
    case "$SCENARIO" in
        running | reserved | helper_present | prepared | created | start_requested | missing_start | post_execution | watchdog | before_admission | all) ;;
        *) die "Unsupported --scenario value: ${SCENARIO}" ;;
    esac
    case "$BILLING" in
        zero_cost | paid) ;;
        *) die "Unsupported --billing value: ${BILLING}" ;;
    esac
    if [ "$BILLING" = "paid" ] && [ "$SCENARIO" != "running" ] && [ "$SCENARIO" != "missing_start" ] && [ "$SCENARIO" != "all" ]; then
        die "--billing paid is only supported with --scenario running, missing_start, or all"
    fi
    case "$INTERRUPT_TARGET" in
        worker | broker) ;;
        *) die "Unsupported --interrupt value: ${INTERRUPT_TARGET}" ;;
    esac
    if [ "$INTERRUPT_TARGET" = "broker" ] \
        && [ "$SCENARIO" != "running" ] \
        && [ "$SCENARIO" != "start_requested" ] \
        && [ "$SCENARIO" != "before_admission" ] \
        && [ "$SCENARIO" != "all" ]; then
        die "--interrupt broker is only supported with running, start_requested, before_admission, or all"
    fi
}

while [ $# -gt 0 ]; do
    case "$1" in
        --dry-run)
            DRY_RUN=true
            shift
            ;;
        --scenario | --checkpoint)
            [ $# -ge 2 ] || die "Missing value for $1"
            SCENARIO="$2"
            shift 2
            ;;
        --billing)
            [ $# -ge 2 ] || die "Missing value for --billing"
            BILLING="$2"
            shift 2
            ;;
        --evidence-dir)
            [ $# -ge 2 ] || die "Missing value for --evidence-dir"
            EVIDENCE_DIR="$2"
            shift 2
            ;;
        --interrupt)
            [ $# -ge 2 ] || die "Missing value for --interrupt"
            INTERRUPT_TARGET="$2"
            shift 2
            ;;
        --start)
            START_STACK=true
            shift
            ;;
        --build)
            BUILD_STACK=true
            START_STACK=true
            shift
            ;;
        --stop)
            STOP_STACK=true
            shift
            ;;
        -h | --help | help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1\nRun '$0 --help' for usage."
            ;;
    esac
done

case "$SCENARIO" in
    helper-present | helper_present) SCENARIO="helper_present" ;;
    missing-start | missing_start) SCENARIO="missing_start" ;;
    start-requested | start_requested) SCENARIO="start_requested" ;;
    post-execution | post_execution) SCENARIO="post_execution" ;;
    before-admission | before_admission) SCENARIO="before_admission" ;;
esac
case "$BILLING" in
    zero-cost | zero_cost) BILLING="zero_cost" ;;
    paid) BILLING="paid" ;;
esac
if [ "$SCENARIO" = "missing_start" ]; then
    BILLING="paid"
fi

_validate_selection

trap _cleanup EXIT
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-jobs-drill.XXXXXX")"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)-$$"

if [ "$BUILD_STACK" = true ]; then
    step "Building the disposable stack"
    ./scripts/ci/e2e-stack.sh build
fi
if [ "$START_STACK" = true ]; then
    step "Starting the disposable stack"
    ./scripts/ci/e2e-stack.sh start
    ./scripts/ci/e2e-stack.sh wait
fi

_preflight

if [ "$DRY_RUN" = true ]; then
    if [ "$SCENARIO" = "all" ]; then
        log "Dry run: would run scenarios ${ZERO_COST_SCENARIOS[*]} and, when paid plans are enabled, running and missing_start with paid billing"
    else
        log "Dry run: would run scenario ${SCENARIO} with ${BILLING} billing and ${INTERRUPT_TARGET} interruption"
    fi
    _evidence \
        "scope=jobs-drill-preflight" \
        "engine=${ENGINE}" \
        "engine_version=$("$ENGINE" version --format '{{.Server.Version}}')" \
        "image=${RUNTIME_IMAGE}" \
        "image_id=$(image_identity)" \
        "scenario=${SCENARIO}" \
        "billing=${BILLING}" \
        "interrupt=${INTERRUPT_TARGET}" \
        "commit=${SOURCE_COMMIT}"
    exit 0
fi

_seed_fixture

if [ "$SCENARIO" = "all" ]; then
    _run_all_scenarios
else
    _run_one_scenario "$SCENARIO" "$BILLING"
fi

_stop_events
ok "Interruption drill passed"
