#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# The sourced rehearsal helpers read harness globals dynamically; shellcheck
# cannot follow that contract across the source boundary.
# shellcheck disable=SC2030,SC2031,SC2034,SC2329

# Hermetic contract checks for scripts/ci/upgrade-rehearsal.sh.
# No Docker daemon, network, or running stack is required.

set -euo pipefail

# Contract checks must be hermetic even when the workflow exports rehearsal
# controls for later steps.
unset COMPOSE CONTAINER_ENGINE
while IFS= read -r _rehearsal_var; do
    [ -n "$_rehearsal_var" ] && unset "$_rehearsal_var"
done < <(compgen -e | grep -E '^REHEARSAL_' || true)
unset _rehearsal_var

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" > /dev/null 2>&1 && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." > /dev/null 2>&1 && pwd)"
REHEARSAL="$REPO_ROOT/scripts/ci/upgrade-rehearsal.sh"
OVERLAY_CHECK="$REPO_ROOT/scripts/ci/fixtures/verify_overlay.py"
TMP_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-rehearsal-test.XXXXXX")"
PASS_COUNT=0

cleanup() {
    rm -rf "$TMP_ROOT"
}
trap cleanup EXIT

fail() {
    printf 'FAILED: %s\n' "$*" >&2
    exit 1
}

pass() {
    PASS_COUNT=$((PASS_COUNT + 1))
    printf 'ok - %s\n' "$*"
}

assert_file() {
    [ -f "$1" ] || fail "expected file: $1"
    pass "file exists: ${1#"$TMP_ROOT/"}"
}

assert_contains() {
    local file="$1" needle="$2" label="$3"
    grep -Fq -- "$needle" "$file" || fail "${label}: missing '${needle}' in ${file}"
    pass "${label}: ${needle}"
}

assert_not_contains() {
    local file="$1" needle="$2" label="$3"
    if grep -Fq -- "$needle" "$file"; then
        fail "${label}: unexpected '${needle}' in ${file}"
    fi
    pass "${label}: absent ${needle}"
}

run_expect_failure() {
    local label="$1"
    shift
    if "$@" > "$TMP_ROOT/expected-failure.log" 2>&1; then
        fail "${label}: command unexpectedly succeeded"
    fi
    pass "${label}: refused"
}

# ── Syntax and help ────────────────────────────────────────────────────────

bash -n "$REHEARSAL" || fail "bash -n scripts/ci/upgrade-rehearsal.sh"
pass "bash -n rehearsal script"
python3 -m py_compile "$OVERLAY_CHECK" \
    "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" || fail "python fixture syntax"
pass "python fixture syntax"

"$REHEARSAL" --help > "$TMP_ROOT/help.txt"
for subcommand in prepare forward fallback verify cleanup all; do
    assert_contains "$TMP_ROOT/help.txt" "$subcommand" "help lists ${subcommand}"
done
for input in REHEARSAL_PROJECT REHEARSAL_INJECT REHEARSAL_PREVIOUS_HEAD REHEARSAL_EXPECTED_HEAD REHEARSAL_UPGRADE_TIMEOUT_SECONDS REHEARSAL_STRICT REHEARSAL_FORCE_DB_MIGRATE_FAILURE REHEARSAL_INJECT_STOP_FAILURE REHEARSAL_INJECT_CHECKPOINT_FAILURE REHEARSAL_INJECT_HISTORICAL_HEARTBEAT COMPOSE; do
    assert_contains "$TMP_ROOT/help.txt" "$input" "help documents ${input}"
done
for injection_name in session-loss migration-kill writer-failure; do
    assert_contains "$TMP_ROOT/help.txt" "$injection_name" "help documents injection ${injection_name}"
done
run_expect_failure "unknown injection value" \
    env REHEARSAL_PROJECT="nukelab-rehearsal-bogus" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/bogus-inject" \
    REHEARSAL_DRY_RUN=true \
    REHEARSAL_INJECT=bogus-injection \
    "$REHEARSAL" prepare
run_expect_failure "unknown subcommand" "$REHEARSAL" nonsense

# ── Project isolation refusal ──────────────────────────────────────────────

for unsafe in nukelab nukelab-dev nukelab-build "   "; do
    run_expect_failure "unsafe project '${unsafe}'" \
        env REHEARSAL_PROJECT="$unsafe" \
        REHEARSAL_WORK_DIR="$TMP_ROOT/unsafe" \
        REHEARSAL_DRY_RUN=true \
        "$REHEARSAL" prepare
done

# ── Dry-run overlay generation ─────────────────────────────────────────────

WORK="$TMP_ROOT/work"
PROJECT="nukelab-rehearsal-contract"
REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$WORK" \
    REHEARSAL_DRY_RUN=true \
    REHEARSAL_INJECT=failed-startup,interrupted,session-loss,migration-kill,writer-failure \
    "$REHEARSAL" prepare > "$TMP_ROOT/prepare.log"

assert_file "$WORK/compose.rehearsal.yml"
assert_file "$WORK/compose.rehearsal-images.yml"
assert_file "$WORK/compose.rehearsal-site.yml"
assert_file "$WORK/rehearsal.env"
assert_file "$WORK/summary.env"
assert_file "$WORK/summary.json"

OVERLAY="$WORK/compose.rehearsal.yml"
for service in traefik postgres redis backend backend-test frontend celery-worker celery-beat; do
    assert_contains "$OVERLAY" "container_name: ${PROJECT}-${service}" "container name ${service}"
done
for volume in postgres-data letsencrypt uploads user-secrets server-secrets xfs-projects; do
    assert_contains "$OVERLAY" "name: ${PROJECT}-${volume}" "volume name ${volume}"
done
assert_contains "$OVERLAY" "name: ${PROJECT}-network" "rehearsal network name"
assert_contains "$OVERLAY" "127.0.0.1:18080:80" "HTTP host port"
assert_contains "$OVERLAY" "127.0.0.1:18443:443" "HTTPS host port"
assert_contains "$WORK/compose.rehearsal-images.yml" 'pull_policy: never' "image pull policy"
assert_contains "$WORK/compose.rehearsal-site.yml" "ghcr.io/nukehub-dev/nukelab-backend@sha256:" "digest-pinned site backend fixture"
assert_contains "$WORK/compose.rehearsal-site.yml" "ghcr.io/nukehub-dev/nukelab-frontend@sha256:" "digest-pinned site frontend fixture"
assert_contains "$WORK/compose.rehearsal-site.yml" "image:" "site overlay image pins"
assert_contains "$WORK/rehearsal.env" "COMPOSE_OVERLAYS=${WORK}/compose.rehearsal.yml ${WORK}/compose.rehearsal-images.yml ${WORK}/compose.rehearsal-site.yml" "site overlay in COMPOSE_OVERLAYS"
assert_contains "$WORK/rehearsal.env" "VOLUME_STORAGE_PATH=${WORK}/volumes" "private volume storage"
assert_contains "$WORK/rehearsal.env" "AUTO_CREATE_TABLES=false" "explicit migrations"
assert_contains "$WORK/rehearsal.env" "DOCKER_NETWORK=${PROJECT}-network" "spawned network isolation"
assert_contains "$WORK/rehearsal.env" "NUKELAB_IMAGE_TAG=rehearsal-${PROJECT}-previous" "project-scoped image tag"
assert_not_contains "$WORK/rehearsal.env" "DATABASE_HOST=db" "no production database host"
assert_contains "$WORK/summary.env" "REHEARSAL_STATUS=prepared" "prepared status"
assert_contains "$WORK/summary.env" "REHEARSAL_PREVIOUS_HEAD=d42cf30ea917" "previous head default"
assert_contains "$WORK/summary.env" "REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42" "candidate head default"
assert_contains "$WORK/summary.env" "REHEARSAL_UPGRADE_RECORD_DIR=${WORK}/upgrade-record" "upgrade record dir evidence"
assert_contains "$WORK/summary.env" "REHEARSAL_CTL_ISOLATION=" "capability record"
assert_contains "$WORK/summary.env" "REHEARSAL_STRICT=true" "strict mode default"
assert_contains "$WORK/summary.env" "REHEARSAL_INJECT=failed-startup,interrupted,session-loss,migration-kill,writer-failure" "injection list recorded"

# ── One resolved Compose command ───────────────────────────────────────────

FAKE_COMPOSE="$TMP_ROOT/fake-compose"
FAKE_COMPOSE_LOG="$TMP_ROOT/fake-compose.log"
export FAKE_COMPOSE_LOG
: > "$FAKE_COMPOSE_LOG"
cat > "$FAKE_COMPOSE" << 'EOF'
#!/bin/bash
printf '%s\n' "$*" >> "${FAKE_COMPOSE_LOG:?}"
case "${1:-}" in
    version) printf '2.26.1-fake\n' ;;
    --version) printf 'fake-compose 2.26.1\n' ;;
esac
exit 0
EOF
chmod +x "$FAKE_COMPOSE"

COMPOSE_WORK="$TMP_ROOT/compose-work"
COMPOSE="$FAKE_COMPOSE" \
    REHEARSAL_PROJECT="${PROJECT}-compose" \
    REHEARSAL_WORK_DIR="$COMPOSE_WORK" \
    REHEARSAL_DRY_RUN=true \
    "$REHEARSAL" prepare > "$TMP_ROOT/prepare-compose.log"
assert_contains "$COMPOSE_WORK/summary.env" "REHEARSAL_COMPOSE_EXECUTABLE=${FAKE_COMPOSE}" "compose executable evidence"
assert_contains "$COMPOSE_WORK/summary.env" "REHEARSAL_COMPOSE_VERSION=2.26.1-fake" "compose version evidence"
assert_contains "$FAKE_COMPOSE_LOG" "version --short" "provided Compose command probed"

# ── Summary parsing and consistency ────────────────────────────────────────

REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$WORK" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify > "$TMP_ROOT/verify-prepared.log"
pass "prepared evidence verifies"

cp -R "$WORK" "$TMP_ROOT/missing"
grep -v '^REHEARSAL_SCHEMA_VERSION=' "$TMP_ROOT/missing/summary.env" > "$TMP_ROOT/missing/summary.env.tmp"
mv "$TMP_ROOT/missing/summary.env.tmp" "$TMP_ROOT/missing/summary.env"
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/missing/summary.env" "$TMP_ROOT/missing/summary.json"
run_expect_failure "missing evidence key" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/missing" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify

cp -R "$WORK" "$TMP_ROOT/mismatch"
printf '{"unexpected": "value"}\n' > "$TMP_ROOT/mismatch/summary.json"
run_expect_failure "mismatched summary.json" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/mismatch" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify

