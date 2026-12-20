#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause
#
# Hermetic regressions for `nukelabctl clean`: dry-run plans, scoped opt-in
# cleanup, protected-resource filtering, orphan confirmation, and fail-closed
# database behavior. All engine/database calls are bash stubs and fixtures.

# shellcheck disable=SC2034
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-clean-test.XXXXXX")"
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

# ─── Fixture environment ────────────────────────────────────────────────────

mkdir -p "$WORK/project" "$WORK/data-root"
DIR="$WORK/project"
CONTAINER_ENGINE="testengine"
COMPOSE="testcompose"
COMPOSE_ARGS=(-f "$ROOT/compose.yml")
DATABASE_USER="nukelab"
DATABASE_NAME="nukelab"
NUKELAB_VERSION="2.6.0"
NUKELAB_IMAGE_TAG="latest"
VOLUME_STORAGE_PATH=""
STATE_FILE="$WORK/.nukelab-state.sh"
DEV_COMPOSE_FILE="$WORK/.nukelab-dev-compose.yml"
FRONTEND_PID_FILE="$WORK/.frontend.pid"
USE_DEV_MODE=false
PROD_PROJECT_NAME="nukelab"
DEV_PROJECT_NAME="nukelab-dev"
COMPOSE_PROJECT_NAME="nukelab"

# shellcheck source=../lib.sh
source "$ROOT/scripts/lib.sh"
# shellcheck source=../manage.d/clean.sh
source "$ROOT/scripts/manage.d/clean.sh"

_nukelab_timeout() {
    shift
    "$@"
}

# Presentation stack does not exist in this hermetic fixture.
_is_stack_running() {
    return 1
}

NOW=$(date +%s)
OLD_EPOCH=$((NOW - 50 * 86400))
RECENT_EPOCH=$((NOW - 2 * 3600))
DATA_ROOT="$WORK/data-root"

repeat_hex() {
    printf "$1%.0s" $(seq 1 64)
}

IMG_RUNNING="sha256:$(repeat_hex a)"
IMG_CURRENT="sha256:$(repeat_hex b)"
IMG_ROLLBACK="sha256:$(repeat_hex c)"
IMG_TEMPLATE="sha256:$(repeat_hex d)"
IMG_APPROVED="sha256:$(repeat_hex e)"
IMG_DB_TEMPLATE="sha256:$(repeat_hex f)"
IMG_OLD="sha256:$(repeat_hex 1)"
IMG_DANGLING="sha256:$(repeat_hex 2)"
IMG_USED_STOPPED="sha256:$(repeat_hex 3)"
IMG_OTHER="sha256:$(repeat_hex 4)"
APPROVED_DIGEST="$(repeat_hex 5)"

ALLIED_ID="11111111-1111-1111-1111-111111111111"
SRVR_ID="22222222-2222-2222-2222-222222222222"
LIVE_SERVER_ID="33333333-3333-3333-3333-333333333333"
MISSING_SERVER_ID="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
MISSING_RUNNING_SERVER_ID="99999999-9999-9999-9999-999999999999"
ORPHAN_JOB_ID="dddddddd-dddd-dddd-dddd-dddddddddddd"
ORPHAN_VOL_ID="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
ORPHAN_BUSY_VOL_ID="cccccccc-cccc-cccc-cccc-cccccccccccc"
RECOVERY_VOL_ID="ffffffff-ffff-ffff-ffff-ffffffffffff"
RECOVERY_OP_ID="eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee"

SYSTEM_DF_FIXTURE=$'Images|50|6|92.31GB|54.41GB (58%)\nContainers|12|6|1.2GB|800MB (66%)\nLocal Volumes|33|16|339.2GB|12GB (3%)\nBuild Cache|210|0|43.51GB|43.51GB\n'

