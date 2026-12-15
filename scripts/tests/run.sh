#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Run the hermetic shell regression suite under scripts/tests/.
#
# Usage: scripts/tests/run.sh [name-filter]
#
# Each test is a standalone Bash script named test_*.sh. Tests must not need a
# container engine, network, running stack, or operator environment; they run
# in their own subshell and exit nonzero on the first failed assertion.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" > /dev/null 2>&1 && pwd)"
filter="${1:-}"
allow_empty="${RUN_ALLOW_EMPTY:-0}"

shopt -s nullglob
tests=()
for candidate in "$SCRIPT_DIR"/test_*.sh; do
    [ -f "$candidate" ] || continue
    if [ -n "$filter" ] && [[ "$candidate" != *"$filter"* ]]; then
        continue
    fi
    tests+=("$candidate")
done

if [ ${#tests[@]} -eq 0 ]; then
    if [ "$allow_empty" = "1" ]; then
        echo "No shell regression tests matched; skipping (RUN_ALLOW_EMPTY=1)."
        exit 0
    fi
    echo "No shell regression tests found under ${SCRIPT_DIR}." >&2
    exit 1
fi

failures=0
for test_file in "${tests[@]}"; do
    name="$(basename "$test_file" .sh)"
    echo "── ${name}"
    if bash "$test_file"; then
        echo "PASS ${name}"
    else
        echo "FAIL ${name}" >&2
        failures=$((failures + 1))
    fi
done

if [ "$failures" -gt 0 ]; then
    echo "${failures} of ${#tests[@]} shell regression test(s) failed." >&2
    exit 1
fi

echo "All ${#tests[@]} shell regression test(s) passed."
