#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause
#
# Hermetic regressions for the preparation-only `update` and `db-migrate`
# command modules. Compose and engine calls are bash stubs; no daemon, network
# or running stack is required.

# shellcheck disable=SC2034
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-upgrade-cmd.XXXXXX")"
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

# ─── Minimal command contract ──────────────────────────────────────────────

BOLD=""
RESET=""
CYAN=""
COMPOSE="testcompose"
CONTAINER_ENGINE="testengine"
COMPOSE_ARGS=(-f "$ROOT/compose.yml")
DIR="$WORK"
NUKELAB_VERSION="2.4.1"
NUKELAB_PULL_DEPLOY=true
DATABASE_USER="nukelab"
DATABASE_NAME="nukelab"

step() { :; }
log() { :; }
info() { :; }
warn() { printf 'WARN: %s\n' "$*" >&2; }
err() { printf 'ERR: %s\n' "$*" >&2; }
ok() { printf 'OK: %s\n' "$*"; }
die() {
    printf 'DIE: %s\n' "$*" >&2
    exit 1
}
_run_quiet_unless_verbose() { "$@"; }
_pull_volume_helper_image() { :; }
_pullable_infra_services() { echo "traefik postgres redis"; }
is_backend_container_running() { return 0; }
_direct_database_url() { echo "postgresql+asyncpg://stub"; }

# shellcheck source=../manage.d/update.sh
source "$ROOT/scripts/manage.d/update.sh"
# shellcheck source=../manage.d/db-migrate.sh
source "$ROOT/scripts/manage.d/db-migrate.sh"

_update_timeout() {
    shift
    "$@"
}

# ─── Fixture state ─────────────────────────────────────────────────────────

REF_BACKEND="ghcr.io/nukehub-dev/nukelab-backend:2.4.1"
REF_FRONTEND="ghcr.io/nukehub-dev/nukelab-frontend:2.4.1"
MISSING_IMAGE_REF=""
MIGRATION_RC=0
COMPOSE_LOG="$WORK/compose.log"
STDIN_LEAK_LOG="$WORK/stdin-leak.log"
: > "$COMPOSE_LOG"
: > "$STDIN_LEAK_LOG"

render_config() {
    cat << EOF
name: rehearsal
services:
  backend:
    image: ${REF_BACKEND}
  frontend:
    image: ${REF_FRONTEND}
  celery-worker:
    image: ${REF_BACKEND}
  celery-beat:
    image: ${REF_BACKEND}
EOF
}

testcompose() {
    printf '%s\n' "$*" >> "$COMPOSE_LOG"
    case " $* " in
        *" config --quiet "*) return 0 ;;
        *" config "*) render_config ;;
        *" alembic upgrade head "*) return "$MIGRATION_RC" ;;
        *" psql "*"SELECT version_num"*)
            if IFS= read -r line; then
                printf 'stdin not detached: %s\n' "$line" >> "$STDIN_LEAK_LOG"
                return 91
            fi
            echo "oldrev"
            ;;
        *) return 0 ;;
    esac
}

testengine() {
    case "${1:-}" in
        image)
            [ "${2:-}" = "inspect" ] || return 1
            local ref="${3:-}"
            [ -n "$ref" ] || return 1
            if [ -n "$MISSING_IMAGE_REF" ] && [ "$ref" = "$MISSING_IMAGE_REF" ]; then
                return 1
            fi
            printf 'sha256:%s\n' "$ref"
            ;;
        *) return 0 ;;
    esac
}

run_update() {
    local output="$1"
    if (cmd_update) > "$output" 2>&1; then
        return 0
    else
        return $?
    fi
}

# ─── Case 1: update fails before downtime when a pinned image is missing ───

MISSING_IMAGE_REF="$REF_BACKEND"
: > "$COMPOSE_LOG"
output="$WORK/update-missing.out"
if run_update "$output"; then
    fail "update must fail when a pinned candidate image is missing"
fi
assert_contains "$output" "Pinned candidate image(s) are missing locally"
assert_contains "$output" "backend"
assert_not_contains "$output" "Update complete"

# ─── Case 2: update passes without compose run --pull ──────────────────────

MISSING_IMAGE_REF=""
: > "$COMPOSE_LOG"
output="$WORK/update-success.out"
run_update "$output" || fail "update must pass when the pinned candidate is complete"
assert_contains "$output" "Pinned candidate images are present locally"
assert_contains "$output" "Update complete"
assert_contains "$COMPOSE_LOG" "config --quiet"
assert_contains "$COMPOSE_LOG" "pull backend frontend"
if grep -q -- '--pull' "$COMPOSE_LOG"; then
    fail "update must never pass --pull (Compose 2.26.1 rejects it)"
fi
if grep -qE '(^| )run( |$)' "$COMPOSE_LOG"; then
    fail "update must not invoke compose run"
fi

# ─── Case 3: db-migrate revision probe detaches stdin and keeps -T ─────────

: > "$COMPOSE_LOG"
: > "$STDIN_LEAK_LOG"
revision=$(_current_alembic_revision < <(printf 'leaked\n'))
[ "$revision" = "oldrev" ] || fail "revision probe should return oldrev, got '${revision}'"
[ ! -s "$STDIN_LEAK_LOG" ] || fail "db-migrate revision probe did not detach stdin"
assert_contains "$COMPOSE_LOG" "exec -T postgres"

# Stub the revision for the command-level checks below.
_current_alembic_revision() { echo "oldrev"; }

# ─── Case 4: a failed snapshot aborts the migration ────────────────────────

_pg_dump_backup() { return 1; }
: > "$COMPOSE_LOG"
output="$WORK/db-snapshot-fail.out"
if (cmd_db_migrate) > "$output" 2>&1; then
    fail "db-migrate must abort when the snapshot fails"
