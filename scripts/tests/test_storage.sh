#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause
#
# Hermetic regressions for `nukelabctl storage` and its read-only inventory
# classification. All engine and database calls are bash stubs and fixtures;
# no daemon, network, or running stack is required.

# shellcheck disable=SC2034
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-storage-test.XXXXXX")"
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
JWT_SECRET="storage-test-secret-never-print"
DATABASE_PASSWORD="storage-test-db-password-never-print"

# shellcheck source=../lib.sh
source "$ROOT/scripts/lib.sh"
# shellcheck source=../manage.d/storage.sh
source "$ROOT/scripts/manage.d/storage.sh"

# Run stubbed engine/compose functions directly instead of through timeout(1).
_nukelab_timeout() {
    shift
    "$@"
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
REVISION_DIGEST="$(repeat_hex 6)"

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
        "$IMG_RUNNING|ghcr.io/nukehub-dev/nukelab-backend|2.6.0|2 days ago|100MB|sha256:$(repeat_hex 7)" \
        "$IMG_CURRENT|ghcr.io/nukehub-dev/nukelab-frontend|2.6.0|3 days ago|50MB|sha256:$(repeat_hex 8)" \
        "$IMG_ROLLBACK|ghcr.io/nukehub-dev/nukelab-backend|2.5.1|10 days ago|90MB|sha256:$(repeat_hex 9)" \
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
COMPOSE_LOG="$WORK/compose.log"
MUTATION_LOG="$WORK/mutation.log"
: > "$ENGINE_LOG"
: > "$COMPOSE_LOG"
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
    printf '%s\n' "$*" >> "$COMPOSE_LOG"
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

run_storage() {
    local output="$1"
    shift
    (
        EXTRA_ARGS=("$@")
        TARGET=all
        STORAGE_JSON=false
        parse_storage_args
        cmd_storage
    ) > "$output" 2>&1
}

# ─── Case 1: read-only text report classifies and protects resources ────────

: > "$ENGINE_LOG"
: > "$COMPOSE_LOG"
: > "$MUTATION_LOG"
out="$WORK/storage.txt"
run_storage "$out" || fail "storage text report failed"
assert_contains "$out" "NukeLab storage report (read-only)"
assert_contains "$out" "Data root: ${DATA_ROOT}"
assert_contains "$out" "System usage"
assert_contains "$out" "Build Cache: total=210 active=0 size=43.51GB reclaimable=43.51GB"
assert_contains "$out" "reclaimable column is advisory only"

# Image classes and protection reasons.
assert_contains "$out" "ghcr.io/nukehub-dev/nukelab-backend:2.6.0 (id=${IMG_RUNNING}) [protected: running_service]"
assert_contains "$out" "ghcr.io/nukehub-dev/nukelab-frontend:2.6.0 (id=${IMG_CURRENT}) [protected: current_release_image]"
assert_contains "$out" "ghcr.io/nukehub-dev/nukelab-backend:2.5.1 (id=${IMG_ROLLBACK}) [protected: rollback_image]"
assert_contains "$out" "nukelab-environment-workspace:latest (id=${IMG_TEMPLATE}) [protected: environment_template]"
assert_contains "$out" "registry.example/custom-runtime:v1 (id=${IMG_APPROVED}) [protected: approved_revision]"
assert_contains "$out" "registry.example/approved-template:latest (id=${IMG_DB_TEMPLATE}) [protected: environment_template]"
assert_contains "$out" "ghcr.io/nukehub-dev/nukelab-frontend:old-experiment (id=${IMG_OLD})"
assert_contains "$out" "<dangling> (id=${IMG_DANGLING})"

# Protected image IDs are marked, disposable ones are not.
if grep -Fq "ghcr.io/nukehub-dev/nukelab-frontend:old-experiment (id=${IMG_OLD}) [protected" "$out"; then
    fail "old tag must not be classified as protected while DB metadata is available"
fi
if grep -Fq "<dangling> (id=${IMG_DANGLING}) [protected" "$out"; then
    fail "unreferenced dangling image must not be classified as protected"
fi

# Volume totals, quota, last-mounted age/dormancy, and engine classes.
assert_contains "$out" "Totals: 2 DB-backed volumes, recorded 7.00 GiB, quota 10.00 GiB (1 without quota)"
assert_contains "$out" "nukelab-volume-allied: recorded=5.00 GiB quota=10.00 GiB status=active last_mounted=50d ago [dormant]"
assert_contains "$out" "nukelab-volume-srvr: recorded=2.00 GiB quota=unlimited status=active last_mounted=2h ago"
if grep -Fq "nukelab-volume-srvr: recorded=2.00 GiB quota=unlimited status=active last_mounted=2h ago [dormant]" "$out"; then
    fail "recently mounted volume must not be marked dormant"
fi
assert_contains "$out" "db_user_volume=2"
assert_contains "$out" "shared_compose_volume=1"
assert_contains "$out" "toolchain_cache=1"
assert_contains "$out" "recovery_referenced_volume=1"
assert_contains "$out" "orphan_volume=2"
assert_contains "$out" "external_volume=1"

# Orphan report lists only resources absent from the DB.
assert_contains "$out" "orphan container: nukelab-server-24aab163-test-server (id=c-orphan, state=stopped, server_id=${MISSING_SERVER_ID}, job_id=none, launch_id=none)"
assert_contains "$out" "orphan container: nukelab-batch-job-orphan (id=c-orphan-job, state=stopped, server_id=none, job_id=${ORPHAN_JOB_ID}, launch_id=none)"
assert_contains "$out" "orphan container: nukelab-server-running-orphan (id=c-orphan-running, state=running"
assert_contains "$out" "orphan volume: nukelab-volume-orphan (volume_id=${ORPHAN_VOL_ID}, in_use=yes)"
assert_contains "$out" "orphan volume: nukelab-volume-orphan-busy (volume_id=${ORPHAN_BUSY_VOL_ID}, in_use=yes)"
assert_not_contains "$out" "orphan volume: nukelab-volume-allied"
assert_not_contains "$out" "orphan volume: nukelab-volume-recovery"
assert_not_contains "$out" "orphan volume: nukelab-postgres-data"
assert_not_contains "$out" "orphan container: nukelab-server-live"
assert_not_contains "$out" "orphan container: nukelab-recovery-"

# No secrets, no mutation, no writes.
assert_not_contains "$out" "storage-test-secret-never-print"
assert_not_contains "$out" "storage-test-db-password-never-print"
assert_not_contains "$out" "JWT_SECRET="
assert_not_contains "$out" "DATABASE_PASSWORD"
assert_equals "$(cat "$MUTATION_LOG")" "" "storage report mutation log"
if grep -Eq 'MUTATE|builder prune|image rm|volume rm|container rm' "$ENGINE_LOG"; then
    fail "storage report invoked a mutating engine call"
fi
if grep -Eq 'DELETE|UPDATE|INSERT|DROP|TRUNCATE' "$COMPOSE_LOG"; then
    fail "storage report sent a non-read-only SQL statement"
fi

# ─── Case 2: JSON report is valid and contains the same classifications ───

: > "$MUTATION_LOG"
json="$WORK/storage.json"
run_storage "$json" --json || fail "storage --json failed"
[ "$(head -c 1 "$json")" = "{" ] || fail "storage --json stdout must begin with JSON object"
assert_not_contains "$json" "storage-test-secret-never-print"
python3 - "$json" "$IMG_RUNNING" "$IMG_CURRENT" "$IMG_ROLLBACK" "$IMG_TEMPLATE" "$IMG_APPROVED" "$IMG_DB_TEMPLATE" "$IMG_OLD" "$IMG_DANGLING" << 'PY'
import json
import sys

(
    path,
    img_running,
    img_current,
    img_rollback,
    img_template,
    img_approved,
    img_db_template,
    img_old,
    img_dangling,
) = sys.argv[1:]
with open(path, encoding="utf-8") as handle:
    data = json.load(handle)

assert data["schema"] == "nukelab.storage/v1"
assert data["docker"]["available"] is True
assert data["docker"]["build_cache"]["size"] == "43.51GB"
assert data["docker"]["build_cache"]["reclaimable"] == "43.51GB"
images = data["docker"]["images"]

# Class membership and protection flags.
by = {}
for cls, items in images.items():
    for item in items:
        by[item["id"]] = (cls, item["protected"], item["protection"])
assert by[img_running] == ("running", True, "running_service"), by[img_running]
assert by[img_current][0] == "current_release" and by[img_current][1] is True, by[img_current]
assert by[img_rollback] == ("rollback", True, "rollback_image"), by[img_rollback]
assert by[img_template] == ("environment_template", True, "environment_template"), by[img_template]
assert by[img_approved] == ("approved_revision", True, "approved_revision"), by[img_approved]
assert by[img_db_template] == ("environment_template", True, "environment_template"), by[img_db_template]
assert by[img_old][0] == "old_tag" and by[img_old][1] is False, by[img_old]
assert by[img_dangling][0] == "dangling" and by[img_dangling][1] is False, by[img_dangling]

assert data["host"]["data_root"].endswith("/data-root"), data["host"]["data_root"]
assert data["volumes"]["database"] == "available"
assert data["volumes"]["totals"]["count"] == 2
assert data["volumes"]["totals"]["recorded_bytes"] == 5368709120 + 2147483648
assert data["volumes"]["totals"]["quota_bytes"] == 10737418240
assert data["volumes"]["totals"]["quota_unlimited_count"] == 1
largest = data["volumes"]["largest"]
assert [v["name"] for v in largest] == ["nukelab-volume-allied", "nukelab-volume-srvr"]
assert largest[0]["protected"] is True and largest[0]["dormant"] is True
assert largest[0]["quota_bytes"] == 10737418240
assert largest[1]["quota_bytes"] is None and largest[1]["dormant"] is False
assert data["volumes"]["classes"]["toolchain_cache"] == 1
assert data["volumes"]["classes"]["shared_compose_volume"] == 1
assert data["volumes"]["classes"]["orphan_volume"] == 2
assert data["orphans"]["database"] == "available"
orphan_containers = {item["name"]: item for item in data["orphans"]["containers"]}
assert "nukelab-server-24aab163-test-server" in orphan_containers
assert orphan_containers["nukelab-server-24aab163-test-server"]["state"] == "stopped"
assert orphan_containers["nukelab-server-running-orphan"]["state"] == "running"
assert "nukelab-server-live" not in orphan_containers
orphan_volumes = {item["name"]: item for item in data["orphans"]["volumes"]}
assert set(orphan_volumes) == {"nukelab-volume-orphan", "nukelab-volume-orphan-busy"}
assert "nukelab-volume-allied" not in orphan_volumes
assert orphan_volumes["nukelab-volume-orphan"]["in_use"] is True
PY
assert_equals "$(cat "$MUTATION_LOG")" "" "storage --json mutation log"

# ─── Case 3: DB unavailable fails closed in classification ─────────────────

DB_AVAILABLE=false
: > "$MUTATION_LOG"
out="$WORK/storage-nodb.txt"
run_storage "$out" || fail "storage report should succeed without database metadata"
assert_contains "$out" "Volume metadata database: unavailable"
assert_contains "$out" "Orphan report"
assert_contains "$out" "Database metadata: unavailable"
assert_contains "$out" "(id=${IMG_DANGLING}) [protected: revision_metadata_unavailable]"
assert_contains "$out" "(id=${IMG_OLD}) [protected: revision_metadata_unavailable]"
assert_equals "$(cat "$MUTATION_LOG")" "" "storage no-db mutation log"
json_nodb="$WORK/storage-nodb.json"
run_storage "$json_nodb" --json || fail "storage --json should succeed without database metadata"
python3 - "$json_nodb" << 'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
assert data["volumes"]["database"] == "unavailable"
assert data["orphans"]["database"] == "unavailable"
assert data["orphans"]["containers"] == []
assert data["orphans"]["volumes"] == []
PY

# ─── Case 4: engine unavailable is reported read-only ───────────────────────

ENGINE_AVAILABLE=false
: > "$MUTATION_LOG"
out="$WORK/storage-noengine.txt"
run_storage "$out" || fail "storage report should succeed when engine is unavailable"
assert_contains "$out" "Engine is unavailable"
assert_contains "$out" "Host filesystems"
assert_contains "$out" "Database metadata: unavailable"
assert_equals "$(cat "$MUTATION_LOG")" "" "storage no-engine mutation log"
json_noengine="$WORK/storage-noengine.json"
run_storage "$json_noengine" --json || fail "storage --json should succeed when engine is unavailable"
python3 - "$json_noengine" << 'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
assert data["docker"]["available"] is False
assert data["docker"]["images_available"] is False
assert data["volumes"]["database"] == "unavailable"
PY
ENGINE_AVAILABLE=true
DB_AVAILABLE=true

# ─── Case 5: option parsing and help ────────────────────────────────────────

if run_storage "$WORK/bad.out" --bogus > /dev/null 2>&1; then
    fail "storage --bogus must be rejected"
fi
assert_contains "$WORK/bad.out" "Unknown option for storage: --bogus"

if run_storage "$WORK/bad-target.out" unexpected > /dev/null 2>&1; then
    fail "storage unexpected positional argument must be rejected"
fi
assert_contains "$WORK/bad-target.out" "Unexpected argument for storage: unexpected"

run_storage "$WORK/help.out" --help || fail "storage --help failed"
assert_contains "$WORK/help.out" "read-only storage report"
assert_contains "$WORK/help.out" "--json"

# ─── Case 6: dispatcher-style ERR trap and empty DB results stay safe ───────

saved_volumes="$DB_VOLUMES_FIXTURE"
saved_templates="$DB_TEMPLATES_FIXTURE"
saved_revisions="$DB_REVISIONS_FIXTURE"
DB_VOLUMES_FIXTURE=""
DB_TEMPLATES_FIXTURE=""
DB_REVISIONS_FIXTURE=""
out="$WORK/empty-db-errtrap.txt"
(
    set -E
    trap '_error_trap' ERR
    EXTRA_ARGS=(--json)
    TARGET=all
    STORAGE_JSON=false
    parse_storage_args
    cmd_storage
) > "$out" 2>&1 || fail "storage must not trip the dispatcher ERR trap on empty DB tables"
python3 - "$out" << 'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    data = json.load(handle)
assert data["volumes"]["database"] == "available"
assert data["volumes"]["totals"]["count"] == 0
assert data["orphans"]["database"] == "available"
PY
DB_VOLUMES_FIXTURE="$saved_volumes"
DB_TEMPLATES_FIXTURE="$saved_templates"
DB_REVISIONS_FIXTURE="$saved_revisions"

echo "PASS test_storage"
