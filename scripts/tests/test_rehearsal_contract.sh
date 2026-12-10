#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Hermetic contract checks for scripts/ci/upgrade-rehearsal.sh.
# No Docker daemon, network, or running stack is required.

set -euo pipefail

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
for input in REHEARSAL_PROJECT REHEARSAL_INJECT REHEARSAL_EXPECTED_HEAD; do
    assert_contains "$TMP_ROOT/help.txt" "$input" "help documents ${input}"
done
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
    REHEARSAL_INJECT=failed-startup,interrupted \
    "$REHEARSAL" prepare > "$TMP_ROOT/prepare.log"

assert_file "$WORK/compose.rehearsal.yml"
assert_file "$WORK/compose.rehearsal-images.yml"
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
assert_contains "$WORK/rehearsal.env" "VOLUME_STORAGE_PATH=${WORK}/volumes" "private volume storage"
assert_contains "$WORK/rehearsal.env" "AUTO_CREATE_TABLES=false" "explicit migrations"
assert_contains "$WORK/rehearsal.env" "DOCKER_NETWORK=${PROJECT}-network" "spawned network isolation"
assert_contains "$WORK/rehearsal.env" "NUKELAB_IMAGE_TAG=rehearsal-${PROJECT}-previous" "project-scoped image tag"
assert_not_contains "$WORK/rehearsal.env" "DATABASE_HOST=db" "no production database host"
assert_contains "$WORK/summary.env" "REHEARSAL_STATUS=prepared" "prepared status"
assert_contains "$WORK/summary.env" "REHEARSAL_CTL_ISOLATION=" "capability record"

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
REHEARSAL_CHECK_SCHEMA_HEAD=pass
REHEARSAL_CHECK_SETTINGS_CONTRACT=pass
REHEARSAL_CHECK_WORKER_SESSION_CONFIG=pass
REHEARSAL_CHECK_LIVE_WORK_GUARD=pass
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