# A complete forwarded fixture summary must parse and verify.
FORWARDED="$TMP_ROOT/forwarded"
mkdir -p "$FORWARDED"
CHECKPOINT="$FORWARDED/checkpoint-test.dump"
printf 'rehearsal checkpoint fixture\n' > "$CHECKPOINT"
CHECKPOINT_HASH="$(sha256sum "$CHECKPOINT" | awk '{ print $1 }')"
cat > "$FORWARDED/summary.env" << EOF
REHEARSAL_SCHEMA_VERSION=1
REHEARSAL_STATUS=forwarded
REHEARSAL_PROJECT=${PROJECT}
REHEARSAL_WORK_DIR=${FORWARDED}
REHEARSAL_PREVIOUS_VERSION=2.4.0
REHEARSAL_CANDIDATE_VERSION=2.4.1
REHEARSAL_BASELINE_REVISION=0af8d939f206
REHEARSAL_EXPECTED_HEAD=d42cf30ea917
REHEARSAL_STRICT=true
REHEARSAL_COMMIT=bb921b2800f5c353cf883fea1abcb8cf54b575e3
REHEARSAL_COMPOSE_EXECUTABLE=/usr/local/libexec/docker-compose-2.26.1
REHEARSAL_COMPOSE_VERSION=2.26.1
REHEARSAL_SHIPPED_PATH=available
REHEARSAL_DB_MIGRATE_MODE=nukelabctl
REHEARSAL_DOCTOR_FORWARD_MODE=nukelabctl
REHEARSAL_FIXTURE_WRITE_SHA256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
REHEARSAL_FORWARD_FIXTURE_SHA256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
REHEARSAL_MODE=head-upgrade
REHEARSAL_INITIAL_REVISION_OBSERVED=d42cf30ea917
REHEARSAL_FORWARD_REVISION_OBSERVED=d42cf30ea917
REHEARSAL_CHECKPOINT_FILE=checkpoint-test.dump
REHEARSAL_CHECKPOINT_SHA256=${CHECKPOINT_HASH}
REHEARSAL_CHECK_PREPARE=pass
REHEARSAL_CHECK_INITIAL_SCHEMA=pass
REHEARSAL_CHECK_FORWARD=pass
REHEARSAL_CHECK_WORKER_HEARTBEAT=pass
REHEARSAL_CHECK_PUBLIC_VERSION=pass
REHEARSAL_CHECK_CHECKPOINT=pass
REHEARSAL_CHECK_CHECKPOINT_VERIFIED=pass
REHEARSAL_CHECK_INGRESS_STOP=pass
REHEARSAL_CHECK_SCHEMA_HEAD=pass
REHEARSAL_CHECK_SETTINGS_CONTRACT=pass
REHEARSAL_CHECK_WORKER_SESSION_CONFIG=pass
REHEARSAL_CHECK_CANDIDATE_MIGRATION=pass
REHEARSAL_CHECK_LIVE_WORK_GUARD_BLOCK=pass
REHEARSAL_CHECK_COLD_MAINTENANCE=pass
REHEARSAL_CHECK_MAINTENANCE_PERSISTED=pass
REHEARSAL_CHECK_MAINTENANCE_BACKEND_HEALTH=pass
REHEARSAL_CHECK_MAINTENANCE_CELERY_START=pass
REHEARSAL_CHECK_MAINTENANCE_WORKER_HEARTBEAT=pass
REHEARSAL_CHECK_MAINTENANCE_LOCAL_DOCTOR=pass
REHEARSAL_CHECK_MAINTENANCE_LOCAL_DOCTOR_STRICT=pass
REHEARSAL_CHECK_MAINTENANCE_PRIVATE_CLEAR=pass
REHEARSAL_CHECK_MAINTENANCE_PUBLIC_CLOSED=pass
REHEARSAL_CHECK_MAINTENANCE_PUBLIC_VERIFIED=pass
REHEARSAL_CHECK_MAINTENANCE_FRONTEND_READY=pass
REHEARSAL_CHECK_FORWARD_FIXTURE_WRITE=pass
REHEARSAL_CHECK_PRE_UPGRADE=pass
REHEARSAL_SETTINGS_PREVIOUS=pass
REHEARSAL_SETTINGS_CANDIDATE=pass
REHEARSAL_SETTINGS_MISSING_SESSION=pass
REHEARSAL_OLDER_SCHEMA_CHECK=skipped
REHEARSAL_PREPARE_SECONDS=12.500
REHEARSAL_FORWARD_SECONDS=34.250
REHEARSAL_OUTAGE_SECONDS=21.750
EOF
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$FORWARDED/summary.env" "$FORWARDED/summary.json"
REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$FORWARDED" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify > "$TMP_ROOT/verify-forwarded.log"
pass "forwarded evidence verifies"

cp -R "$FORWARDED" "$TMP_ROOT/wrong-head"
sed -i 's/^REHEARSAL_FORWARD_REVISION_OBSERVED=.*/REHEARSAL_FORWARD_REVISION_OBSERVED=deadbeefcafe/' \
    "$TMP_ROOT/wrong-head/summary.env"
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/wrong-head/summary.env" "$TMP_ROOT/wrong-head/summary.json"
run_expect_failure "inconsistent forward revision" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/wrong-head" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify

cp -R "$FORWARDED" "$TMP_ROOT/bad-hash"
printf 'tampered\n' >> "$TMP_ROOT/bad-hash/checkpoint-test.dump"
run_expect_failure "tampered checkpoint hash" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/bad-hash" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify

cp -R "$FORWARDED" "$TMP_ROOT/cleaned-failed"
sed -i 's/^REHEARSAL_STATUS=forwarded/REHEARSAL_STATUS=cleaned/' \
    "$TMP_ROOT/cleaned-failed/summary.env"
cat >> "$TMP_ROOT/cleaned-failed/summary.env" << 'EOF'
REHEARSAL_STATUS_BEFORE_CLEANUP=failed
REHEARSAL_FALLBACK_FIXTURE_SHA256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
REHEARSAL_DOCTOR_FALLBACK_MODE=nukelabctl
REHEARSAL_CHECK_FALLBACK=pass
REHEARSAL_CHECK_FALLBACK_WORKER_HEARTBEAT=pass
REHEARSAL_CHECK_FALLBACK_FIXTURE_WRITE=pass
REHEARSAL_CHECK_FALLBACK_FIXTURE_ROW=pass
REHEARSAL_CHECK_FALLBACK_SCHEMA_HEAD=pass
REHEARSAL_CHECK_NO_RESTORE=pass
EOF
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/cleaned-failed/summary.env" "$TMP_ROOT/cleaned-failed/summary.json"
run_expect_failure "cleanup preserves a failed rehearsal result" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/cleaned-failed" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify
assert_contains "$TMP_ROOT/expected-failure.log" \
    "cleanup preserved a failed rehearsal" \
    "cleanup preserves the failed result"

# A schema-changing forwarded fixture driven by the shipped controller must
# also parse and verify (extended evidence, same summary schema version).
SCHEMA_FORWARDED="$TMP_ROOT/schema-forwarded"
mkdir -p "$SCHEMA_FORWARDED/upgrade-record"
printf 'schema-changing checkpoint fixture\n' > "$SCHEMA_FORWARDED/upgrade-record/checkpoint-d42cf30ea917-test.dump"
SCHEMA_CHECKPOINT_HASH="$(sha256sum "$SCHEMA_FORWARDED/upgrade-record/checkpoint-d42cf30ea917-test.dump" | awk '{ print $1 }')"
cat > "$SCHEMA_FORWARDED/summary.env" << EOF
REHEARSAL_SCHEMA_VERSION=1
REHEARSAL_STATUS=forwarded
REHEARSAL_PROJECT=${PROJECT}
REHEARSAL_WORK_DIR=${SCHEMA_FORWARDED}
REHEARSAL_PREVIOUS_VERSION=2.4.1
REHEARSAL_CANDIDATE_VERSION=2.5.0
REHEARSAL_BASELINE_REVISION=0af8d939f206
REHEARSAL_PREVIOUS_HEAD=d42cf30ea917
REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
REHEARSAL_STRICT=true
REHEARSAL_COMMIT=bb921b2800f5c353cf883fea1abcb8cf54b575e3
REHEARSAL_COMPOSE_EXECUTABLE=/usr/local/libexec/docker-compose-2.26.1
REHEARSAL_COMPOSE_VERSION=2.26.1
REHEARSAL_SHIPPED_PATH=available
REHEARSAL_DB_MIGRATE_MODE=nukelabctl
REHEARSAL_DOCTOR_FORWARD_MODE=nukelabctl
REHEARSAL_UPGRADE_CONTROLLER_MODE=nukelabctl-upgrade
REHEARSAL_UPGRADE_RECORD_DIR=${SCHEMA_FORWARDED}/upgrade-record
REHEARSAL_UPGRADE_PHASE=complete
REHEARSAL_UPGRADE_PRE_REVISION=d42cf30ea917
REHEARSAL_UPGRADE_POST_MIGRATE_REVISION=c21f9e8a7b42
REHEARSAL_FIXTURE_WRITE_SHA256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
REHEARSAL_FORWARD_FIXTURE_SHA256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
REHEARSAL_MODE=schema-upgrade
REHEARSAL_INITIAL_REVISION_OBSERVED=d42cf30ea917
REHEARSAL_FORWARD_REVISION_OBSERVED=c21f9e8a7b42
REHEARSAL_CHECKPOINT_FILE=upgrade-record/checkpoint-d42cf30ea917-test.dump
REHEARSAL_CHECKPOINT_SHA256=${SCHEMA_CHECKPOINT_HASH}
REHEARSAL_CHECK_PREPARE=pass
REHEARSAL_CHECK_INITIAL_SCHEMA=pass
REHEARSAL_CHECK_FORWARD=pass
REHEARSAL_CHECK_FORWARD_CONTROLLER=pass
REHEARSAL_CHECK_WORKER_HEARTBEAT=pass
REHEARSAL_CHECK_PUBLIC_VERSION=pass
REHEARSAL_CHECK_CHECKPOINT=pass
REHEARSAL_CHECK_CHECKPOINT_VERIFIED=pass
REHEARSAL_CHECK_INGRESS_STOP=pass
REHEARSAL_CHECK_SCHEMA_HEAD=pass
REHEARSAL_CHECK_SETTINGS_CONTRACT=pass
REHEARSAL_CHECK_WORKER_SESSION_CONFIG=pass
REHEARSAL_CHECK_CANDIDATE_MIGRATION=pass
REHEARSAL_CHECK_LIVE_WORK_GUARD_BLOCK=pass
REHEARSAL_CHECK_COLD_MAINTENANCE=pass
REHEARSAL_CHECK_MAINTENANCE_PERSISTED=pass
REHEARSAL_CHECK_MAINTENANCE_BACKEND_HEALTH=pass
REHEARSAL_CHECK_MAINTENANCE_CELERY_START=pass
REHEARSAL_CHECK_MAINTENANCE_WORKER_HEARTBEAT=pass
REHEARSAL_CHECK_MAINTENANCE_LOCAL_DOCTOR=pass
REHEARSAL_CHECK_MAINTENANCE_LOCAL_DOCTOR_STRICT=pass
REHEARSAL_CHECK_MAINTENANCE_PRIVATE_CLEAR=pass
REHEARSAL_CHECK_MAINTENANCE_PUBLIC_CLOSED=pass
REHEARSAL_CHECK_MAINTENANCE_PUBLIC_VERIFIED=pass
REHEARSAL_CHECK_MAINTENANCE_FRONTEND_READY=pass
REHEARSAL_CHECK_FORWARD_FIXTURE_WRITE=pass
REHEARSAL_CHECK_PRE_UPGRADE=pass
REHEARSAL_SETTINGS_PREVIOUS=pass
REHEARSAL_SETTINGS_CANDIDATE=pass
REHEARSAL_SETTINGS_MISSING_SESSION=pass
REHEARSAL_OLDER_SCHEMA_CHECK=skipped
REHEARSAL_PREPARE_SECONDS=12.500
REHEARSAL_FORWARD_SECONDS=34.250
REHEARSAL_OUTAGE_SECONDS=21.750
EOF
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$SCHEMA_FORWARDED/summary.env" "$SCHEMA_FORWARDED/summary.json"
REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$SCHEMA_FORWARDED" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify > "$TMP_ROOT/verify-schema-forwarded.log"
pass "schema-changing controller forwarded evidence verifies"