fi
assert_contains "$output" "Pre-migration backup failed"
if grep -q "alembic upgrade head" "$COMPOSE_LOG"; then
    fail "db-migrate must not run alembic after a failed snapshot"
fi

# ─── Case 5: a failed migration keeps the restore message ──────────────────

_pg_dump_backup() {
    mkdir -p "$(dirname "$1")"
    printf 'dump\n' > "$1"
    return 0
}
MIGRATION_RC=1
: > "$COMPOSE_LOG"
output="$WORK/db-migrate-fail.out"
if (cmd_db_migrate) > "$output" 2>&1; then
    fail "db-migrate must fail when alembic upgrade fails"
fi
assert_contains "$output" "Migration failed"
assert_contains "$output" "./nukelabctl restore ${WORK}/backups/pre-migrate-2.4.1-oldrev-"
assert_contains "$COMPOSE_LOG" "exec -T -e DATABASE_URL="
assert_contains "$COMPOSE_LOG" "alembic upgrade head"

# Execute the guarded ingress example with errexit and stubbed dependencies.
RUNBOOK="$ROOT/docs/operations/PRODUCTION-DEPLOYMENT.md"
mkdir "$WORK/ingress"
awk '
    /^   close_ingress\(\) \{/ { guard = 1 }
    guard && /^   ```$/ { exit }
    guard { sub(/^   /, ""); print }
' "$RUNBOOK" > "$WORK/ingress/guard.sh"
assert_contains "$WORK/ingress/guard.sh" 'open_and_verify_ingress "$TARGET_RELEASE"'
cat > "$WORK/ingress/nukelabctl" << 'BASH'
#!/bin/bash
printf 'verify\n' >> ingress.log
[ "${*: -1}" = '9.7.3' ] || exit 99
exit "$VERIFY_STATUS"
BASH
chmod +x "$WORK/ingress/nukelabctl"
cat > "$WORK/ingress/run.sh" << 'BASH'
set -euo pipefail
COMPOSE=(--project-name rehearsal)
NUKELAB_COMPOSE_BASE="docker compose --project-name rehearsal"
TARGET_RELEASE=9.7.3
timeout() { shift; "$@"; }
docker() {
    case " $* " in
        *" up "*) printf 'open\n' >> ingress.log; return "$START_STATUS" ;;
        *" stop "*) printf 'stop\n' >> ingress.log ;;
        *" ps "*) printf 'confirm\n' >> ingress.log; [ "$EXPECT_RUNNING" = false ] || echo traefik ;;
        *) return 99 ;;
    esac
}
source ./guard.sh
printf 'continue\n' >> ingress.log
BASH

(
    cd "$WORK/ingress"

    if START_STATUS=0 VERIFY_STATUS=1 EXPECT_RUNNING=false bash run.sh > run.log 2>&1; then
        fail "public verification failure must stop the cutover"
    fi
    [ "$(cat ingress.log)" = $'open\nverify\nstop\nconfirm' ] || fail "verification failure must close and confirm ingress before exiting"

    : > ingress.log
    if START_STATUS=1 VERIFY_STATUS=0 EXPECT_RUNNING=true bash run.sh > run.log 2>&1; then
        fail "Traefik startup failure must stop the cutover"
    fi
    [ "$(cat ingress.log)" = $'open\nstop\nconfirm' ] || fail "startup failure must attempt to close and confirm ingress"
    assert_contains run.log "Could not confirm ingress is closed"

    : > ingress.log
    START_STATUS=0 VERIFY_STATUS=0 EXPECT_RUNNING=false bash run.sh > run.log 2>&1
    [ "$(cat ingress.log)" = $'open\nverify\ncontinue' ] || fail "healthy cutover must preserve ingress"
)

# ─── Case 6: restore --stamp parsing and stopped-backend stamp ─────────────

# The dispatcher must treat --stamp as a value option so its revision is
# never mistaken for the backup-file target.
grep -Fq '"--stamp"' "$ROOT/nukelabctl" \
    || fail "dispatcher VALUE_OPTIONS must include --stamp"

# shellcheck source=../manage.d/restore.sh
source "$ROOT/scripts/manage.d/restore.sh"
testcompose() {
    printf '%s\n' "$*" >> "$COMPOSE_LOG"
    case " $* " in
        *" ps -q postgres"*) echo "cid-postgres" ;;
        *" ps -q backend"*) return 1 ;;
        *) return 0 ;;
    esac
}
: > "$COMPOSE_LOG"
printf 'checkpoint-dump\n' > "$WORK/checkpoint.sql"
(
    TARGET="$WORK/checkpoint.sql"
    EXTRA_ARGS=(--yes --stamp d42cf30ea917)
    parse_restore_args
    [ "$RESTORE_YES" = "true" ] || {
        echo "restore --yes not parsed" >&2
        exit 1
    }
    [ "$RESTORE_STAMP" = "d42cf30ea917" ] || {
        echo "restore --stamp not parsed: ${RESTORE_STAMP}" >&2
        exit 1
    }
    [ "$TARGET" = "$WORK/checkpoint.sql" ] || {
        echo "restore target changed: ${TARGET}" >&2
        exit 1
    }
    cmd_restore
) || fail "restore with a stopped backend must complete via a one-off stamp"
assert_contains "$COMPOSE_LOG" "DROP DATABASE IF EXISTS nukelab WITH (FORCE)"
assert_contains "$COMPOSE_LOG" "run --rm --no-deps -T backend python -m alembic stamp d42cf30ea917"

echo "test_upgrade_commands.sh: all assertions passed"
