#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Regression: detached or service-managed launchers may have no HOME. Sourcing
# the shared library must not abort under `set -u`, and an explicit
# NUKELAB_ENV_FILE must select that file for disposable stacks.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" > /dev/null 2>&1 && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." > /dev/null 2>&1 && pwd)"
TMP_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-lib-test.XXXXXX")"
trap 'rm -rf "$TMP_DIR"' EXIT

fail() {
    echo "FAIL: $*" >&2
    exit 1
}

# 1. Missing HOME must resolve a usable value and keep LOCK_DIR defined.
resolved=$(env -u HOME XDG_RUNTIME_DIR="$TMP_DIR/runtime" \
    bash -c 'set -euo pipefail; DIR="$1"; source "$1/scripts/lib.sh"; printf "%s\n" "$HOME"; printf "%s\n" "$LOCK_DIR"' _ "$REPO_ROOT")
[ -n "$resolved" ] || fail "missing HOME left HOME empty"
home_value="${resolved%%$'\n'*}"
[ -n "$home_value" ] || fail "missing HOME left HOME empty"
[ -d "$home_value" ] || fail "resolved HOME is not a directory: $home_value"
case "$resolved" in
    *"$TMP_DIR/runtime/nukelab") ;;
    *) fail "LOCK_DIR did not use XDG_RUNTIME_DIR: $resolved" ;;
esac

# 2. An explicit NUKELAB_ENV_FILE must be loaded instead of .env.
printf '%s\n' 'APP_ENV=development' 'NUKELAB_ENV_FILE_MARKER=loaded' > "$TMP_DIR/rehearsal.env"
marker=$(NUKELAB_ENV_FILE="$TMP_DIR/rehearsal.env" XDG_RUNTIME_DIR="$TMP_DIR/runtime" \
    bash -c 'set -euo pipefail; DIR="$1"; source "$1/scripts/lib.sh"; init_env false >/dev/null; printf "%s\n" "${NUKELAB_ENV_FILE_MARKER:-}"' _ "$REPO_ROOT")
[ "$marker" = "loaded" ] || fail "NUKELAB_ENV_FILE override was not loaded (marker=${marker:-empty})"

# 3. A pre-set COMPOSE must survive engine detection (compatibility rehearsals).
compose_override=$(CONTAINER_ENGINE=docker COMPOSE="fake-compose --compat" XDG_RUNTIME_DIR="$TMP_DIR/runtime" \
    bash -c 'set -euo pipefail; DIR="$1"; source "$1/scripts/lib.sh"; docker() { :; }; detect_engine >/dev/null; printf "%s\n" "$COMPOSE"' _ "$REPO_ROOT")
[ "$compose_override" = "fake-compose --compat" ] || fail "COMPOSE override was replaced: $compose_override"

echo "PASS test_lib_home"