cp -R "$SCHEMA_FORWARDED" "$TMP_ROOT/schema-wrong-phase"
sed -i 's/^REHEARSAL_UPGRADE_PHASE=.*/REHEARSAL_UPGRADE_PHASE=migrate/' \
    "$TMP_ROOT/schema-wrong-phase/summary.env"
sed -i "s|^REHEARSAL_WORK_DIR=.*|REHEARSAL_WORK_DIR=${TMP_ROOT}/schema-wrong-phase|" \
    "$TMP_ROOT/schema-wrong-phase/summary.env"
sed -i "s|^REHEARSAL_UPGRADE_RECORD_DIR=.*|REHEARSAL_UPGRADE_RECORD_DIR=${TMP_ROOT}/schema-wrong-phase/upgrade-record|" \
    "$TMP_ROOT/schema-wrong-phase/summary.env"
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/schema-wrong-phase/summary.env" "$TMP_ROOT/schema-wrong-phase/summary.json"
run_expect_failure "incomplete upgrade controller phase" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/schema-wrong-phase" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify
assert_contains "$TMP_ROOT/expected-failure.log" \
    "upgrade controller phase" \
    "incomplete controller phase reported"

# Checkpoint-restore fallback evidence for differing heads verifies; the
# fallback schema is the checkpoint (previous) head and writes made after
# the checkpoint are recorded as discarded.
cp -R "$SCHEMA_FORWARDED" "$TMP_ROOT/schema-fallback"
sed -i 's/^REHEARSAL_STATUS=forwarded/REHEARSAL_STATUS=fallback/' \
    "$TMP_ROOT/schema-fallback/summary.env"
sed -i "s|^REHEARSAL_WORK_DIR=.*|REHEARSAL_WORK_DIR=${TMP_ROOT}/schema-fallback|" \
    "$TMP_ROOT/schema-fallback/summary.env"
sed -i "s|^REHEARSAL_UPGRADE_RECORD_DIR=.*|REHEARSAL_UPGRADE_RECORD_DIR=${TMP_ROOT}/schema-fallback/upgrade-record|" \
    "$TMP_ROOT/schema-fallback/summary.env"
cat >> "$TMP_ROOT/schema-fallback/summary.env" << 'EOF'
REHEARSAL_FALLBACK_FIXTURE_SHA256=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
REHEARSAL_DOCTOR_FALLBACK_MODE=nukelabctl
REHEARSAL_FALLBACK_MODE=checkpoint-restore
REHEARSAL_FALLBACK_LOST_WRITES=post-checkpoint-db-writes-discarded
REHEARSAL_FALLBACK_SCHEMA_REVISION_OBSERVED=d42cf30ea917
REHEARSAL_FALLBACK_FIXTURE_COUNTS=users=2
REHEARSAL_CHECK_FALLBACK=pass
REHEARSAL_CHECK_FALLBACK_WORKER_HEARTBEAT=pass
REHEARSAL_CHECK_FALLBACK_FIXTURE_WRITE=pass
REHEARSAL_CHECK_FALLBACK_FIXTURE_ROW=pass
REHEARSAL_CHECK_FALLBACK_SCHEMA_HEAD=pass
REHEARSAL_CHECK_CHECKPOINT_RESTORE=pass
REHEARSAL_CHECK_FALLBACK_FIXTURE_COUNTS=pass
REHEARSAL_FALLBACK_SECONDS=20.000
EOF
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/schema-fallback/summary.env" "$TMP_ROOT/schema-fallback/summary.json"
REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/schema-fallback" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify > "$TMP_ROOT/verify-schema-fallback.log"
pass "checkpoint-restore fallback evidence verifies"

cp -R "$TMP_ROOT/schema-fallback" "$TMP_ROOT/schema-image-only"
sed -i 's/^REHEARSAL_FALLBACK_MODE=.*/REHEARSAL_FALLBACK_MODE=image-only/' \
    "$TMP_ROOT/schema-image-only/summary.env"
sed -i "s|^REHEARSAL_WORK_DIR=.*|REHEARSAL_WORK_DIR=${TMP_ROOT}/schema-image-only|" \
    "$TMP_ROOT/schema-image-only/summary.env"
sed -i "s|^REHEARSAL_UPGRADE_RECORD_DIR=.*|REHEARSAL_UPGRADE_RECORD_DIR=${TMP_ROOT}/schema-image-only/upgrade-record|" \
    "$TMP_ROOT/schema-image-only/summary.env"
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/schema-image-only/summary.env" "$TMP_ROOT/schema-image-only/summary.json"
run_expect_failure "image-only fallback with differing heads" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/schema-image-only" \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify
assert_contains "$TMP_ROOT/expected-failure.log" \
    "image-only fallback recorded for differing heads" \
    "differing-head image-only fallback reported"

# Controller fault-injection evidence for the new injections verifies
# only when bounded, verifier and recovered keys all pass with the
# injection-specific fields present.
cp -R "$SCHEMA_FORWARDED" "$TMP_ROOT/injection-forwarded"
sed -i "s|^REHEARSAL_WORK_DIR=.*|REHEARSAL_WORK_DIR=${TMP_ROOT}/injection-forwarded|" \
    "$TMP_ROOT/injection-forwarded/summary.env"
sed -i "s|^REHEARSAL_UPGRADE_RECORD_DIR=.*|REHEARSAL_UPGRADE_RECORD_DIR=${TMP_ROOT}/injection-forwarded/upgrade-record|" \
    "$TMP_ROOT/injection-forwarded/summary.env"
cat >> "$TMP_ROOT/injection-forwarded/summary.env" << 'EOF'
REHEARSAL_INJECT=session-loss,migration-kill,writer-failure
REHEARSAL_INJECTION_SESSION_LOSS_BOUNDED=pass
REHEARSAL_INJECTION_SESSION_LOSS_VERIFIER=pass
REHEARSAL_INJECTION_SESSION_LOSS_RECOVERED=pass
REHEARSAL_INJECTION_SESSION_LOSS_JOB_PID=4242
REHEARSAL_INJECTION_SESSION_LOSS_LAUNCHER_PID=4241
REHEARSAL_INJECTION_SESSION_LOSS_PHASE_BEFORE_HUP=preflight
REHEARSAL_INJECTION_MIGRATION_KILL_BOUNDED=pass
REHEARSAL_INJECTION_MIGRATION_KILL_VERIFIER=pass
REHEARSAL_INJECTION_MIGRATION_KILL_RECOVERED=pass
REHEARSAL_INJECTION_MIGRATION_KILL_REVISION_AFTER_KILL=d42cf30ea917
REHEARSAL_INJECTION_MIGRATION_KILL_FIXTURE_COUNTS_MATCH=pass
REHEARSAL_INJECTION_MIGRATION_KILL_KILL_RESULT=alembic-sigkill
REHEARSAL_INJECTION_WRITER_FAILURE_BOUNDED=pass
REHEARSAL_INJECTION_WRITER_FAILURE_VERIFIER=pass
REHEARSAL_INJECTION_WRITER_FAILURE_RECOVERED=pass
REHEARSAL_INJECTION_WRITER_FAILURE_PHASE_AT_FAILURE=migrate
REHEARSAL_INJECTION_WRITER_FAILURE_REVISION_AFTER_FAILURE=d42cf30ea917
EOF
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/injection-forwarded/summary.env" "$TMP_ROOT/injection-forwarded/summary.json"
REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/injection-forwarded" \
    REHEARSAL_INJECT=session-loss,migration-kill,writer-failure \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify > "$TMP_ROOT/verify-injection-forwarded.log"
pass "controller injection evidence verifies"

cp -R "$TMP_ROOT/injection-forwarded" "$TMP_ROOT/injection-unrecovered"
sed -i 's/^REHEARSAL_INJECTION_MIGRATION_KILL_RECOVERED=.*/REHEARSAL_INJECTION_MIGRATION_KILL_RECOVERED=fail/' \
    "$TMP_ROOT/injection-unrecovered/summary.env"
sed -i "s|^REHEARSAL_WORK_DIR=.*|REHEARSAL_WORK_DIR=${TMP_ROOT}/injection-unrecovered|" \
    "$TMP_ROOT/injection-unrecovered/summary.env"
sed -i "s|^REHEARSAL_UPGRADE_RECORD_DIR=.*|REHEARSAL_UPGRADE_RECORD_DIR=${TMP_ROOT}/injection-unrecovered/upgrade-record|" \
    "$TMP_ROOT/injection-unrecovered/summary.env"
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/injection-unrecovered/summary.env" "$TMP_ROOT/injection-unrecovered/summary.json"
run_expect_failure "unrecovered migration-kill injection" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/injection-unrecovered" \
    REHEARSAL_INJECT=session-loss,migration-kill,writer-failure \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify
assert_contains "$TMP_ROOT/expected-failure.log" \
    "injection migration-kill recovered" \
    "unrecovered migration-kill reported"

cp -R "$TMP_ROOT/injection-forwarded" "$TMP_ROOT/injection-wrong-writer-phase"
sed -i 's/^REHEARSAL_INJECTION_WRITER_FAILURE_PHASE_AT_FAILURE=.*/REHEARSAL_INJECTION_WRITER_FAILURE_PHASE_AT_FAILURE=preflight/' \
    "$TMP_ROOT/injection-wrong-writer-phase/summary.env"
sed -i "s|^REHEARSAL_WORK_DIR=.*|REHEARSAL_WORK_DIR=${TMP_ROOT}/injection-wrong-writer-phase|" \
    "$TMP_ROOT/injection-wrong-writer-phase/summary.env"
