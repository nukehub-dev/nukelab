#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Hermetic regression harness for ./nukelabctl backup hardening: sha256
# verification, success-timestamp emission, and --retention-days pruning.
# Runs offline against stubbed container/dump helpers; never touches a
# container engine, network, running stack, or operator environment file.

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TEST_DIR/../.." && pwd)"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-backup-test.XXXXXX")"

cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

PASSES=0
CASE=""
LAST_OUTPUT=""
LAST_STATUS=0

fail() {
    echo "FAIL: ${CASE}: $*" >&2
    exit 1
}

pass() {
    PASSES=$((PASSES + 1))
    echo "PASS: ${CASE}: $*"
}

# Run cmd_backup in a subshell rooted at a fixture directory. $1 is the case
# directory (its backups/ subdir receives the dump), $2 the dump body mode
# ("good" writes a pg_dump header, "bad" writes marker-free content), $3 the
# retention-days value ("" disables pruning).
run_backup() {
    local case_dir="$1"
    local mode="$2"
    local retention="$3"
    local status_dir="${4:-}"
    (
        cd "$case_dir" || exit 1
        # shellcheck disable=SC2034 # resolves the repo root for lib.sh
        DIR="$case_dir"
        # shellcheck source=../lib.sh
        source "$REPO_ROOT/scripts/lib.sh"
        # shellcheck source=../manage.d/backup.sh
        source "$REPO_ROOT/scripts/manage.d/backup.sh"
        # Stub the container checks and the dump itself.
        _container_running() { return 0; }
        _pg_dump_backup() {
            local out="$1"
            mkdir -p "$(dirname "$out")"
            if [ "$mode" = "good" ]; then
                printf -- '--\n-- PostgreSQL database dump\n--\nCREATE TABLE example (id int);\n' > "$out"
            else
                printf 'not a pg_dump\n' > "$out"
            fi
        }
        if [ -n "$status_dir" ]; then
            export NUKELAB_BACKUP_STATUS_DIR="$status_dir"
        fi
        # shellcheck disable=SC2030 # consumed by cmd_backup in this subshell
        BACKUP_RETENTION_DAYS="$retention"
        cmd_backup
        # cmd_backup ends by printing ok (log_ok); nothing else to do.
    ) 2>&1
}

run_case() {
    CASE="$1"
    local mode="$2"
    local retention="${3:-}"
    local status_dir="${4:-}"
    if LAST_OUTPUT="$(run_backup "$WORK_DIR/$CASE" "$mode" "$retention" "$status_dir")"; then
        LAST_STATUS=0
    else
        LAST_STATUS=$?
    fi
}

assert_status() {
    local expected="$1"
    if [ "$LAST_STATUS" -ne "$expected" ]; then
        fail "expected exit status $expected, got $LAST_STATUS (output: $LAST_OUTPUT)"
    fi
    pass "exit status $expected"
}

assert_file_exists() {
    local path="$1"
    [ -f "$path" ] || fail "expected file to exist: $path"
    pass "file exists: $(basename "$path")"
}

assert_file_missing() {
    local path="$1"
    [ ! -e "$path" ] || fail "expected file to be absent: $path"
    pass "file absent: $(basename "$path")"
}

assert_output_contains() {
    local needle="$1"
    if [[ "$LAST_OUTPUT" != *"$needle"* ]]; then
        fail "expected output to contain '$needle'"
    fi
    pass "output contains '$needle'"
}

# --- Case: verified backup records sha256 sidecar + success markers. ---
mkdir -p "$WORK_DIR/basic/backups" "$WORK_DIR/basic/status"
run_case basic good "" "$WORK_DIR/basic/status"
assert_status 0
assert_output_contains "Backup created:"
dump_count="$(find "$WORK_DIR/basic/backups" -name 'nukelab_backup_*.sql' | wc -l)"
[ "$dump_count" -eq 1 ] || fail "expected exactly one dump, found $dump_count"
pass "exactly one dump created"
dump_file="$(find "$WORK_DIR/basic/backups" -name 'nukelab_backup_*.sql')"
assert_file_exists "$dump_file.sha256"
if ! (cd "$WORK_DIR/basic/backups" && sha256sum -c "$(basename "$dump_file").sha256" > /dev/null); then
    fail "sha256 sidecar does not verify"
fi
pass "sha256 sidecar verifies"
assert_file_exists "$WORK_DIR/basic/backups/.last-backup-success"
epoch="$(cat "$WORK_DIR/basic/backups/.last-backup-success")"
[[ "$epoch" =~ ^[0-9]+$ ]] || fail "success epoch is not numeric: $epoch"
now="$(date +%s)"
[ "$epoch" -le "$now" ] && [ "$epoch" -ge $((now - 60)) ] || fail "success epoch $epoch is not fresh (now $now)"
pass "success epoch file is fresh"
prom_file="$WORK_DIR/basic/status/nukelab_backup_last_success.prom"
assert_file_exists "$prom_file"
if ! grep -q "^nukelab_backup_last_success $epoch\$" "$prom_file"; then
    fail "textfile gauge does not carry the success epoch"