IMAGES_FIXTURE=$(
    printf '%s\n' \
        "$IMG_RUNNING|ghcr.io/nukehub-dev/nukelab-backend|2.6.0|2 days ago|100MB|" \
        "$IMG_CURRENT|ghcr.io/nukehub-dev/nukelab-frontend|2.6.0|3 days ago|50MB|" \
        "$IMG_ROLLBACK|ghcr.io/nukehub-dev/nukelab-backend|2.5.1|10 days ago|90MB|" \
        "$IMG_TEMPLATE|nukelab-environment-workspace|latest|5 days ago|1.2GB|" \
        "$IMG_APPROVED|registry.example/custom-runtime|v1|5 days ago|200MB|" \
        "$IMG_DB_TEMPLATE|registry.example/approved-template|latest|5 days ago|100MB|" \
        "$IMG_OLD|ghcr.io/nukehub-dev/nukelab-frontend|old-experiment|30 days ago|40MB|" \
        "$IMG_DANGLING|<none>|<none>|60 days ago|10MB|<none>" \
        "$IMG_USED_STOPPED|docker.io/library/redis|7-alpine|5 days ago|20MB|" \
        "$IMG_OTHER|docker.io/library/traefik|v3.7.19|5 days ago|30MB|"
)

CONTAINERS_FIXTURE=""
add_container() {
    CONTAINERS_FIXTURE+="$(printf '%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s|%s\n' "$@")"$'\n'
}
add_container c-backend "$IMG_RUNNING" "/nukelab-backend" true nukelab true "" "" "" "" "" "" "" "" "nukelab-postgres-data,nukelab-toolchain-v2-abc,nukelab-volume-orphan-busy,"
add_container c-stopped "$IMG_USED_STOPPED" "/nukelab-celery-beat" false nukelab true "" "" "" "" "" "" "" "" ""
add_container c-orphan "$IMG_OTHER" "/nukelab-server-24aab163-test-server" false "" true "$MISSING_SERVER_ID" "" "" "" "" "" "" "" "nukelab-volume-orphan,"
add_container c-orphan-job "$IMG_OTHER" "/nukelab-batch-job-orphan" false "" true "" "$ORPHAN_JOB_ID" "$ORPHAN_JOB_ID" "" "" "" "" "" ""
add_container c-orphan-running "$IMG_OTHER" "/nukelab-server-running-orphan" true "" true "$MISSING_RUNNING_SERVER_ID" "" "" "" "" "" "" "" ""
add_container c-live "$IMG_OTHER" "/nukelab-server-live" false "" true "$LIVE_SERVER_ID" "" "" "" "" "" "" "" "nukelab-volume-allied,"
add_container c-recovery "$IMG_OTHER" "/nukelab-recovery-$RECOVERY_OP_ID" false "" true "" "" "" "" "$RECOVERY_OP_ID" "" "" "" "nukelab-volume-recovery,"
PS_IDS_FIXTURE=$'c-backend\nc-stopped\nc-orphan\nc-orphan-job\nc-orphan-running\nc-live\nc-recovery\n'

VOLUMES_NAMES_FIXTURE=$'nukelab-volume-allied\nnukelab-volume-srvr\nnukelab-postgres-data\nnukelab-toolchain-v2-abc\nnukelab-volume-orphan\nnukelab-volume-orphan-busy\nnukelab-volume-recovery\nanonymous-unused\n'
VOLUMES_FIXTURE=""
add_volume() {
    VOLUMES_FIXTURE+="$(printf '%s|%s|%s|%s|%s|%s|%s\n' "$@")"$'\n'
}
add_volume nukelab-volume-allied local true "$ALLIED_ID" "" "" ""
add_volume nukelab-volume-srvr local true "$SRVR_ID" "" "" ""
add_volume nukelab-postgres-data local "" "" nukelab "" ""
add_volume nukelab-toolchain-v2-abc local true "" "" true "$IMG_TEMPLATE"
add_volume nukelab-volume-orphan local true "$ORPHAN_VOL_ID" "" "" ""
add_volume nukelab-volume-orphan-busy local true "$ORPHAN_BUSY_VOL_ID" "" "" ""
add_volume nukelab-volume-recovery local true "$RECOVERY_VOL_ID" "" "" ""
add_volume anonymous-unused local "" "" "" "" ""