sed -i "s|^REHEARSAL_UPGRADE_RECORD_DIR=.*|REHEARSAL_UPGRADE_RECORD_DIR=${TMP_ROOT}/injection-wrong-writer-phase/upgrade-record|" \
    "$TMP_ROOT/injection-wrong-writer-phase/summary.env"
python3 "$REPO_ROOT/scripts/ci/fixtures/summary_to_json.py" \
    "$TMP_ROOT/injection-wrong-writer-phase/summary.env" "$TMP_ROOT/injection-wrong-writer-phase/summary.json"
run_expect_failure "writer failure at the wrong phase" \
    env REHEARSAL_PROJECT="$PROJECT" \
    REHEARSAL_WORK_DIR="$TMP_ROOT/injection-wrong-writer-phase" \
    REHEARSAL_INJECT=session-loss,migration-kill,writer-failure \
    REHEARSAL_VERIFY_FILES_ONLY=true \
    "$REHEARSAL" verify
assert_contains "$TMP_ROOT/expected-failure.log" \
    "writer-failure phase at failure" \
    "wrong writer-failure phase reported"

# ── Sourced harness contracts ──────────────────────────────────────────────

# The script exposes its helpers when sourced and does not dispatch phases.
# shellcheck disable=SC1090
source "$REHEARSAL"
trap cleanup EXIT
PROJECT="nukelab-rehearsal-contract"

(
    export FAKE_COMPOSE_LOG
    COMPOSE="bash $FAKE_COMPOSE"
    ENGINE=docker
    SUMMARY_ENV="$TMP_ROOT/compose-argv.env"
    : > "$SUMMARY_ENV"
    _resolve_compose
    [ "$COMPOSE_CMD" = "bash $FAKE_COMPOSE" ]
    [ "${COMPOSE_ARGV[0]}" = "bash" ]
    ENV_FILE="$TMP_ROOT/compose-argv.env"
    PROJECT="nukelab-rehearsal-contract"
    BASE_OVERLAY="$TMP_ROOT/base.yml"
    IMAGES_OVERLAY="$TMP_ROOT/images.yml"
    PGBOUNCER_ENABLED=false
    COMPAT_ACTIVE=false
    EVIDENCE_DIR=""
    _compose config --quiet
) || fail "multi-word COMPOSE command was not used by the harness"
assert_contains "$FAKE_COMPOSE_LOG" "config --quiet" "multi-word Compose invocation"
assert_contains "$TMP_ROOT/compose-argv.env" "REHEARSAL_COMPOSE_EXECUTABLE=bash ${FAKE_COMPOSE}" "multi-word Compose evidence"

FAKE_REPO="$TMP_ROOT/fake-repo"
FAKE_CTL_LOG="$TMP_ROOT/fake-ctl.log"
mkdir -p "$FAKE_REPO"
: > "$FAKE_CTL_LOG"
export FAKE_CTL_LOG
cat > "$FAKE_REPO/nukelabctl" << 'EOF'
#!/bin/bash
printf 'COMPOSE=%s\n' "${COMPOSE:-}" >> "${FAKE_CTL_LOG:?}"
printf 'COMPOSE_OVERLAYS=%s\n' "${COMPOSE_OVERLAYS:-}" >> "${FAKE_CTL_LOG:?}"
printf 'DOCTOR_API_PROBE=%s\n' "${DOCTOR_API_PROBE:-}" >> "${FAKE_CTL_LOG:?}"
printf 'NUKELAB_UPGRADE_RECORD_DIR=%s\n' "${NUKELAB_UPGRADE_RECORD_DIR:-}" >> "${FAKE_CTL_LOG:?}"
printf 'NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=%s\n' "${NUKELAB_UPGRADE_SKIP_STAGE_UPDATE:-}" >> "${FAKE_CTL_LOG:?}"
printf 'NUKELAB_CONTAINER_PREFIX=%s\n' "${NUKELAB_CONTAINER_PREFIX:-}" >> "${FAKE_CTL_LOG:?}"
printf 'ARGS=%s\n' "$*" >> "${FAKE_CTL_LOG:?}"
EOF
chmod +x "$FAKE_REPO/nukelabctl"

(
    export FAKE_CTL_LOG
    REPO_ROOT="$FAKE_REPO"
    COMPOSE_CMD="$FAKE_COMPOSE"
    COMPOSE_ARGV=("$FAKE_COMPOSE")
    COMPOSE_VERSION=2.26.1-fake
    ENGINE=docker
    ENV_FILE="$TMP_ROOT/fake.env"
    : > "$ENV_FILE"
    PROJECT="nukelab-rehearsal-contract"
    STATE_FILE="$TMP_ROOT/fake-state.sh"
    REHEARSAL_HTTP_PORT=18080
    REHEARSAL_PROBE_RETRIES=1
    REHEARSAL_PROBE_DELAY_SECONDS=1
    REHEARSAL_PUBLIC_TIMEOUT_SECONDS=10
    BASE_OVERLAY="$TMP_ROOT/base.yml"
    IMAGES_OVERLAY="$TMP_ROOT/images.yml"
    PGBOUNCER_ENABLED=false
    COMPAT_ACTIVE=false
    UPGRADE_RECORD_DIR="$TMP_ROOT/work/upgrade-record"
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE=true
    _run_ctl version
    _run_ctl_bounded_local 10 doctor --post-upgrade
) || fail "shipped nukelabctl probe failed"
assert_contains "$FAKE_CTL_LOG" "COMPOSE=${FAKE_COMPOSE}" "shipped path receives the resolved Compose command"
assert_contains "$FAKE_CTL_LOG" "COMPOSE_OVERLAYS=${TMP_ROOT}/base.yml ${TMP_ROOT}/images.yml" "shipped path receives the same overlays"
assert_contains "$FAKE_CTL_LOG" "ARGS=version" "shipped path invoked"
assert_contains "$FAKE_CTL_LOG" "DOCTOR_API_PROBE=local" "local doctor probe mode"
assert_contains "$FAKE_CTL_LOG" "NUKELAB_UPGRADE_RECORD_DIR=${TMP_ROOT}/work/upgrade-record" "shipped path receives the upgrade record dir"
assert_contains "$FAKE_CTL_LOG" "NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true" "shipped path receives the stage-skip seam"
assert_contains "$FAKE_CTL_LOG" "NUKELAB_CONTAINER_PREFIX=nukelab-rehearsal-contract" "shipped path receives the container prefix"

STRICT_SUMMARY="$TMP_ROOT/strict-migrate.env"
: > "$STRICT_SUMMARY"
if (
    REHEARSAL_STRICT=true
    REHEARSAL_FORCE_DB_MIGRATE_FAILURE=true
    SUMMARY_ENV="$STRICT_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/strict-migrate-evidence"
    mkdir -p "$EVIDENCE_DIR"
    _alembic_upgrade() { touch "$TMP_ROOT/strict-fallback"; }
    _run_db_migrate
); then
    fail "forced shipped db-migrate failure unexpectedly succeeded in strict mode"
fi
[ ! -e "$TMP_ROOT/strict-fallback" ] || fail "strict mode fell back to direct Alembic"
assert_contains "$STRICT_SUMMARY" "REHEARSAL_DB_MIGRATE_MODE=forced-failure" "strict migration failure recorded"

NONSTRICT_SUMMARY="$TMP_ROOT/nonstrict-migrate.env"
: > "$NONSTRICT_SUMMARY"
rm -f "$TMP_ROOT/diagnostic-fallback"
(
    REHEARSAL_STRICT=false
    REHEARSAL_FORCE_DB_MIGRATE_FAILURE=true
    SUMMARY_ENV="$NONSTRICT_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/nonstrict-migrate-evidence"
    mkdir -p "$EVIDENCE_DIR"
    _alembic_upgrade() { touch "$TMP_ROOT/diagnostic-fallback"; }
    _run_db_migrate
) || fail "diagnostic migration fallback failed"
[ -e "$TMP_ROOT/diagnostic-fallback" ] || fail "diagnostic mode did not record the direct fallback"
assert_contains "$NONSTRICT_SUMMARY" "REHEARSAL_DB_MIGRATE_MODE=compose-fallback" "diagnostic fallback recorded separately"

STRICT_DOCTOR_SUMMARY="$TMP_ROOT/strict-doctor.env"
: > "$STRICT_DOCTOR_SUMMARY"
if (
    REHEARSAL_STRICT=true
    SUMMARY_ENV="$STRICT_DOCTOR_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/strict-doctor-evidence"
    mkdir -p "$EVIDENCE_DIR"
    _ctl_enabled() { return 0; }
    _ctl_allow_maintenance_supported() { return 0; }
    _run_ctl() { return 1; }
    _run_logged() {
        local log="$1"
        shift
        "$@" >> "$log" 2>&1
    }
    _verify_direct() {
        touch "$TMP_ROOT/strict-direct-ran"
        return 0
    }
    _run_doctor 2.4.1 unit false
); then
    fail "strict doctor fallback unexpectedly passed"
fi
[ -e "$TMP_ROOT/strict-direct-ran" ] || fail "supplemental direct verifier did not run"
assert_contains "$STRICT_DOCTOR_SUMMARY" "REHEARSAL_DOCTOR_UNIT_MODE=nukelabctl-failed" "strict doctor failure recorded"
assert_contains "$STRICT_DOCTOR_SUMMARY" "REHEARSAL_DOCTOR_UNIT_DIRECT_MODE=compose-supplemental-pass" "supplemental direct result recorded separately"

(
    REHEARSAL_STRICT=false
    SUMMARY_ENV="$TMP_ROOT/diagnostic-doctor.env"
    : > "$SUMMARY_ENV"
    EVIDENCE_DIR="$TMP_ROOT/diagnostic-doctor-evidence"
    mkdir -p "$EVIDENCE_DIR"
    _ctl_enabled() { return 1; }
    _ctl_allow_maintenance_supported() { return 0; }
    _run_logged() {
        local log="$1"
        shift
        "$@" >> "$log" 2>&1
    }
    _verify_direct() { return 0; }
    _run_doctor 2.4.1 unit false
) || fail "diagnostic doctor fallback failed"
assert_contains "$TMP_ROOT/diagnostic-doctor.env" "REHEARSAL_DOCTOR_UNIT_MODE=compose-fallback" "diagnostic doctor fallback recorded"

NOCTL="$TMP_ROOT/no-ctl"
mkdir -p "$NOCTL"
if (
    REHEARSAL_STRICT=true
    REPO_ROOT="$NOCTL"
    REHEARSAL_CTL_MODE=auto
    SUMMARY_ENV="$TMP_ROOT/no-ctl.env"
    : > "$SUMMARY_ENV"
    _ctl_isolation_supported() { return 0; }
    _ctl_allow_maintenance_supported() { return 0; }
    _ctl_local_probe_supported() { return 0; }
    _require_strict_shipped_path
); then
    fail "strict mode accepted a missing shipped nukelabctl path"
