#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Regression harness for scripts/security/check-signed-commits.sh. Runs
# offline against a throwaway git repo: unsigned commits use
# commit.gpgsign=false and signed commits use a throwaway SSH signing key
# (gpg.format=ssh) trusted via a local allowedSignersFile, so git log %G?
# reports G with no host key, GPG agent, or network.

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TEST_DIR/../.." && pwd)"
CHECKER="$REPO_ROOT/scripts/security/check-signed-commits.sh"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-signed-commits-test.XXXXXX")"

cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

# Isolate git configuration from the host operator's keys and signing setup.
export GIT_CONFIG_GLOBAL="$WORK_DIR/gitconfig"
export GIT_CONFIG_SYSTEM="/dev/null"
export GIT_CONFIG_NOSYSTEM=1
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE || true
: > "$GIT_CONFIG_GLOBAL"

PASSES=0
CASE=""
LAST_OUTPUT=""
LAST_STATUS=0
REPO="$WORK_DIR/repo"

fail() {
    echo "FAIL: ${CASE}: $*" >&2
    exit 1
}

pass() {
    PASSES=$((PASSES + 1))
    echo "PASS: ${CASE}: $*"
}

run_checker() {
    local dir="$1"
    shift
    if LAST_OUTPUT="$(cd "$dir" && "$CHECKER" "$@" 2>&1)"; then
        LAST_STATUS=0
    else
        LAST_STATUS=$?
    fi
}

run_case() {
    run_checker "$REPO" "$@"
}

assert_status() {
    local expected="$1"
    if [ "$LAST_STATUS" -ne "$expected" ]; then
        fail "expected exit status $expected, got $LAST_STATUS"
    fi
    pass "exit status $expected"
}

assert_output_contains() {
    local needle="$1"
    if [[ "$LAST_OUTPUT" != *"$needle"* ]]; then
        fail "expected output to contain '$needle'"
    fi
    pass "output contains '$needle'"
}

assert_output_not_contains() {
    local needle="$1"
    if [[ "$LAST_OUTPUT" == *"$needle"* ]]; then
        fail "output unexpectedly contains '$needle'"
    fi
    pass "output omits '$needle'"
}

commit_unsigned() {
    printf '%s\n' "$2" > "$REPO/file.txt"
    git -C "$REPO" add file.txt
    git -C "$REPO" -c commit.gpgsign=false commit -q -m "$1"
}

commit_signed() {
    printf '%s\n' "$2" > "$REPO/file.txt"
    git -C "$REPO" add file.txt
    git -C "$REPO" \
        -c gpg.format=ssh \
        -c user.signingkey="$WORK_DIR/signing-key" \
        -c commit.gpgsign=true \
        commit -q -S -m "$1"
}

if ! command -v git > /dev/null 2>&1; then
    fail "git is required"
fi
if ! command -v ssh-keygen > /dev/null 2>&1; then
    fail "ssh-keygen is required to create the throwaway signing key"
fi

ssh-keygen -q -t ed25519 -N "" -f "$WORK_DIR/signing-key" -C "test@example.invalid"
printf '%s %s\n' "test@example.invalid" "$(cat "$WORK_DIR/signing-key.pub")" > "$WORK_DIR/allowed_signers"

mkdir -p "$REPO"
git init -q -b main "$REPO"
git -C "$REPO" config user.name "Signed Commits Test"
git -C "$REPO" config user.email "test@example.invalid"
git -C "$REPO" config commit.gpgsign false
git -C "$REPO" config gpg.format ssh
git -C "$REPO" config user.signingkey "$WORK_DIR/signing-key"
git -C "$REPO" config gpg.ssh.allowedSignersFile "$WORK_DIR/allowed_signers"

CASE="unsigned root commit fails strict branch check"
commit_unsigned "unsigned root" "root"
C1="$(git -C "$REPO" rev-parse HEAD)"
run_case --strict
assert_status 1
assert_output_contains "Unsigned commits: 1"
assert_output_contains "Signed commits:   0"

CASE="unsigned root commit passes without strict"
run_case
assert_status 0
assert_output_contains "Unsigned commits: 1"
assert_output_not_contains "All commits are signed."

CASE="signed-only range passes strict"
commit_signed "signed second" "second"
C2="$(git -C "$REPO" rev-parse HEAD)"
run_case --strict --range="$C1..$C2"
assert_status 0
assert_output_contains "Signed commits:   1"
assert_output_contains "Unsigned commits: 0"
assert_output_contains "All commits are signed."

CASE="full branch with signed and unsigned commits fails strict"
run_case --strict
assert_status 1
assert_output_contains "Signed commits:   1"
assert_output_contains "Unsigned commits: 1"

CASE="unsigned-only range fails strict"
commit_unsigned "unsigned third" "third"
C3="$(git -C "$REPO" rev-parse HEAD)"
run_case --strict --range "$C2..$C3"
assert_status 1
assert_output_contains "Signed commits:   0"
assert_output_contains "Unsigned commits: 1"

CASE="mixed range fails strict and excludes commits before the base"
run_case --strict --range "$C1..$C3"
assert_status 1
assert_output_contains "Signed commits:   1"
assert_output_contains "Unsigned commits: 1"

CASE="empty range passes strict"
run_case --strict --range "$C3..$C3"
assert_status 0
assert_output_contains "No commits in range"

CASE="malformed ranges are rejected"
run_case --strict --range "not-a-range"
assert_status 1
assert_output_contains "Invalid range"
run_case --strict --range "$C1...$C3"
assert_status 1
assert_output_contains "Invalid range"

CASE="range with unresolvable base is rejected"
ZERO="0000000000000000000000000000000000000000"
run_case --strict --range "$ZERO..$C3"
assert_status 1
assert_output_contains "does not resolve to a commit"

CASE="unknown option is rejected"
run_case --strict --bogus
assert_status 1
assert_output_contains "Unknown option"

CASE="outside a git repository the check is skipped"
run_checker "$WORK_DIR" --strict
assert_status 0
assert_output_contains "Not inside a git repository"

echo "PASS: check-signed-commits harness completed (${PASSES} assertions)"