DB_VOLUMES_FIXTURE=$(
    printf '%s\n' \
        "$ALLIED_ID|nukelab-volume-allied|5368709120|10737418240|active|$OLD_EPOCH" \
        "$SRVR_ID|nukelab-volume-srvr|2147483648||active|$RECENT_EPOCH"
)
DB_TEMPLATES_FIXTURE="registry.example/approved-template:latest|"$'\n'
DB_REVISIONS_FIXTURE="$(printf '%s|%s|%s|||||' "$IMG_APPROVED" "registry.example/custom-runtime@sha256:${APPROVED_DIGEST}" "registry.example/custom-runtime:v1")"$'\n'
DB_ORPHAN_REFS_FIXTURE=$(
    printf 'server|%s\n' "$LIVE_SERVER_ID"
    printf 'volume_ref|%s\n' "$RECOVERY_VOL_ID"
)

ENGINE_AVAILABLE=true
DB_AVAILABLE=true
ENGINE_LOG="$WORK/engine.log"
MUTATION_LOG="$WORK/mutation.log"
: > "$ENGINE_LOG"
: > "$MUTATION_LOG"

testengine() {
    printf '%s\n' "$*" >> "$ENGINE_LOG"
    local cmd="${1:-}"
    case "$cmd" in
        info)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            case "$*" in
                *DockerRootDir*) printf '%s\n' "$DATA_ROOT" ;;
                *Store.GraphRoot*) return 1 ;;
                *) return 0 ;;
            esac
            ;;
        system)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            [ "${2:-}" = "df" ] || return 1
            printf '%s' "$SYSTEM_DF_FIXTURE"
            ;;
        ps)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            case " $* " in
                *" -aq "*) printf '%s' "$PS_IDS_FIXTURE" ;;
                *) return 0 ;;
            esac
            ;;
        inspect)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            printf '%s' "$CONTAINERS_FIXTURE"
            ;;
        images)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            printf '%s' "$IMAGES_FIXTURE"
            ;;
        volume)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            case "${2:-}" in
                ls) printf '%s' "$VOLUMES_NAMES_FIXTURE" ;;
                inspect) printf '%s' "$VOLUMES_FIXTURE" ;;
                rm) printf 'MUTATE volume rm %s\n' "${3:-}" >> "$MUTATION_LOG" ;;
                *) return 1 ;;
            esac
            ;;
        image)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            [ "${2:-}" = "rm" ] || return 1
            printf 'MUTATE image rm %s\n' "${3:-}" >> "$MUTATION_LOG"
            ;;
        container)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            [ "${2:-}" = "rm" ] || return 1
            printf 'MUTATE container rm %s\n' "${3:-}" >> "$MUTATION_LOG"
            ;;
        builder)
            [ "$ENGINE_AVAILABLE" = true ] || return 1
            printf 'MUTATE builder %s\n' "$*" >> "$MUTATION_LOG"
            ;;
        *) return 1 ;;
    esac
}

testcompose() {
    [ "$DB_AVAILABLE" = true ] || return 1
    local sql="" prev="" arg
    for arg in "$@"; do
        if [ "$prev" = "-c" ]; then
            sql="$arg"
        fi
        prev="$arg"
    done
    case "$sql" in
        *"FROM volumes"*) printf '%s' "$DB_VOLUMES_FIXTURE" ;;
        *"FROM environment_templates"*) printf '%s' "$DB_TEMPLATES_FIXTURE" ;;
        *"FROM environment_revisions"*) printf '%s' "$DB_REVISIONS_FIXTURE" ;;
        *"server|"* | *"volume_ref|"*) printf '%s' "$DB_ORPHAN_REFS_FIXTURE" ;;
        *) return 1 ;;
    esac
}