fi
pass "strict mode requires the shipped nukelabctl path"

printf 'Live-work guard found work that must be drained before cutover: server_rows=1\n' \
    > "$TMP_ROOT/busy.log"
if ! _preflight_log_shows_busy "$TMP_ROOT/busy.log"; then
    fail "busy-fixture preflight marker was not detected"
fi
printf 'Live-work guard could not verify a drained stack: unavailable\n' \
    > "$TMP_ROOT/unavailable.log"
if _preflight_log_shows_busy "$TMP_ROOT/unavailable.log"; then
    fail "unavailable preflight was misclassified as the busy fixture"
fi
pass "busy-fixture preflight marker detection"

# ── Shipped upgrade controller integration ─────────────────────────────────

[ "$(_rehearsal_fallback_mode d42cf30ea917 d42cf30ea917)" = "image-only" ] \
    || fail "equal heads must select the image-only fallback"
[ "$(_rehearsal_fallback_mode d42cf30ea917 b8c4a2f19d03)" = "checkpoint-restore" ] \
    || fail "differing heads must select the checkpoint-restore fallback"
pass "fallback mode selection by head comparison"

(
    SUMMARY_ENV="$TMP_ROOT/live-revision.env"
    : > "$SUMMARY_ENV"
    _summary_set REHEARSAL_PREVIOUS_HEAD d42cf30ea917
    _summary_set REHEARSAL_FALLBACK_MODE checkpoint-restore
    CURRENT_PHASE=fallback
    REHEARSAL_PREVIOUS_HEAD=d42cf30ea917
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    FALLBACK_MODE=checkpoint-restore
    [ "$(_expected_live_revision)" = "d42cf30ea917" ] \
        || {
            echo "restore fallback live revision mismatch" >&2
            exit 1
        }
    CURRENT_PHASE=forward
    [ "$(_expected_live_revision)" = "c21f9e8a7b42" ] \
        || {
            echo "forward live revision mismatch" >&2
            exit 1
        }
    CURRENT_PHASE=fallback
    _summary_set REHEARSAL_FALLBACK_MODE image-only
    FALLBACK_MODE=image-only
    [ "$(_expected_live_revision)" = "c21f9e8a7b42" ] \
        || {
            echo "image-only fallback live revision mismatch" >&2
            exit 1
        }
) || fail "live revision selection failed"
pass "live revision selection for forward and fallback modes"

UPGRADE_CTL_LOG="$TMP_ROOT/upgrade-controller-args.log"
UPGRADE_CTL_SUMMARY="$TMP_ROOT/upgrade-controller.env"
: > "$UPGRADE_CTL_LOG"
: > "$UPGRADE_CTL_SUMMARY"
(
    SUMMARY_ENV="$UPGRADE_CTL_SUMMARY"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$TMP_ROOT/work/upgrade-record"
    REHEARSAL_CANDIDATE_VERSION=2.5.0
    REHEARSAL_PREVIOUS_VERSION=2.4.1
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=123
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE=false
    _ctl_enabled() { return 0; }
    _ctl_upgrade_supported() { return 0; }
    _run_ctl_bounded() {
        {
            printf '%s\n' "$*"
            printf 'skip=%s\n' "$REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE"
            printf 'seconds=%s\n' "$1"
        } >> "$UPGRADE_CTL_LOG"
    }
    _run_upgrade_controller
    [ "$REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE" = "false" ] \
        || {
            echo "stage-skip seam was not restored" >&2
            exit 1
        }
) || fail "shipped upgrade controller invocation failed with stubs"
assert_contains "$UPGRADE_CTL_LOG" \
    "upgrade --foreground --record-dir ${TMP_ROOT}/work/upgrade-record --target-version 2.5.0 --previous-version 2.4.1 --target-image-tag rehearsal-nukelab-rehearsal-contract-candidate --expected-revision c21f9e8a7b42" \
    "controller invocation shape"
assert_contains "$UPGRADE_CTL_LOG" "skip=true" "controller stage-skip seam passed"
assert_contains "$UPGRADE_CTL_LOG" "seconds=123" "controller timeout passed"
assert_contains "$UPGRADE_CTL_SUMMARY" "REHEARSAL_UPGRADE_CONTROLLER_MODE=nukelabctl-upgrade" "controller mode recorded"

UPGRADE_PREPARE_LOG="$TMP_ROOT/upgrade-prepare-args.log"
(
    SUMMARY_ENV="$TMP_ROOT/upgrade-prepare.env"
    : > "$SUMMARY_ENV"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$TMP_ROOT/work/upgrade-record"
    REHEARSAL_CANDIDATE_VERSION=2.5.0
    REHEARSAL_PREVIOUS_VERSION=2.4.1
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=77
    _ctl_enabled() { return 0; }
    _ctl_upgrade_supported() { return 0; }
    _run_ctl_bounded() {
        {
            printf '%s\n' "$*"
            printf 'seconds=%s\n' "$1"
        } >> "$UPGRADE_PREPARE_LOG"
    }
    _run_upgrade_prepare
) || fail "shipped upgrade controller --prepare invocation failed with stubs"
assert_contains "$UPGRADE_PREPARE_LOG" \
    "upgrade --prepare --record-dir ${TMP_ROOT}/work/upgrade-record --target-version 2.5.0 --previous-version 2.4.1 --target-image-tag rehearsal-nukelab-rehearsal-contract-candidate --expected-revision c21f9e8a7b42" \
    "controller prepare invocation shape"
assert_contains "$UPGRADE_PREPARE_LOG" "seconds=77" "prepare timeout passed"

UPGRADE_DRYRUN_LOG="$TMP_ROOT/upgrade-dryrun-args.log"
(
    PROJECT="nukelab-rehearsal-contract"
    REHEARSAL_CANDIDATE_VERSION=2.5.0
    REHEARSAL_PREVIOUS_VERSION=2.4.1
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=88
    _ctl_enabled() { return 0; }
    _ctl_upgrade_supported() { return 0; }
    _run_ctl_bounded() {
        {
            printf '%s\n' "$*"
            printf 'seconds=%s\n' "$1"
        } >> "$UPGRADE_DRYRUN_LOG"
    }
    _run_upgrade_dry_run
) || fail "shipped upgrade controller dry-run invocation failed with stubs"
assert_contains "$UPGRADE_DRYRUN_LOG" \
    "upgrade --dry-run --target-version 2.5.0 --previous-version 2.4.1 --target-image-tag rehearsal-nukelab-rehearsal-contract-candidate --expected-revision c21f9e8a7b42" \
    "controller dry-run invocation shape"
assert_contains "$UPGRADE_DRYRUN_LOG" "seconds=88" "dry-run timeout passed"

ROLLBACK_CTL_LOG="$TMP_ROOT/upgrade-rollback-args.log"
(
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$TMP_ROOT/work/upgrade-record"
    REHEARSAL_CANDIDATE_VERSION=2.5.0
    REHEARSAL_PREVIOUS_VERSION=2.4.1
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=99
    _ctl_enabled() { return 0; }
    _ctl_upgrade_supported() { return 0; }
    _run_ctl_bounded() {
        {
            printf '%s\n' "$*"
            printf 'seconds=%s\n' "$1"
        } >> "$ROLLBACK_CTL_LOG"
    }
    _run_upgrade_controller_rollback
) || fail "shipped upgrade controller rollback invocation failed with stubs"
assert_contains "$ROLLBACK_CTL_LOG" \
    "upgrade --foreground --rollback --record-dir ${TMP_ROOT}/work/upgrade-record --target-version 2.5.0 --previous-version 2.4.1 --target-image-tag rehearsal-nukelab-rehearsal-contract-candidate --expected-revision c21f9e8a7b42" \
    "controller rollback invocation shape"
assert_contains "$ROLLBACK_CTL_LOG" "seconds=99" "rollback timeout passed"

SECRET_RECORD="$TMP_ROOT/secret-record"
SECRET_ENV="$TMP_ROOT/secret.env"
SECRET_SENTINEL="record-secret-sentinel-""123456"
mkdir -p "$SECRET_RECORD"
printf 'PHASE=prepared\n' > "$SECRET_RECORD/state.env"
printf 'JWT_SECRET=%s\n' "$SECRET_SENTINEL" > "$SECRET_ENV"
(
    UPGRADE_RECORD_DIR="$SECRET_RECORD"
    ENV_FILE="$SECRET_ENV"
    _assert_upgrade_record_no_secrets
) || fail "clean upgrade record failed the secret scan"
printf 'leaked=%s\n' "$SECRET_SENTINEL" > "$SECRET_RECORD/leak.txt"
if (
    UPGRADE_RECORD_DIR="$SECRET_RECORD"
    ENV_FILE="$SECRET_ENV"
    _assert_upgrade_record_no_secrets
) > "$TMP_ROOT/secret-scan.log" 2>&1; then
    fail "upgrade record containing a secret value was not rejected"
fi
pass "upgrade record secret scan rejects leaked env values"
rm -f "$SECRET_RECORD/leak.txt"

UPGRADE_UNAVAILABLE_LOG="$TMP_ROOT/upgrade-unavailable.log"
: > "$UPGRADE_UNAVAILABLE_LOG"
if (
    SUMMARY_ENV="$TMP_ROOT/upgrade-unavailable.env"
    : > "$SUMMARY_ENV"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$TMP_ROOT/work/upgrade-record"
    REHEARSAL_CANDIDATE_VERSION=2.5.0
    REHEARSAL_PREVIOUS_VERSION=2.4.1
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=123
    _ctl_enabled() { return 1; }
    _ctl_upgrade_supported() { return 0; }
    _run_ctl_bounded() { printf 'called\n' >> "$UPGRADE_UNAVAILABLE_LOG"; }
    _run_upgrade_controller
); then
    fail "strict controller invocation succeeded without the shipped path"
fi
[ ! -s "$UPGRADE_UNAVAILABLE_LOG" ] || fail "unavailable controller was invoked"
assert_contains "$TMP_ROOT/upgrade-unavailable.env" \
    "REHEARSAL_UPGRADE_CONTROLLER_MODE=nukelabctl-upgrade-unavailable" \
    "unavailable controller recorded without fallback"