fi
pass "textfile gauge carries the success epoch"

# --- Case: a dump without the pg_dump header fails verification. ---
mkdir -p "$WORK_DIR/bad/backups"
run_case bad bad ""
[ "$LAST_STATUS" -ne 0 ] || fail "expected verification failure to exit non-zero"
pass "verification failure exits non-zero"
assert_output_contains "Backup verification failed"
assert_file_missing "$WORK_DIR/bad/backups/.last-backup-success"

# --- Case: --retention-days pruning keeps the newest and in-retention files. ---
mkdir -p "$WORK_DIR/prune/backups"
old_dump="$WORK_DIR/prune/backups/nukelab_backup_20000101_000000.sql"
old_sidecar="$old_dump.sha256"
recent_dump="$WORK_DIR/prune/backups/nukelab_backup_20000102_000000.sql"
old_migrate="$WORK_DIR/prune/backups/pre-migrate-v0.0.0-abc-20000101.dump"
newest_migrate="$WORK_DIR/prune/backups/pre-migrate-v0.0.0-def-20000102.dump"
printf 'old\n' > "$old_dump"
printf 'sidecar\n' > "$old_sidecar"
printf 'recent\n' > "$recent_dump"
printf 'old migrate\n' > "$old_migrate"
printf 'newest migrate\n' > "$newest_migrate"
touch -d '40 days ago' "$old_dump" "$old_sidecar" "$old_migrate"
touch -d '10 days ago' "$recent_dump"
touch -d '50 days ago' "$newest_migrate"
run_case prune good "30" ""
assert_status 0
assert_file_missing "$old_dump"
assert_file_missing "$old_sidecar"
assert_file_missing "$old_migrate"
assert_file_exists "$recent_dump"
pass "in-retention backup kept"
# The just-created dump is newest overall; the old pre-migration snapshot was
# beyond retention, so it is pruned with the routine dump.
assert_output_contains "Pruning expired backup: nukelab_backup_20000101_000000.sql"

# --- Case: pruning never deletes the newest backup, even beyond retention. ---
(
    cd "$WORK_DIR" || exit 1
    # shellcheck disable=SC2034
    DIR="$WORK_DIR"
    # shellcheck source=../lib.sh
    source "$REPO_ROOT/scripts/lib.sh"
    # shellcheck source=../manage.d/backup.sh
    source "$REPO_ROOT/scripts/manage.d/backup.sh"
    mkdir -p "$WORK_DIR/keep/backups"
    printf 'newest\n' > "$WORK_DIR/keep/backups/nukelab_backup_20000101_000000.sql"
    printf 'older\n' > "$WORK_DIR/keep/backups/nukelab_backup_20000102_000000.sql"
    touch -d '90 days ago' "$WORK_DIR/keep/backups/nukelab_backup_20000101_000000.sql"
    touch -d '80 days ago' "$WORK_DIR/keep/backups/nukelab_backup_20000102_000000.sql"
    _backup_prune_old "$WORK_DIR/keep/backups" 30
) > "$WORK_DIR/keep.log" 2>&1 || fail "prune helper failed"
CASE="keep-newest"
assert_file_exists "$WORK_DIR/keep/backups/nukelab_backup_20000102_000000.sql"
assert_file_missing "$WORK_DIR/keep/backups/nukelab_backup_20000101_000000.sql"

# --- Case: argument parsing accepts --retention-days and rejects junk. ---
parse_status=0
(
    cd "$WORK_DIR" || exit 1
    # shellcheck disable=SC2034
    DIR="$WORK_DIR"
    # shellcheck source=../lib.sh
    source "$REPO_ROOT/scripts/lib.sh"
    # shellcheck source=../manage.d/backup.sh
    source "$REPO_ROOT/scripts/manage.d/backup.sh"
    # shellcheck disable=SC2034,SC2031 # consumed by parse_backup_args
    EXTRA_ARGS=(--retention-days 7)
    parse_backup_args
    [ "$BACKUP_RETENTION_DAYS" = "7" ] || exit 3
    # shellcheck disable=SC2034,SC2031 # consumed by parse_backup_args
    EXTRA_ARGS=(--retention-days=14)
    parse_backup_args
    [ "$BACKUP_RETENTION_DAYS" = "14" ] || exit 4
    # shellcheck disable=SC2034 # consumed by parse_backup_args
    EXTRA_ARGS=(--bogus)
    parse_backup_args
) > "$WORK_DIR/parse.log" 2>&1 || parse_status=$?
CASE="parse-args"
[ "$parse_status" -ne 0 ] || fail "unknown backup option must be rejected"
pass "unknown backup option rejected"
if ! grep -q "Unknown option for backup: --bogus" "$WORK_DIR/parse.log"; then
    fail "unknown-option message missing from parse log"
fi
pass "unknown-option message names the flag"

echo "All backup checks passed ($PASSES assertions)."