run_clean() {
    local output="$1"
    shift
    (
        EXTRA_ARGS=("$@")
        TARGET=all
        CLEAN_YES=false
        CLEAN_DRY_RUN=false
        CLEAN_SCOPES=()
        CLEAN_SCOPE_SPECIFIED=false
        parse_clean_args
        cmd_clean
    ) > "$output" 2>&1
}

reset_logs() {
    : > "$ENGINE_LOG"
    : > "$MUTATION_LOG"
    printf 'state\n' > "$STATE_FILE"
}

# ─── Case 1: default dry-run lists only disposable resources ────────────────

reset_logs
out="$WORK/default-dry.txt"
run_clean "$out" --dry-run || fail "clean --dry-run failed"
assert_contains "$out" "Cleanup plan (dry-run; nothing will be removed)"
assert_contains "$out" "Scopes: stopped-containers build-cache dangling-images"
assert_contains "$out" "remove container nukelab-celery-beat (id=c-stopped)"
assert_contains "$out" "prune engine-wide builder cache (reported reclaimable: 43.51GB; advisory only)"
assert_contains "$out" "remove image ${IMG_DANGLING} (size=10MB)"
assert_contains "$out" "would clear local runtime state files"

# Protected images, volumes, old tags, and orphans are never listed for removal.
for needle in \
    "ghcr.io/nukehub-dev/nukelab-backend:2.5.1" \
    "nukelab-environment-workspace:latest" \
    "registry.example/custom-runtime:v1" \
    "registry.example/approved-template:latest" \
    "ghcr.io/nukehub-dev/nukelab-frontend:old-experiment" \
    "$IMG_RUNNING" "$IMG_CURRENT" "$IMG_ROLLBACK" "$IMG_TEMPLATE" "$IMG_APPROVED" \
    "$IMG_DB_TEMPLATE" "$IMG_OLD" "$IMG_USED_STOPPED" "$IMG_OTHER" \
    "nukelab-volume-allied" "nukelab-volume-srvr" "nukelab-postgres-data" \
    "nukelab-toolchain-v2-abc" "nukelab-volume-orphan" "nukelab-volume-recovery" \
    "nukelab-server-24aab163-test-server" "nukelab-server-live" "nukelab-server-running-orphan"; do
    assert_not_contains "$out" "$needle"
done
assert_not_contains "$out" "remove container nukelab-backend"
assert_equals "$(cat "$MUTATION_LOG")" "" "default dry-run mutation log"
[ -f "$STATE_FILE" ] || fail "dry-run must not remove local runtime state files"

# ─── Case 2: default apply removes only safe disposable resources ──────────

reset_logs
out="$WORK/default-apply.txt"
run_clean "$out" --yes || fail "clean --yes failed"
assert_contains "$out" "Cleanup complete"
assert_equals "$(cat "$MUTATION_LOG")" \
    "$(printf 'MUTATE container rm c-stopped\nMUTATE builder builder prune -f\nMUTATE image rm %s\n' "$IMG_DANGLING")" \
    "default clean mutations"
[ ! -e "$STATE_FILE" ] || fail "clean should clear local runtime state when stack is stopped"
if grep -Eq 'volume rm|image rm .*2\.5\.1|image rm .*nukelab-environment|image rm .*custom-runtime|image rm .*approved-template|container rm c-(orphan|live|recovery|backend)' "$MUTATION_LOG"; then
    fail "default clean touched a protected or opt-in resource"
fi

# ─── Case 3: old-tags opt-in scope never removes protected tags ────────────

reset_logs
out="$WORK/old-dry.txt"
run_clean "$out" --scope old-tags --dry-run || fail "old-tags dry-run failed"
assert_contains "$out" "Scopes: old-tags"
assert_contains "$out" "remove image tag ghcr.io/nukehub-dev/nukelab-frontend:old-experiment"
for needle in "2.5.1" "nukelab-environment-workspace" "custom-runtime" "approved-template" "2.6.0" "nukelab-volume-allied" "nukelab-server-24aab163-test-server"; do
    assert_not_contains "$out" "$needle"