UPGRADE_RESUME_LOG="$TMP_ROOT/upgrade-resume-args.log"
UPGRADE_RESUME_SUMMARY="$TMP_ROOT/upgrade-resume.env"
: > "$UPGRADE_RESUME_LOG"
: > "$UPGRADE_RESUME_SUMMARY"
(
    SUMMARY_ENV="$UPGRADE_RESUME_SUMMARY"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$TMP_ROOT/work/upgrade-record"
    REHEARSAL_CANDIDATE_VERSION=2.5.0
    REHEARSAL_PREVIOUS_VERSION=2.4.1
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=456
    REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE=false
    _ctl_enabled() { return 0; }
    _ctl_upgrade_supported() { return 0; }
    _run_ctl_bounded() {
        {
            printf '%s\n' "$*"
            printf 'skip=%s\n' "$REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE"
            printf 'seconds=%s\n' "$1"
        } >> "$UPGRADE_RESUME_LOG"
    }
    _run_upgrade_controller_resume
    [ "$REHEARSAL_UPGRADE_SKIP_STAGE_UPDATE" = "false" ] \
        || {
            echo "resume stage-skip seam was not restored" >&2
            exit 1
        }
) || fail "shipped upgrade controller resume invocation failed with stubs"
assert_contains "$UPGRADE_RESUME_LOG" \
    "upgrade --foreground --resume --record-dir ${TMP_ROOT}/work/upgrade-record --target-version 2.5.0 --previous-version 2.4.1 --target-image-tag rehearsal-nukelab-rehearsal-contract-candidate --expected-revision c21f9e8a7b42" \
    "controller resume invocation shape"
assert_contains "$UPGRADE_RESUME_LOG" "skip=true" "resume stage-skip seam passed"
assert_contains "$UPGRADE_RESUME_LOG" "seconds=456" "resume timeout passed"

if (
    REHEARSAL_STRICT=false
    REHEARSAL_INJECT=session-loss
    SUMMARY_ENV="$TMP_ROOT/diagnostic-session.env"
    : > "$SUMMARY_ENV"
    _require_strict_for_controller_injections
); then
    fail "session-loss accepted on the diagnostic path"
fi
pass "controller injections require the strict path"
(
    REHEARSAL_STRICT=true
    REHEARSAL_INJECT=writer-failure,migration-kill,session-loss
    _require_strict_for_controller_injections
) || fail "strict controller injections were refused"

if (
    REHEARSAL_STRICT=true
    REHEARSAL_CTL_MODE=auto
    SUMMARY_ENV="$TMP_ROOT/no-upgrade.env"
    : > "$SUMMARY_ENV"
    _ctl_isolation_supported() { return 0; }
    _ctl_allow_maintenance_supported() { return 0; }
    _ctl_local_probe_supported() { return 0; }
    _ctl_upgrade_supported() { return 1; }
    _require_strict_shipped_path
); then
    fail "strict mode accepted a missing shipped upgrade controller"
fi
pass "strict mode requires the shipped upgrade controller"

CHECKPOINT_RESOLVE_WORK="$TMP_ROOT/checkpoint-resolve-work"
mkdir -p "$CHECKPOINT_RESOLVE_WORK/upgrade-record"
printf 'resolve-me\n' > "$CHECKPOINT_RESOLVE_WORK/upgrade-record/checkpoint-d42cf30ea917-test.dump"
CHECKPOINT_RESOLVE_HASH="$(sha256sum "$CHECKPOINT_RESOLVE_WORK/upgrade-record/checkpoint-d42cf30ea917-test.dump" | awk '{ print $1 }')"
(
    WORK_DIR="$CHECKPOINT_RESOLVE_WORK"
    SUMMARY_ENV="$TMP_ROOT/checkpoint-resolve.env"
    : > "$SUMMARY_ENV"
    _summary_set REHEARSAL_CHECKPOINT_FILE "upgrade-record/checkpoint-d42cf30ea917-test.dump"
    _summary_set REHEARSAL_CHECKPOINT_SHA256 "$CHECKPOINT_RESOLVE_HASH"
    _summary_set REHEARSAL_UPGRADE_PRE_REVISION d42cf30ea917
    REHEARSAL_PREVIOUS_HEAD=d42cf30ea917
    _resolve_fallback_checkpoint || {
        echo "checkpoint resolution failed" >&2
        exit 1
    }
    [ "$FALLBACK_CHECKPOINT_PATH" = "$CHECKPOINT_RESOLVE_WORK/upgrade-record/checkpoint-d42cf30ea917-test.dump" ] \
        || {
            echo "checkpoint path mismatch: $FALLBACK_CHECKPOINT_PATH" >&2
            exit 1
        }
    [ "$FALLBACK_CHECKPOINT_STAMP" = "d42cf30ea917" ] \
        || {
            echo "checkpoint stamp mismatch: $FALLBACK_CHECKPOINT_STAMP" >&2
            exit 1
        }
) || fail "fallback checkpoint resolution failed"
pass "fallback checkpoint resolution"

printf 'tampered\n' >> "$CHECKPOINT_RESOLVE_WORK/upgrade-record/checkpoint-d42cf30ea917-test.dump"
if (
    WORK_DIR="$CHECKPOINT_RESOLVE_WORK"
    SUMMARY_ENV="$TMP_ROOT/checkpoint-resolve.env"
    REHEARSAL_PREVIOUS_HEAD=d42cf30ea917
    _resolve_fallback_checkpoint
); then
    fail "tampered fallback checkpoint unexpectedly resolved"
fi
pass "tampered fallback checkpoint refused"

FORCED_CONTROLLER_SUMMARY="$TMP_ROOT/forced-controller.env"
: > "$FORCED_CONTROLLER_SUMMARY"
if (
    REHEARSAL_STRICT=true
    REHEARSAL_FORCE_DB_MIGRATE_FAILURE=true
    SUMMARY_ENV="$FORCED_CONTROLLER_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/forced-controller-evidence"
    mkdir -p "$EVIDENCE_DIR"
    _ctl_enabled() { return 0; }
    _ctl_upgrade_supported() { return 0; }
    _forward_via_upgrade_controller
); then
    fail "forced db-migrate failure unexpectedly succeeded on the controller path"
fi
assert_contains "$FORCED_CONTROLLER_SUMMARY" "REHEARSAL_DB_MIGRATE_MODE=forced-failure" "forced controller migration failure recorded"
pass "strict controller path refuses the hand-stepped fallback"

COLD_SUMMARY="$TMP_ROOT/cold-maintenance.env"
COLD_COMPOSE_LOG="$TMP_ROOT/cold-compose.log"
COLD_CLEAR_MARKER="$TMP_ROOT/cold-clear.marker"
COLD_DOCTOR_LOG="$TMP_ROOT/cold-doctor.log"
: > "$COLD_SUMMARY"
: > "$COLD_COMPOSE_LOG"
(
    REHEARSAL_STRICT=true
    SUMMARY_ENV="$COLD_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/cold-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    REHEARSAL_WORKER_TIMEOUT_SECONDS=10
    REHEARSAL_PUBLIC_TIMEOUT_SECONDS=10
    _summary_set REHEARSAL_CHECK_MAINTENANCE_PERSISTED pass
    _compose() { printf '%s\n' "$*" >> "$COLD_COMPOSE_LOG"; }
    _container_running() { return 1; }
    _wait_running() { return 0; }
    _wait_container_healthy() { return 0; }
    _wait_backend_maintenance() { return 0; }
    _wait_worker_heartbeat() { return 0; }
    _ctl_enabled() { return 0; }
    _run_logged() {
        local log="$1"
        shift
        "$@" >> "$log" 2>&1
    }
    _run_ctl_bounded_local() { printf 'local doctor\n' >> "$COLD_DOCTOR_LOG"; }
    _probe_health_version() { return 1; }
    _clear_maintenance_private() { touch "$COLD_CLEAR_MARKER"; }
    _wait_public() { return 0; }
    _cold_start_maintenance
) || fail "cold maintenance sequence failed with stubbed services"

assert_contains "$COLD_SUMMARY" "REHEARSAL_CHECK_COLD_MAINTENANCE=pass" "cold maintenance check"
assert_contains "$COLD_SUMMARY" "REHEARSAL_CHECK_MAINTENANCE_BACKEND_HEALTH=pass" "maintenance backend health check"
assert_contains "$COLD_SUMMARY" "REHEARSAL_CHECK_MAINTENANCE_CELERY_START=pass" "maintenance Celery start check"
assert_contains "$COLD_SUMMARY" "REHEARSAL_CHECK_MAINTENANCE_LOCAL_DOCTOR=pass" "maintenance local doctor check"
assert_contains "$COLD_SUMMARY" "REHEARSAL_CHECK_MAINTENANCE_LOCAL_DOCTOR_STRICT=pass" "post-clear local doctor check"
assert_contains "$COLD_SUMMARY" "REHEARSAL_CHECK_MAINTENANCE_PUBLIC_CLOSED=pass" "closed-ingress check"
assert_contains "$COLD_SUMMARY" "REHEARSAL_CHECK_MAINTENANCE_PRIVATE_CLEAR=pass" "private clear check"
assert_contains "$COLD_SUMMARY" "REHEARSAL_CHECK_MAINTENANCE_PUBLIC_VERIFIED=pass
REHEARSAL_CHECK_MAINTENANCE_FRONTEND_READY=pass" "public recovery check"
[ -e "$COLD_CLEAR_MARKER" ] || fail "private maintenance clear was not invoked"
assert_contains "$COLD_DOCTOR_LOG" "local doctor" "local doctor ran with ingress closed"
assert_contains "$COLD_COMPOSE_LOG" "stop -t 20 backend celery-worker celery-beat" "candidate services stopped before cold start"
assert_contains "$COLD_COMPOSE_LOG" "up -d --no-build --pull never backend celery-worker celery-beat" "candidate services started from stopped containers"
assert_contains "$COLD_COMPOSE_LOG" "up -d --no-build --pull never frontend" "frontend started before ingress"
assert_contains "$COLD_COMPOSE_LOG" "up -d --no-build --pull never traefik" "ingress reopened after the frontend check"
stop_line="$(grep -n 'stop -t 20 backend celery-worker celery-beat' "$COLD_COMPOSE_LOG" | cut -d: -f1)"
start_line="$(grep -n 'up -d --no-build --pull never backend celery-worker celery-beat' "$COLD_COMPOSE_LOG" | cut -d: -f1)"
ingress_line="$(grep -n 'up -d --no-build --pull never traefik' "$COLD_COMPOSE_LOG" | cut -d: -f1)"
[ "$stop_line" -lt "$start_line" ] || fail "candidate services are not stopped before the cold start"
[ "$start_line" -lt "$ingress_line" ] || fail "ingress is opened before the candidate cold start"
pass "cold maintenance startup sequence order"

if (
    REHEARSAL_STRICT=true
    SUMMARY_ENV="$TMP_ROOT/cold-open.env"
    : > "$SUMMARY_ENV"
    EVIDENCE_DIR="$TMP_ROOT/cold-open-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    REHEARSAL_WORKER_TIMEOUT_SECONDS=10
    REHEARSAL_PUBLIC_TIMEOUT_SECONDS=10
    _summary_set REHEARSAL_CHECK_MAINTENANCE_PERSISTED pass
    _compose() { return 0; }
    _container_running() { return 1; }
    _wait_running() { return 0; }
    _wait_container_healthy() { return 0; }
    _wait_backend_maintenance() { return 0; }
    _wait_worker_heartbeat() { return 0; }
    _ctl_enabled() { return 0; }
    _run_logged() { return 0; }
    _run_ctl_bounded_local() { return 0; }
    _probe_health_version() { return 0; }
    _clear_maintenance_private() { return 0; }
    _wait_public() { return 0; }
    _cold_start_maintenance
); then
    fail "cold maintenance accepted public traffic with ingress closed"
fi
pass "cold maintenance rejects public traffic while ingress is closed"

# ── Stop and checkpoint gates ──────────────────────────────────────────────

STOP_SUMMARY="$TMP_ROOT/stop-summary.env"
: > "$STOP_SUMMARY"
(
    SUMMARY_ENV="$STOP_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/stop-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    _compose() { return 0; }
    _container_running() { return 1; }
    _stop_writers
) || fail "a clean writer stop should pass"
assert_contains "$STOP_SUMMARY" "REHEARSAL_CHECK_INGRESS_STOP=pass" "ingress stop recorded"
assert_contains "$STOP_SUMMARY" "REHEARSAL_WRITERS_STOPPED_EPOCH=" "writer stop epoch recorded"
assert_contains "$TMP_ROOT/stop-evidence/lifecycle-state.log" \
    "writers_stopped backend=stopped" "writer lifecycle state recorded"

STOP_FAIL_SUMMARY="$TMP_ROOT/stop-fail-summary.env"
: > "$STOP_FAIL_SUMMARY"
if (
    SUMMARY_ENV="$STOP_FAIL_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/stop-fail-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    REHEARSAL_INJECT_STOP_FAILURE=true
    _compose() { return 0; }
    _container_running() { return 1; }
    _stop_writers
); then
    fail "injected ingress stop failure unexpectedly succeeded"
fi
assert_contains "$STOP_FAIL_SUMMARY" "REHEARSAL_CHECK_INGRESS_STOP=fail" "injected stop failure recorded"

STOP_CMD_FAIL_SUMMARY="$TMP_ROOT/stop-cmd-fail-summary.env"
: > "$STOP_CMD_FAIL_SUMMARY"
if (
    SUMMARY_ENV="$STOP_CMD_FAIL_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/stop-cmd-fail-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    _compose() { return 1; }
    _container_running() { return 1; }
    _stop_writers
); then
    fail "a failing stop command unexpectedly succeeded"
fi
assert_contains "$STOP_CMD_FAIL_SUMMARY" "REHEARSAL_CHECK_INGRESS_STOP=fail" "stop command failure recorded"

CHECKPOINT_SUMMARY="$TMP_ROOT/checkpoint-summary.env"
: > "$CHECKPOINT_SUMMARY"
(
    SUMMARY_ENV="$CHECKPOINT_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/checkpoint-evidence"
    mkdir -p "$EVIDENCE_DIR"
    WORK_DIR="$TMP_ROOT/checkpoint-work"
    mkdir -p "$WORK_DIR"
    DB_USER=nukelab
    DB_NAME=nukelab
    _compose() {
        case " $* " in
            *" pg_dump "*) printf 'FAKE-SQL-DUMP\n' ;;
            *" CREATE DATABASE "*) return 0 ;;
            *" DROP DATABASE "*) return 0 ;;
            *" -f - "*) cat > /dev/null ;;
            *) return 1 ;;
        esac
    }
    _capture_checkpoint
) || fail "a readable checkpoint should pass"
assert_contains "$CHECKPOINT_SUMMARY" "REHEARSAL_CHECKPOINT_VERIFIED=pass" "checkpoint verification recorded"

CHECKPOINT_FAIL_SUMMARY="$TMP_ROOT/checkpoint-fail-summary.env"
: > "$CHECKPOINT_FAIL_SUMMARY"
if (
    SUMMARY_ENV="$CHECKPOINT_FAIL_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/checkpoint-fail-evidence"
    mkdir -p "$EVIDENCE_DIR"
    WORK_DIR="$TMP_ROOT/checkpoint-fail-work"
    mkdir -p "$WORK_DIR"
    REHEARSAL_INJECT_CHECKPOINT_FAILURE=true
    _compose() { return 0; }
    _capture_checkpoint
); then
    fail "injected checkpoint failure unexpectedly succeeded"
fi
assert_contains "$CHECKPOINT_FAIL_SUMMARY" "REHEARSAL_CHECK_CHECKPOINT=fail" "injected checkpoint failure recorded"
if grep -Fq -- '--pull never' "$REHEARSAL"; then
    pass "targeted Compose startup uses --pull never"
else
    fail "targeted Compose startup is missing --pull never"
fi

INTERRUPTED_SUMMARY="$TMP_ROOT/interrupted-summary.env"
: > "$INTERRUPTED_SUMMARY"
(
    SUMMARY_ENV="$INTERRUPTED_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/interrupted-evidence"
    mkdir -p "$EVIDENCE_DIR"
    REHEARSAL_INJECT=interrupted
    _probe_health_version() { printf 'pass %s\n' "$1"; }
    _inject_interrupted
) || fail "the interrupted waiter and retry should complete"
assert_contains "$INTERRUPTED_SUMMARY" "REHEARSAL_INJECTION_INTERRUPTED_EXIT_STATUS=143" "waiter was terminated"
assert_contains "$INTERRUPTED_SUMMARY" "REHEARSAL_INJECTION_INTERRUPTED_VERIFIER=pass" "termination and retry verified"

UNINTERRUPTED_SUMMARY="$TMP_ROOT/uninterrupted-summary.env"
: > "$UNINTERRUPTED_SUMMARY"
(
    SUMMARY_ENV="$UNINTERRUPTED_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/uninterrupted-evidence"
    mkdir -p "$EVIDENCE_DIR"
    REHEARSAL_INJECT=interrupted
    _wait_public() { return 0; }
    _inject_interrupted
)
assert_contains "$UNINTERRUPTED_SUMMARY" "REHEARSAL_INJECTION_INTERRUPTED_BOUNDED=fail" "a completed waiter cannot satisfy interruption"
assert_contains "$UNINTERRUPTED_SUMMARY" "REHEARSAL_INJECTION_INTERRUPTED_VERIFIER=fail" "retry alone does not prove interruption"

# ── Controller fault-injection attempts (stubbed) ──────────────────────────

FAKE_ENGINE="$TMP_ROOT/fake-engine"
cat > "$FAKE_ENGINE" << 'EOF'
#!/bin/bash
printf '%s\n' "${FAKE_ALEMBIC_OUT:-}"
EOF
chmod +x "$FAKE_ENGINE"

(
    export FAKE_ALEMBIC_OUT=4242
    ENGINE="$FAKE_ENGINE"
    PROJECT="nukelab-rehearsal-contract"
    _container_running() { return 0; }
    _kill_backend_alembic
) || fail "alembic killer did not report a killed process"
pass "alembic killer matches a live upgrade process"
if (
    export FAKE_ALEMBIC_OUT=
    ENGINE="$FAKE_ENGINE"
    PROJECT="nukelab-rehearsal-contract"
    _container_running() { return 0; }
    _kill_backend_alembic
); then
    fail "alembic killer matched when no upgrade process exists"
fi
pass "alembic killer waits when no upgrade process exists"
if grep -Fq '"$ENGINE" exec -T' "$REHEARSAL"; then
    fail "plain engine exec must not use the compose-only -T flag"
fi
pass "plain engine exec avoids the compose-only -T flag"

WRITER_RECORD="$TMP_ROOT/writer-record"
mkdir -p "$WRITER_RECORD"
printf 'writer checkpoint fixture\n' > "$WRITER_RECORD/checkpoint-test.dump"
WRITER_CHECKPOINT_HASH="$(sha256sum "$WRITER_RECORD/checkpoint-test.dump" | awk '{ print $1 }')"
WRITER_SUMMARY="$TMP_ROOT/writer-failure.env"
WRITER_OVERLAY="$TMP_ROOT/writer-failure-overlay.yml"
: > "$WRITER_SUMMARY"
(
    SUMMARY_ENV="$WRITER_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/writer-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$WRITER_RECORD"
    WRITER_FAILURE_OVERLAY="$WRITER_OVERLAY"
    printf 'PHASE=migrate\nSTATUS=failed\nCHECKPOINT_PATH=%s\nCHECKPOINT_SHA256=%s\n' \
        "$WRITER_RECORD/checkpoint-test.dump" "$WRITER_CHECKPOINT_HASH" > "$WRITER_RECORD/state.env"
    _run_logged() {
        local log="$1"
        shift
        "$@" >> "$log" 2>&1
    }
    _run_upgrade_controller() { return 1; }
    _db_revision() { printf 'd42cf30ea917\n'; }
    _container_running() { return 1; }
    _writer_failure_attempt d42cf30ea917
    [ "$WRITER_POISON_ACTIVE" = "false" ] \
        || {
            echo "writer poison was not deactivated" >&2
            exit 1
        }
) || fail "writer-failure attempt failed with stubbed gates"
assert_contains "$WRITER_SUMMARY" "REHEARSAL_INJECTION_WRITER_FAILURE_BOUNDED=pass" "writer failure bounded"
assert_contains "$WRITER_SUMMARY" "REHEARSAL_INJECTION_WRITER_FAILURE_VERIFIER=pass" "writer failure verifier"
assert_contains "$WRITER_SUMMARY" "REHEARSAL_INJECTION_WRITER_FAILURE_PHASE_AT_FAILURE=migrate" "writer failure phase"
assert_contains "$WRITER_OVERLAY" "rehearsal-writer-missing-private.pem" "writer poison overlay"

WRITER_FAIL_SUMMARY="$TMP_ROOT/writer-failure-open.env"
: > "$WRITER_FAIL_SUMMARY"
if (
    SUMMARY_ENV="$WRITER_FAIL_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/writer-open-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$WRITER_RECORD"
    WRITER_FAILURE_OVERLAY="$WRITER_OVERLAY"
    _run_logged() {
        local log="$1"
        shift
        "$@" >> "$log" 2>&1
    }
    _run_upgrade_controller() { return 1; }
    _db_revision() { printf 'd42cf30ea917\n'; }
    _container_running() { return 0; }
    _writer_failure_attempt d42cf30ea917
); then
    fail "writer-failure passed with ingress still running"
fi
assert_contains "$WRITER_FAIL_SUMMARY" "REHEARSAL_INJECTION_WRITER_FAILURE_VERIFIER=fail" "writer failure open-ingress gates"