done
assert_equals "$(cat "$MUTATION_LOG")" "" "old-tags dry-run mutation log"

reset_logs
out="$WORK/old-apply.txt"
run_clean "$out" --scope old-tags --yes || fail "old-tags apply failed"
assert_equals "$(cat "$MUTATION_LOG")" \
    "MUTATE image rm ghcr.io/nukehub-dev/nukelab-frontend:old-experiment" \
    "old-tags clean mutations"

# ─── Case 4: orphan report/cleanup with explicit confirmation ──────────────

reset_logs
out="$WORK/orphan-dry.txt"
run_clean "$out" --scope orphans --dry-run || fail "orphans dry-run failed"
assert_contains "$out" "Scopes: orphans"
assert_contains "$out" "remove orphan container nukelab-server-24aab163-test-server (id=c-orphan, state=stopped)"
assert_contains "$out" "remove orphan container nukelab-batch-job-orphan (id=c-orphan-job, state=stopped)"
assert_contains "$out" "remove orphan volume nukelab-volume-orphan (volume_id=${ORPHAN_VOL_ID})"
assert_contains "$out" "report-only/skipped: 2 orphan resource(s)"
for needle in \
    "nukelab-server-running-orphan" "nukelab-server-live" "nukelab-volume-allied" \
    "nukelab-volume-srvr" "nukelab-volume-orphan-busy" "nukelab-volume-recovery" \
    "nukelab-postgres-data" "nukelab-toolchain-v2-abc" "nukelab-backend"; do
    assert_not_contains "$out" "$needle"
done
assert_equals "$(cat "$MUTATION_LOG")" "" "orphans dry-run mutation log"

reset_logs
out="$WORK/orphan-apply.txt"
run_clean "$out" --scope orphans --yes || fail "orphans apply failed"
assert_equals "$(cat "$MUTATION_LOG")" \
    "$(printf 'MUTATE container rm c-orphan\nMUTATE container rm c-orphan-job\nMUTATE volume rm nukelab-volume-orphan\n')" \
    "orphans clean mutations (containers before volumes)"
if grep -Eq 'volume rm (nukelab-volume-allied|nukelab-postgres-data|nukelab-toolchain|nukelab-volume-orphan-busy|nukelab-volume-recovery)|container rm (c-backend|c-live|c-recovery|c-orphan-running)' "$MUTATION_LOG"; then
    fail "orphan cleanup touched a protected, running, in-use, or recovery resource"
fi

# ─── Case 5: scope parsing and invalid arguments ────────────────────────────

reset_logs
out="$WORK/comma-dry.txt"
run_clean "$out" --scope build-cache,stopped-containers --dry-run || fail "comma scope dry-run failed"
assert_contains "$out" "Scopes: build-cache stopped-containers"
assert_contains "$out" "[build-cache]"
assert_contains "$out" "[stopped-containers]"
assert_not_contains "$out" "[dangling-images]"
assert_not_contains "$out" "remove image ${IMG_DANGLING}"

out="$WORK/alias-dry.txt"
run_clean "$out" --scope dangling --dry-run || fail "dangling alias dry-run failed"
assert_contains "$out" "Scopes: dangling-images"
assert_contains "$out" "remove image ${IMG_DANGLING}"

if run_clean "$WORK/bad-scope.out" --scope nonsense --dry-run > /dev/null 2>&1; then
    fail "unknown clean scope must be rejected"
fi
assert_contains "$WORK/bad-scope.out" "Unknown scope for clean: nonsense"

if run_clean "$WORK/bad-opt.out" --bogus > /dev/null 2>&1; then
    fail "unknown clean option must be rejected"