MIGRATION_RECORD="$TMP_ROOT/migration-kill-record"
mkdir -p "$MIGRATION_RECORD"
printf 'migration checkpoint fixture\n' > "$MIGRATION_RECORD/checkpoint-test.dump"
MIGRATION_CHECKPOINT_HASH="$(sha256sum "$MIGRATION_RECORD/checkpoint-test.dump" | awk '{ print $1 }')"
MIGRATION_SUMMARY="$TMP_ROOT/migration-kill.env"
MIGRATION_LAUNCH_LOG="$TMP_ROOT/migration-launch.log"
MIGRATION_KILL_MARKER="$TMP_ROOT/migration-killed.marker"
: > "$MIGRATION_SUMMARY"
: > "$MIGRATION_LAUNCH_LOG"
(
    SUMMARY_ENV="$MIGRATION_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/migration-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$MIGRATION_RECORD"
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=60
    _run_logged() {
        local log="$1"
        shift
        "$@" >> "$log" 2>&1
    }
    _run_ctl() {
        printf '%s\n' "$*" >> "$MIGRATION_LAUNCH_LOG"
        sleep 30 &
        local job_pid=$!
        printf '%s\n' "$job_pid" > "$UPGRADE_RECORD_DIR/job.pid"
        printf 'PHASE=migrate\nSTATUS=running\nPID=%s\nCHECKPOINT_PATH=%s\nCHECKPOINT_SHA256=%s\n' \
            "$job_pid" "$MIGRATION_RECORD/checkpoint-test.dump" "$MIGRATION_CHECKPOINT_HASH" \
            > "$UPGRADE_RECORD_DIR/state.env"
    }
    _kill_backend_alembic() { return 1; }
    _backend_container_id() { printf 'fake-cid\n'; }
    _start_alembic_killer() {
        touch "$MIGRATION_KILL_MARKER"
        sed -i 's/^STATUS=.*/STATUS=failed/' "$UPGRADE_RECORD_DIR/state.env"
        return 0
    }
    _migration_kill_marker() { printf '4242'; }
    _db_revision() { printf 'd42cf30ea917\n'; }
    _container_running() { [ "$1" = "nukelab-rehearsal-contract-backend" ]; }
    _migration_kill_attempt resume d42cf30ea917
    kill "$(cat "$UPGRADE_RECORD_DIR/job.pid")" 2> /dev/null || true
) || fail "migration-kill attempt failed with stubbed gates"
assert_contains "$MIGRATION_LAUNCH_LOG" "upgrade --resume --record-dir" "migration-kill resume launch"
[ -e "$MIGRATION_KILL_MARKER" ] || fail "migration-kill never invoked the alembic killer"
assert_contains "$MIGRATION_SUMMARY" "REHEARSAL_INJECTION_MIGRATION_KILL_BOUNDED=pass" "migration-kill bounded"
assert_contains "$MIGRATION_SUMMARY" "REHEARSAL_INJECTION_MIGRATION_KILL_VERIFIER=pass" "migration-kill verifier"
assert_contains "$MIGRATION_SUMMARY" "REHEARSAL_INJECTION_MIGRATION_KILL_REVISION_AFTER_KILL=d42cf30ea917" "migration-kill revision"
assert_contains "$MIGRATION_SUMMARY" "REHEARSAL_INJECTION_MIGRATION_KILL_KILLED_PID=4242" "migration-kill killed pid marker"

MIGRATION_FAIL_SUMMARY="$TMP_ROOT/migration-kill-fail.env"
: > "$MIGRATION_FAIL_SUMMARY"
if (
    SUMMARY_ENV="$MIGRATION_FAIL_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/migration-fail-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$MIGRATION_RECORD"
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=60
    _run_logged() {
        local log="$1"
        shift
        "$@" >> "$log" 2>&1
    }
    _run_ctl() {
        sleep 30 &
        local job_pid=$!
        printf '%s\n' "$job_pid" > "$UPGRADE_RECORD_DIR/job.pid"
        printf 'PHASE=migrate\nSTATUS=running\nPID=%s\nCHECKPOINT_PATH=%s\nCHECKPOINT_SHA256=%s\n' \
            "$job_pid" "$MIGRATION_RECORD/checkpoint-test.dump" "$MIGRATION_CHECKPOINT_HASH" \
            > "$UPGRADE_RECORD_DIR/state.env"
        (
            sleep 0.5
            sed -i 's/^STATUS=.*/STATUS=failed/' "$UPGRADE_RECORD_DIR/state.env"
        ) &
    }
    _kill_backend_alembic() { return 1; }
    _db_revision() { printf 'd42cf30ea917\n'; }
    _container_running() { return 1; }
    _migration_kill_attempt fresh d42cf30ea917
    rc=$?
    kill "$(cat "$UPGRADE_RECORD_DIR/job.pid" 2> /dev/null)" 2> /dev/null || true
    return "$rc"
); then
    fail "migration-kill bounded passed without a kill"
fi
assert_contains "$MIGRATION_FAIL_SUMMARY" "REHEARSAL_INJECTION_MIGRATION_KILL_BOUNDED=fail" "migration-kill no-kill gates"

SESSION_CMD_LOG="$TMP_ROOT/session-command.log"
(
    COMPOSE_CMD="docker compose"
    COMPOSE_ARGV=(docker compose)
    ENGINE=docker
    ENV_FILE="$TMP_ROOT/session.env"
    PROJECT="nukelab-rehearsal-contract"
    STATE_FILE="$TMP_ROOT/session-state.sh"
    REHEARSAL_HTTP_PORT=18080
    REHEARSAL_PUBLIC_TIMEOUT_SECONDS=10
    REHEARSAL_PROBE_RETRIES=1
    REHEARSAL_PROBE_DELAY_SECONDS=1
    BASE_OVERLAY="$TMP_ROOT/base.yml"
    IMAGES_OVERLAY="$TMP_ROOT/images.yml"
    PGBOUNCER_ENABLED=false
    COMPAT_ACTIVE=false
    WRITER_POISON_ACTIVE=false
    UPGRADE_RECORD_DIR="$TMP_ROOT/work/upgrade-record"
    REHEARSAL_CANDIDATE_VERSION=2.5.0
    REHEARSAL_PREVIOUS_VERSION=2.4.1
    REHEARSAL_EXPECTED_HEAD=c21f9e8a7b42
    _session_loss_launch_command resume "$TMP_ROOT/launcher.log" "$TMP_ROOT/launcher.ids" \
        > "$SESSION_CMD_LOG"
) || fail "session-loss launch command builder failed"
assert_contains "$SESSION_CMD_LOG" "./nukelabctl upgrade --resume" "session launcher executable and mode"
assert_contains "$SESSION_CMD_LOG" "--record-dir ${TMP_ROOT}/work/upgrade-record" "session launcher record dir"
assert_contains "$SESSION_CMD_LOG" "NUKELAB_UPGRADE_SKIP_STAGE_UPDATE=true" "session launcher stage-skip seam"
assert_contains "$SESSION_CMD_LOG" "sleep 3600" "session launcher lingers like an SSH shell"

SESSION_RECORD="$TMP_ROOT/session-record"
mkdir -p "$SESSION_RECORD"
: > "$SESSION_RECORD/job.log"
SESSION_SUMMARY="$TMP_ROOT/session-loss.env"
SESSION_RESUME_MARKER="$TMP_ROOT/session-resume.marker"
: > "$SESSION_SUMMARY"
(
    SUMMARY_ENV="$SESSION_SUMMARY"
    EVIDENCE_DIR="$TMP_ROOT/session-evidence"
    mkdir -p "$EVIDENCE_DIR"
    PROJECT="nukelab-rehearsal-contract"
    UPGRADE_RECORD_DIR="$SESSION_RECORD"
    REHEARSAL_UPGRADE_TIMEOUT_SECONDS=120
    _session_loss_launch() {
        setsid sleep 3600 &
        SESSION_LAUNCHER_PID=$!
        SESSION_LAUNCHER_PGID=$!
        sleep 60 &
        local job_pid=$!
        printf '%s\n' "$job_pid" > "$UPGRADE_RECORD_DIR/job.pid"
        printf 'PHASE=preflight\nSTATUS=running\nPID=%s\nUPDATED_UTC=one\n' \
            "$job_pid" > "$UPGRADE_RECORD_DIR/state.env"
        (
            sleep 1
            printf 'PHASE=stage\nSTATUS=running\nPID=%s\nUPDATED_UTC=two\n' \
                "$job_pid" > "$UPGRADE_RECORD_DIR/state.env"
            sleep 3
            printf 'PHASE=complete\nSTATUS=complete\nPID=%s\nUPDATED_UTC=three\n' \
                "$job_pid" > "$UPGRADE_RECORD_DIR/state.env"
            kill "$job_pid" 2> /dev/null || true
        ) &
    }
    _run_ctl_bounded() {
        printf 'Phase: stage\nStatus: running\n'
    }
    _run_upgrade_controller_resume() { touch "$SESSION_RESUME_MARKER"; }
    _session_loss_attempt fresh
) || fail "session-loss attempt failed with stubbed gates"
[ ! -e "$SESSION_RESUME_MARKER" ] || fail "session-loss resumed even though the detached job completed"
assert_contains "$SESSION_SUMMARY" "REHEARSAL_INJECTION_SESSION_LOSS_BOUNDED=pass" "session-loss job survived HUP"
assert_contains "$SESSION_SUMMARY" "REHEARSAL_INJECTION_SESSION_LOSS_VERIFIER=pass" "session-loss progress verifier"
assert_contains "$SESSION_SUMMARY" "REHEARSAL_INJECTION_SESSION_LOSS_RECOVERED=pass" "session-loss recovered"
if ! grep -Eq '^REHEARSAL_INJECTION_SESSION_LOSS_JOB_PID=[0-9]+$' "$SESSION_SUMMARY"; then
    fail "session-loss job pid was not recorded"
fi
pass "session-loss job pid recorded"

# ── Rendered overlay guard ─────────────────────────────────────────────────

cat > "$TMP_ROOT/rendered-safe.json" << EOF
{
  "services": {
    "backend": {"container_name": "${PROJECT}-backend"},
    "traefik": {
      "container_name": "${PROJECT}-traefik",
      "ports": [
        {"published": "18080", "target": 80},
        {"published": "18443", "target": 443}
      ]
    }
  },
  "volumes": {"uploads": {"name": "${PROJECT}-uploads"}},
  "networks": {"nukelab-network": {"name": "${PROJECT}-network"}}
}
EOF
python3 "$OVERLAY_CHECK" "$TMP_ROOT/rendered-safe.json" "$PROJECT" 18080 18443 \
    > "$TMP_ROOT/overlay-safe.log"
pass "rendered overlay isolation guard accepts the rehearsal"

cat > "$TMP_ROOT/rendered-unsafe.json" << EOF
{
  "services": {
    "backend": {"container_name": "nukelab-backend"},
    "traefik": {
      "container_name": "${PROJECT}-traefik",
      "ports": [{"published": "8080", "target": 80}]
    }
  },
  "volumes": {"postgres-data": {"name": "nukelab-postgres-data"}},
  "networks": {"nukelab-network": {"name": "nukelab-network"}}
}
EOF
run_expect_failure "rendered overlay isolation guard" \
    python3 "$OVERLAY_CHECK" "$TMP_ROOT/rendered-unsafe.json" "$PROJECT" 18080 18443

printf 'Rehearsal contract checks passed (%d assertions)\n' "$PASS_COUNT"