fi
assert_contains "$WORK/bad-opt.out" "Unknown option for clean: --bogus"

if run_clean "$WORK/bad-target.out" extra > /dev/null 2>&1; then
    fail "clean positional argument must be rejected"
fi
assert_contains "$WORK/bad-target.out" "Unexpected argument: extra"

# ─── Case 6: destructive runs require confirmation without --yes ────────────

reset_logs
if run_clean "$WORK/no-confirm.out" --scope build-cache < /dev/null > /dev/null 2>&1; then
    fail "destructive clean without --yes must require confirmation"
fi
assert_contains "$WORK/no-confirm.out" "Clean requires confirmation"
assert_equals "$(cat "$MUTATION_LOG")" "" "unconfirmed clean mutation log"

# ─── Case 7: database unavailable fails closed for DB-dependent scopes ─────

DB_AVAILABLE=false
reset_logs
out="$WORK/nodb-default-dry.txt"
run_clean "$out" --dry-run || fail "default dry-run should succeed without DB metadata"
assert_contains "$out" "Skipping dangling-images: database metadata is unavailable"
assert_contains "$out" "remove container nukelab-celery-beat (id=c-stopped)"
assert_contains "$out" "prune engine-wide builder cache"
assert_not_contains "$out" "remove image ${IMG_DANGLING}"
assert_equals "$(cat "$MUTATION_LOG")" "" "no-db dry-run mutation log"

reset_logs
out="$WORK/nodb-default-apply.txt"
run_clean "$out" --yes || fail "default apply should still clean safe cache scope without DB metadata"
assert_equals "$(cat "$MUTATION_LOG")" \
    "$(printf 'MUTATE container rm c-stopped\nMUTATE builder builder prune -f\n')" \
    "no-db default clean mutations"
if grep -q "MUTATE image rm" "$MUTATION_LOG"; then
    fail "dangling image removal must fail closed when DB metadata is unavailable"
fi

for scope in dangling-images old-tags orphans; do
    reset_logs
    if run_clean "$WORK/nodb-${scope}.out" --scope "$scope" --dry-run > /dev/null 2>&1; then
        fail "clean --scope ${scope} must fail closed when database metadata is unavailable"
    fi
    assert_contains "$WORK/nodb-${scope}.out" "Cannot safely clean"
    assert_equals "$(cat "$MUTATION_LOG")" "" "no-db ${scope} mutation log"
done

reset_logs
out="$WORK/nodb-cache-dry.txt"
run_clean "$out" --scope build-cache --dry-run || fail "build-cache scope should not require DB metadata"
assert_contains "$out" "prune engine-wide builder cache"

DB_AVAILABLE=true

# ─── Case 8: help documents scopes and dry-run ──────────────────────────────

run_clean "$WORK/help.out" --help || fail "clean --help failed"
assert_contains "$WORK/help.out" "--dry-run"
assert_contains "$WORK/help.out" "--scope <name>"
assert_contains "$WORK/help.out" "dangling-images"
assert_contains "$WORK/help.out" "old-tags"
assert_contains "$WORK/help.out" "orphans"
assert_contains "$WORK/help.out" "never uses volume prune"

# ─── Case 9: dispatcher-style ERR trap remains safe ────────────────────────

reset_logs
out="$WORK/errtrap.txt"
(
    set -E
    trap '_error_trap' ERR
    EXTRA_ARGS=(--dry-run)
    TARGET=all
    CLEAN_YES=false
    CLEAN_DRY_RUN=false
    CLEAN_SCOPES=()
    CLEAN_SCOPE_SPECIFIED=false
    parse_clean_args
    cmd_clean
) > "$out" 2>&1 || fail "clean must not trip the dispatcher ERR trap"
assert_contains "$out" "Cleanup plan (dry-run; nothing will be removed)"
assert_equals "$(cat "$MUTATION_LOG")" "" "errtrap dry-run mutation log"

echo "PASS test_clean"
