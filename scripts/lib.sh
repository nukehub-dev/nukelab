#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# NukeLab shared helper library for management scripts.
# Source this from any script that needs environment loading or container-engine
# detection so the logic stays in one place.

# Provide plain fallbacks if the sourcing script does not define these helpers.
if ! type -t info | grep -q function 2> /dev/null; then
    info() { echo "ℹ  $*" >&2; }
fi
if ! type -t warn | grep -q function 2> /dev/null; then
    warn() { echo "⚠  $*" >&2; }
fi
if ! type -t die | grep -q function 2> /dev/null; then
    die() {
        echo "✗ $*" >&2
        exit 1
    }
fi

# ─── Colors ────────────────────────────────────────────────────────────────
# Emit ANSI escapes only when writing to a terminal and NO_COLOR is unset, so
# piped output (e.g. `./nukelabctl status | tee log`) stays clean.
if [ -t 1 ] && [ -z "${NO_COLOR:-}" ]; then
    RED=$'\033[0;31m'
    GREEN=$'\033[0;32m'
    YELLOW=$'\033[1;33m'
    BLUE=$'\033[0;34m'
    MAGENTA=$'\033[0;35m'
    CYAN=$'\033[0;36m'
    BOLD=$'\033[1m'
    DIM=$'\033[2m'
    RESET=$'\033[0m'
else
    RED='' GREEN='' YELLOW='' BLUE='' MAGENTA='' CYAN='' BOLD='' DIM='' RESET=''
fi

# ─── Logging ───────────────────────────────────────────────────────────────
# Levels: DEBUG < INFO < OK < WARN < ERROR. Default is INFO.
declare -A _LOG_LEVELS=([DEBUG]=0 [INFO]=1 [OK]=2 [WARN]=3 [ERROR]=4)
LOG_LEVEL="${LOG_LEVEL:-INFO}"
VERBOSE=false
QUIET=false

_log_level_value() {
    echo "${_LOG_LEVELS[$1]:-1}"
}

_log_should_print() {
    local requested="$1"
    local min
    min=$(_log_level_value "$LOG_LEVEL")
    local cur
    cur=$(_log_level_value "$requested")
    [[ $cur -ge $min ]]
}

log_debug() {
    _log_should_print DEBUG || return 0
    echo -e "${DIM}⛏ $*${RESET}" >&2
}
log_info() {
    _log_should_print INFO || return 0
    echo -e "${BLUE}▶${RESET} $*"
}
log_ok() {
    _log_should_print OK || return 0
    echo -e "${GREEN}✓${RESET}  $*"
}
log_warn() {
    _log_should_print WARN || return 0
    echo -e "${YELLOW}⚠${RESET}  $*" >&2
}
log_error() {
    _log_should_print ERROR || return 0
    echo -e "${RED}✗${RESET}  $*" >&2
}

# Backwards-compatible wrappers used by existing command modules.
log() { log_info "$@"; }
info() { log_info "$@"; }
ok() { log_ok "$@"; }
warn() { log_warn "$@"; }
err() { log_error "$@"; }
die() {
    log_error "$@"
    exit 1
}
step() {
    _log_should_print INFO || return 0
    echo -e "\n${BOLD}${MAGENTA}▸${RESET} ${BOLD}$*${RESET}"
}

# ─── Error Handling & Cleanup ──────────────────────────────────────────────
# These traps ensure the concurrency lock is always released and the user gets
# a clear message when something goes wrong.

_cleanup_trap() {
    _release_lock 2> /dev/null || true
}

_interrupt_trap() {
    log_warn "Interrupted by user"
    _release_lock 2> /dev/null || true
    exit 130
}

_error_trap() {
    local last_cmd="$BASH_COMMAND"
    local line_no="${BASH_LINENO[0]}"
    local src="${BASH_SOURCE[1]:-unknown}"
    log_error "Command failed in ${src}:${line_no}: ${last_cmd}"
    _release_lock 2> /dev/null || true
}

# ─── Environment Loading ───────────────────────────────────────────────────
# Usage: load_env_file <file>
# Exports KEY=VALUE lines from the file, skipping comments/blanks and stripping
# trailing inline comments. An optional leading `export ` prefix is tolerated.
# Lines whose key is not a legal shell identifier are skipped with a warning
# instead of aborting the script on the ${!key} indirection. Variables already
# set (non-empty) in the environment are NOT overwritten, so shell exports
# take precedence.
load_env_file() {
    local env_file="$1"
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ ^[[:space:]]*#.*$ ]] && continue
        [[ -z "${line// /}" ]] && continue

        # Tolerate an optional leading `export ` prefix
        local cleaned="${line#export }"

        # Extract KEY=VALUE, then strip trailing inline comments
        # (only when # is preceded by whitespace, preserving # in passwords/URLs)
        if [[ "$cleaned" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)[[:space:]]+#.*$ ]]; then
            cleaned="${BASH_REMATCH[1]}=${BASH_REMATCH[2]}"
            while [[ "$cleaned" == *[[:space:]] ]]; do
                cleaned="${cleaned%[[:space:]]}"
            done
        fi

        # Skip malformed lines (e.g. `FOO-BAR=baz`) instead of crashing on the
        # indirection below. Only the key is logged so values (which may be
        # secrets) stay out of the output.
        local key="${cleaned%%=*}"
        if [[ "$cleaned" != *=* ]] || [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            warn "Skipping invalid line in $env_file (bad key: ${key:-<none>})"
            continue
        fi

        # Only export if the variable is not already set in the environment
        if [ -z "${!key:-}" ]; then
            export "$cleaned" 2> /dev/null || true
        fi
    done < "$env_file"
}

# Usage: _read_env_into_assoc <file> <assoc_array_name>
# Reads active KEY=VALUE lines from <file> into the named associative array.
# Comments, blank lines, and malformed keys are ignored. An optional leading
# `export ` prefix is tolerated, and trailing inline comments are stripped
# (only when # is preceded by whitespace, matching load_env_file).
# The array is reset before populating; values are NOT exported.
_read_env_into_assoc() {
    local env_file="$1"
    local -n _assoc="$2"
    _assoc=()
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ ^[[:space:]]*#.*$ ]] && continue
        [[ -z "${line// /}" ]] && continue

        local cleaned="${line#export }"

        if [[ "$cleaned" =~ ^([A-Za-z_][A-Za-z0-9_]*)=(.*)[[:space:]]+#.*$ ]]; then
            cleaned="${BASH_REMATCH[1]}=${BASH_REMATCH[2]}"
            while [[ "$cleaned" == *[[:space:]] ]]; do
                cleaned="${cleaned%[[:space:]]}"
            done
        fi

        local key="${cleaned%%=*}"
        if [[ "$cleaned" != *=* ]] || [[ ! "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
            continue
        fi

        local value="${cleaned#*=}"
        _assoc["$key"]="$value"
    done < "$env_file"
}

# Usage: _assoc_has_key <assoc_array_name> <key>
# Returns 0 if the associative array contains the given key, 1 otherwise.
_assoc_has_key() {
    local -n _assoc="$1"
    local key="$2"
    [[ -v "_assoc[$key]" ]]
}

# Usage: init_env [dev_mode]
# In dev mode (.env.development present) the dev file is loaded FIRST so its
# values win: load_env_file never overwrites an already-set variable, so .env
# afterwards only fills gaps. In prod mode only .env is loaded. Either way,
# variables already exported in the real environment win over both files.
# Exports NUKELAB_ENV_FILE so compose services can reference the active env file.
init_env() {
    local dev_mode="${1:-false}"
    local _explicit_version=false
    local _explicit_image_tag=false

    # Capture explicit operator pinning before env files are loaded.
    # load_env_file never overwrites an already-set variable, so a value from
    # the real shell environment wins over both .env and .env.development.
    [ -n "${NUKELAB_VERSION:-}" ] && _explicit_version=true
    [ -n "${NUKELAB_IMAGE_TAG:-}" ] && _explicit_image_tag=true

    # A caller-provided NUKELAB_ENV_FILE selects one explicit file. This is
    # used by disposable CI/rehearsal stacks and detached operator launchers;
    # normal commands leave it unset and follow the dev/prod selection below.
    local _env_override="${NUKELAB_ENV_FILE:-}"
    if [ -n "$_env_override" ]; then
        [ -f "$_env_override" ] || die "NUKELAB_ENV_FILE does not exist: $_env_override"
        log "Loading ${BOLD}${_env_override}${RESET}"
        load_env_file "$_env_override"
        export NUKELAB_ENV_FILE="$_env_override"
    elif $dev_mode && [ -f .env.development ]; then
        # Dev mode: load the dev file first so dev values win over .env.
        log "Loading ${BOLD}.env.development${RESET} (dev overrides)"
        load_env_file .env.development
        export NUKELAB_ENV_FILE=".env.development"
        if [ -f .env ]; then
            log "Loading ${BOLD}.env${RESET} (filling gaps)"
            load_env_file .env
        fi
    elif [ -f .env ]; then
        log "Loading ${BOLD}.env${RESET}"
        load_env_file .env
        export NUKELAB_ENV_FILE=".env"
    elif [ -f .env.development ]; then
        log "Loading ${BOLD}.env.development${RESET}"
        load_env_file .env.development
        export NUKELAB_ENV_FILE=".env.development"
    else
        die "No environment file found.\n\n  cp .env.example .env.development"
    fi

    # Env files may also carry explicit pins; an already-set value is never
    # overwritten, so non-empty here means the operator pinned it somewhere.
    [ -n "${NUKELAB_VERSION:-}" ] && _explicit_version=true
    [ -n "${NUKELAB_IMAGE_TAG:-}" ] && _explicit_image_tag=true

    # Default the platform version used by compose build args (APP_VERSION in
    # backend/Dockerfile) to the resolved NukeLab version, stripped of the
    # leading "v" so it matches the bare-semver image tags CI produces. An
    # explicit NUKELAB_VERSION in the environment or an env file wins.
    if [ -z "${NUKELAB_VERSION:-}" ]; then
        local _nv
        _nv="$(_nukelab_version)"
        export NUKELAB_VERSION="${_nv#v}"
    fi

    # Production guard: refuse to operate with the unresolved development
    # fallback version. A production stack must be pinned to a real release
    # via VERSION, a git tag, or an explicit NUKELAB_VERSION / NUKELAB_IMAGE_TAG.
    if [ "${APP_ENV:-}" = "production" ] && [ "$NUKELAB_VERSION" = "0.0.0-dev" ]; then
        die "Production deployments require a release version, but the resolved version is 0.0.0-dev.\n\n\
Resolve this by one of:\n\
  - Create a VERSION file: echo '2.0.0' > VERSION\n\
  - Check out a git tag (vX.Y.Z)\n\
  - Set NUKELAB_VERSION explicitly in the environment or env file\n\
  - Set NUKELAB_IMAGE_TAG explicitly when pulling pre-built images"
    fi

    # Default the registry image tag consumed by compose.yml image:
    # substitutions. When the operator explicitly pinned NUKELAB_VERSION, use
    # it as the image tag unless NUKELAB_IMAGE_TAG was pinned separately.
    # Unpinned deploys float on :latest, matching the pre-existing source-build
    # behavior.
    if [ -z "${NUKELAB_IMAGE_TAG:-}" ]; then
        if $_explicit_version; then
            export NUKELAB_IMAGE_TAG="$NUKELAB_VERSION"
        else
            export NUKELAB_IMAGE_TAG="latest"
        fi
    fi

    # Pinning NUKELAB_VERSION or NUKELAB_IMAGE_TAG switches nukelabctl into
    # pull-based deploys from the GitHub Container Registry.
    if $_explicit_version || $_explicit_image_tag; then
        export NUKELAB_PULL_DEPLOY=true
        log "Pull-based deploy enabled ${DIM}(image tag: ${NUKELAB_IMAGE_TAG})${RESET}"
    else
        export NUKELAB_PULL_DEPLOY=false
    fi
}

# ─── Container Engine ─────────────────────────────────────────────────────-
# Usage: detect_engine
# Sets CONTAINER_ENGINE (podman|docker) and COMPOSE (podman-compose,
# docker-compose, or "<engine> compose").
detect_engine() {
    # A pre-set CONTAINER_ENGINE (docker|podman) wins over auto-detection so
    # users with both runtimes installed are not forced into podman.
    if [ "${CONTAINER_ENGINE:-}" = "docker" ] && command -v docker > /dev/null 2>&1; then
        info "Docker detected (via CONTAINER_ENGINE)"
    elif [ "${CONTAINER_ENGINE:-}" = "podman" ] && command -v podman > /dev/null 2>&1; then
        info "Podman detected (via CONTAINER_ENGINE)"
    elif command -v podman > /dev/null 2>&1; then
        if [ -n "${CONTAINER_ENGINE:-}" ]; then
            warn "CONTAINER_ENGINE='$CONTAINER_ENGINE' is invalid or not installed; auto-detected podman"
        fi
        CONTAINER_ENGINE=podman
        info "Podman detected"
    elif command -v docker > /dev/null 2>&1; then
        if [ -n "${CONTAINER_ENGINE:-}" ]; then
            warn "CONTAINER_ENGINE='$CONTAINER_ENGINE' is invalid or not installed; auto-detected docker"
        fi
        CONTAINER_ENGINE=docker
        info "Docker detected"
    else
        die "Neither podman nor docker found"
    fi

    # A pre-set COMPOSE wins over auto-detection. This is used by disposable
    # stacks and compatibility rehearsals that must exercise a specific
    # Compose CLI; it must be a working compose command for the detected engine.
    if [ -n "${COMPOSE:-}" ]; then
        info "Using Compose override: $COMPOSE"
        return
    fi

    # Probe compose tooling for the selected engine only. podman-compose talks
    # to the podman socket and docker(-)compose to the docker daemon, so
    # falling back across engines would silently target the wrong runtime.
    if [ "$CONTAINER_ENGINE" = "docker" ]; then
        if $CONTAINER_ENGINE compose version > /dev/null 2>&1; then
            COMPOSE="$CONTAINER_ENGINE compose"
        elif command -v docker-compose > /dev/null 2>&1; then
            COMPOSE="docker-compose"
        else
            die "No compose command found (tried: docker compose, docker-compose)"
        fi
    else
        if command -v podman-compose > /dev/null 2>&1; then
            COMPOSE="podman-compose"
        elif $CONTAINER_ENGINE compose version > /dev/null 2>&1; then
            COMPOSE="$CONTAINER_ENGINE compose"
        else
            die "No compose command found (tried: podman-compose, podman compose)"
        fi
    fi
}

# Usage: build_environment_image <caller_script_dir> <name> <env_dir> <tag> [extra_args...]
# Builds an environment image using the detected container engine.
# <caller_script_dir> is the directory containing the invoking build-*.sh script.
# Optional extra_args are forwarded to the container engine build command.
build_environment_image() {
    local caller_dir="$1"
    local name="$2"
    local env_dir="$3"
    local tag="$4"
    shift 4
    local extra_args=("$@")
    local root
    root="$(cd "$caller_dir/../.." > /dev/null 2>&1 && pwd)"

    if [ -z "${CONTAINER_ENGINE:-}" ]; then
        detect_engine
    fi

    log "Building NukeLab $name..."
    cd "$root/environments/$env_dir"
    $CONTAINER_ENGINE build -t "$tag" "${extra_args[@]}" .

    log_ok "$name built successfully!"
}

# Usage: setup_podman_socket
# When running under Podman, ensure DOCKER_SOCKET points to the active API socket.
setup_podman_socket() {
    [ "$CONTAINER_ENGINE" != "podman" ] && return

    # Env files do not perform shell expansion, so a value like
    # ${XDG_RUNTIME_DIR}/podman/podman.sock is taken literally. Replace any
    # literal reference with the actual variable value, and collapse the
    # common copy-paste mistake /run/user/1000${XDG_RUNTIME_DIR}/... so the
    # path becomes valid.
    if [ -n "${DOCKER_SOCKET:-}" ] && [ -n "${XDG_RUNTIME_DIR:-}" ]; then
        DOCKER_SOCKET="${DOCKER_SOCKET//\$\{XDG_RUNTIME_DIR\}/$XDG_RUNTIME_DIR}"
        DOCKER_SOCKET="${DOCKER_SOCKET//\$XDG_RUNTIME_DIR/$XDG_RUNTIME_DIR}"
        while [[ "$DOCKER_SOCKET" == *"$XDG_RUNTIME_DIR$XDG_RUNTIME_DIR"* ]]; do
            DOCKER_SOCKET="${DOCKER_SOCKET/$XDG_RUNTIME_DIR$XDG_RUNTIME_DIR/$XDG_RUNTIME_DIR}"
        done
    fi

    # If DOCKER_SOCKET is set but doesn't exist, override it
    if [ -n "${DOCKER_SOCKET:-}" ] && [ ! -S "$DOCKER_SOCKET" ]; then
        warn "DOCKER_SOCKET=$DOCKER_SOCKET not found, auto-detecting..."
        unset DOCKER_SOCKET
    fi

    # Auto-detect if not set
    if [ -z "${DOCKER_SOCKET:-}" ]; then
        SOCK=$(podman info --format '{{.Host.RemoteSocket.Path}}' 2> /dev/null || true)
        if [ -n "$SOCK" ]; then
            export DOCKER_SOCKET="$SOCK"
        elif [ -n "${XDG_RUNTIME_DIR:-}" ] && [ -S "$XDG_RUNTIME_DIR/podman/podman.sock" ]; then
            export DOCKER_SOCKET="$XDG_RUNTIME_DIR/podman/podman.sock"
        elif [ -S /run/podman/podman.sock ]; then
            # Rootful fallback only when the socket actually exists; otherwise
            # leave DOCKER_SOCKET unset so the failure later is unmistakable.
            export DOCKER_SOCKET="/run/podman/podman.sock"
        fi
        if [ -n "${DOCKER_SOCKET:-}" ]; then
            info "Using Podman socket: $DOCKER_SOCKET"
        else
            warn "No Podman socket found; DOCKER_SOCKET left unset"
        fi
    fi

    if [ -n "${DOCKER_SOCKET:-}" ]; then
        export DOCKER_NUKELAB_HOST="$DOCKER_SOCKET"
    fi
}

# ─── State Persistence ─────────────────────────────────────────────────────
# Remember the compose configuration used at start so stop/status/logs/etc.
# operate on the actual stack even when env vars are no longer exported.

persist_state() {
    local tmp_state="${STATE_FILE}.tmp.$$"
    {
        echo "# NukeLab runtime state — auto-generated by nukelabctl"
        echo "# Do not edit by hand; delete this file to force env-based fallback."
        echo "NUKELAB_USE_DEV_MODE=$USE_DEV_MODE"
        echo "NUKELAB_TARGET=$TARGET"
        echo "NUKELAB_PROJECT_NAME=$COMPOSE_PROJECT_NAME"
        echo "NUKELAB_PGBOUNCER_ENABLED=${PGBOUNCER_ENABLED:-false}"
        echo "NUKELAB_PROMETHEUS_ENABLED=${PROMETHEUS_ENABLED:-false}"
        echo "NUKELAB_GRAFANA_ENABLED=${GRAFANA_ENABLED:-false}"
        echo "NUKELAB_ALERTMANAGER_ENABLED=${ALERTMANAGER_ENABLED:-false}"
        echo "NUKELAB_TRACING_ENABLED=${TRACING_ENABLED:-false}"
        printf 'NUKELAB_COMPOSE_ARGS=('
        local first=true
        for arg in "${COMPOSE_ARGS[@]}"; do
            if $first; then
                first=false
            else
                printf ' '
            fi
            printf '%q' "$arg"
        done
        printf ')\n'
    } > "$tmp_state"
    mv "$tmp_state" "$STATE_FILE"
}

restore_state() {
    if [ ! -f "$STATE_FILE" ]; then
        return 1
    fi

    # Capture env values and the command-line target before the state file
    # overwrites them. The user-specified target always wins over saved state.
    local _orig_target="$TARGET"
    local _orig_pgbouncer="${PGBOUNCER_ENABLED:-}"
    local _orig_prometheus="${PROMETHEUS_ENABLED:-}"
    local _orig_grafana="${GRAFANA_ENABLED:-}"
    local _orig_alertmanager="${ALERTMANAGER_ENABLED:-}"
    local _orig_tracing="${TRACING_ENABLED:-}"

    # shellcheck source=/dev/null
    source "$STATE_FILE"

    TARGET="$_orig_target"

    # The state file is already mode-specific (prod vs dev), so the saved mode
    # should match the current command. If it doesn't, trust the current mode
    # and let setup_compose_args rebuild the correct project args.
    if [ "${NUKELAB_USE_DEV_MODE:-false}" != "$USE_DEV_MODE" ]; then
        warn "State file mode (${NUKELAB_USE_DEV_MODE:-false}) does not match current command (dev=$USE_DEV_MODE); using current mode"
        return 1
    fi

    PGBOUNCER_ENABLED="${NUKELAB_PGBOUNCER_ENABLED:-false}"
    PROMETHEUS_ENABLED="${NUKELAB_PROMETHEUS_ENABLED:-false}"
    GRAFANA_ENABLED="${NUKELAB_GRAFANA_ENABLED:-false}"
    ALERTMANAGER_ENABLED="${NUKELAB_ALERTMANAGER_ENABLED:-false}"
    TRACING_ENABLED="${NUKELAB_TRACING_ENABLED:-false}"

    # Adopt the compose project the stack was actually started with so
    # stop/status/logs query that project. State files written before
    # COMPOSE_PROJECT_NAME was persisted lack the variable; in that case keep
    # the project the dispatcher selected for the current mode.
    if [ -n "${NUKELAB_PROJECT_NAME:-}" ]; then
        COMPOSE_PROJECT_NAME="$NUKELAB_PROJECT_NAME"
        export COMPOSE_PROJECT_NAME
    fi

    if [ ${#NUKELAB_COMPOSE_ARGS[@]} -gt 0 ]; then
        COMPOSE_ARGS=("${NUKELAB_COMPOSE_ARGS[@]}")
    fi

    # Dev compose file is generated by setup_compose_args; recreate it if missing
    # so restored COMPOSE_ARGS remain valid.
    if $USE_DEV_MODE && [ ! -f "$DEV_COMPOSE_FILE" ]; then
        cat > "$DEV_COMPOSE_FILE" << 'EOF'
services:
  backend:
    command:
      - uvicorn
      - app.main:app
      - --host
      - 0.0.0.0
      - --port
      - "8000"
      - --reload
      - --reload-dir
      - /app/app
      - --reload-exclude
      - "*__pycache__*"
      - --reload-exclude
      - "*.pyc"
      - --timeout-keep-alive
      - "30"
    volumes:
      - ./backend:/app:Z
      - ./resources:/app/resources:ro
  celery-worker:
    volumes:
      - ./backend:/app:Z
      - ./resources:/app/resources:ro
  celery-beat:
    volumes:
      - ./backend:/app:Z
      - ./resources:/app/resources:ro
EOF
    fi

    info "Restoring compose configuration from previous start"

    # Warn when the current environment contradicts the persisted state.
    if [ -n "$_orig_pgbouncer" ] && [ "$_orig_pgbouncer" != "$PGBOUNCER_ENABLED" ]; then
        warn "PGBOUNCER_ENABLED=$PGBOUNCER_ENABLED (from state) overrides current env value $_orig_pgbouncer"
    fi
    if [ -n "$_orig_prometheus" ] && [ "$_orig_prometheus" != "$PROMETHEUS_ENABLED" ]; then
        warn "PROMETHEUS_ENABLED=$PROMETHEUS_ENABLED (from state) overrides current env value $_orig_prometheus"
    fi
    if [ -n "$_orig_grafana" ] && [ "$_orig_grafana" != "$GRAFANA_ENABLED" ]; then
        warn "GRAFANA_ENABLED=$GRAFANA_ENABLED (from state) overrides current env value $_orig_grafana"
    fi
    if [ -n "$_orig_alertmanager" ] && [ "$_orig_alertmanager" != "$ALERTMANAGER_ENABLED" ]; then
        warn "ALERTMANAGER_ENABLED=$ALERTMANAGER_ENABLED (from state) overrides current env value $_orig_alertmanager"
    fi
    if [ -n "$_orig_tracing" ] && [ "$_orig_tracing" != "$TRACING_ENABLED" ]; then
        warn "TRACING_ENABLED=$TRACING_ENABLED (from state) overrides current env value $_orig_tracing"
    fi

    return 0
}

clear_state() {
    rm -f "$STATE_FILE"
    rm -f "$DEV_COMPOSE_FILE"
    rm -f "$FRONTEND_PID_FILE"
}

# ─── Mutual Exclusion ──────────────────────────────────────────────────────
# Dev and prod share container names, so only one may run at a time.
# These helpers detect whether a stack is running and refuse to start a new
# one when the opposite stack is active.

# Return 0 if any container matching the project prefix is running.
_project_containers_running() {
    local _cmd="podman"
    [ "$CONTAINER_ENGINE" = "docker" ] && _cmd="docker"
    $_cmd ps --format '{{.Names}}' 2> /dev/null | grep -qE '^nukelab-'
}

# Warn when NukeLab containers are running but we have no state file. This
# usually means a previous run left orphans behind.
_warn_stale_containers() {
    if [ ! -f "$STATE_FILE" ] && _project_containers_running; then
        warn "NukeLab containers are already running but no state file was found ($STATE_FILE)."
        info "This can happen if a previous run crashed or the state file was deleted."
        info "Stop them first to avoid conflicts:"
        echo "  ./nukelabctl stop"
        echo "  # or, if the state file is missing:"
        echo "  $CONTAINER_ENGINE stop \$($CONTAINER_ENGINE ps -q --filter name=^nukelab-)"
        echo "  $CONTAINER_ENGINE rm -f \$($CONTAINER_ENGINE ps -aq --filter name=^nukelab-)"
    fi
}

# Return 0 if any container of the given compose project is running.
# Detection is engine-level via the project label that both docker compose
# and podman-compose stamp on every container — it needs no compose files
# (which may not exist on disk anymore) and never fails open the way a
# compose invocation error does.
_project_stack_running() {
    local _project="$1"
    [ -n "$_project" ] || return 1
    [ -n "$($CONTAINER_ENGINE ps -q \
        --filter "label=com.docker.compose.project=$_project" \
        --filter status=running 2> /dev/null)" ]
}

# Return 0 if any container of the current stack's project is running. The
# directory-derived legacy project is checked too: stacks started before
# COMPOSE_PROJECT_NAME was exported live under basename "$DIR".
_is_stack_running() {
    local _proj _probed=" "
    for _proj in "${COMPOSE_PROJECT_NAME:-}" "$(basename "$DIR")"; do
        [ -z "$_proj" ] && continue
        case "$_probed" in *" $_proj "*) continue ;; esac
        _probed="$_probed$_proj "
        if _project_stack_running "$_proj"; then
            return 0
        fi
    done
    return 1
}

# Return 0 if the opposite-mode stack is currently running.
_other_stack_running() {
    local other_state_file
    if $USE_DEV_MODE; then
        other_state_file="$PROD_STATE_FILE"
    else
        other_state_file="$DEV_STATE_FILE"
    fi

    [ -f "$other_state_file" ] || return 1

    # Source the other state file for NUKELAB_PROJECT_NAME (new-format state
    # files record the project that actually created the stack).
    # shellcheck source=/dev/null
    source "$other_state_file"

    local _other_project
    if $USE_DEV_MODE; then
        _other_project="${PROD_PROJECT_NAME:-}"
    else
        _other_project="${DEV_PROJECT_NAME:-}"
    fi

    # Candidates: the other mode's project, the project recorded in the other
    # stack's state file, and the directory-derived legacy project. Our own
    # project is always excluded — otherwise e.g. a prod `start` would count
    # the already-running prod stack (basename "$DIR" == nukelab here) as the
    # other stack and break idempotent starts.
    local _proj _probed=" "
    for _proj in "$_other_project" "${NUKELAB_PROJECT_NAME:-}" "$(basename "$DIR")"; do
        [ -z "$_proj" ] && continue
        [ "$_proj" = "${COMPOSE_PROJECT_NAME:-}" ] && continue
        case "$_probed" in *" $_proj "*) continue ;; esac
        _probed="$_probed$_proj "
        if _project_stack_running "$_proj"; then
            return 0
        fi
    done
    return 1
}

# Block start when the opposite stack is running.
_require_other_stack_stopped() {
    if _other_stack_running; then
        if $USE_DEV_MODE; then
            die "Production stack is already running.\n\nStop it first:\n  ./nukelabctl stop\n\nThen run:\n  ./nukelabctl dev start"
        else
            die "Development stack is already running.\n\nStop it first:\n  ./nukelabctl dev stop\n\nThen run:\n  ./nukelabctl start"
        fi
    fi
}

# ─── Compose Args ──────────────────────────────────────────────────────────
setup_compose_args() {
    # Dev and prod are separate Compose projects (via the exported
    # COMPOSE_PROJECT_NAME) but share container names, so they remain
    # mutually exclusive: only one may be running at a time.
    COMPOSE_ARGS=(-f "$COMPOSE_FILE")

    if $USE_DEV_MODE; then
        cat > "$DEV_COMPOSE_FILE" << 'EOF'
services:
  backend:
    command:
      - uvicorn
      - app.main:app
      - --host
      - 0.0.0.0
      - --port
      - "8000"
      - --reload
      - --reload-dir
      - /app/app
      - --reload-exclude
      - "*__pycache__*"
      - --reload-exclude
      - "*.pyc"
      - --timeout-keep-alive
      - "30"
    volumes:
      - ./backend:/app:Z
      - ./resources:/app/resources:ro
  celery-worker:
    volumes:
      - ./backend:/app:Z
      - ./resources:/app/resources:ro
  celery-beat:
    volumes:
      - ./backend:/app:Z
      - ./resources:/app/resources:ro
EOF
        COMPOSE_ARGS+=(-f "$DEV_COMPOSE_FILE")
    else
        rm -f "$DEV_COMPOSE_FILE"
    fi

    # Include overlays from env var (space-separated) and CLI flags
    if [ -n "${COMPOSE_OVERLAYS:-}" ]; then
        read -ra _env_overlays <<< "$COMPOSE_OVERLAYS"
        COMPOSE_OVERLAY_FILES+=("${_env_overlays[@]}")
    fi

    # Auto-inject PgBouncer overlay when explicitly enabled
    if [ "${PGBOUNCER_ENABLED:-false}" = "true" ]; then
        local _pgbouncer_overlay="compose.pgbouncer.yml"
        local _pgbouncer_found=false
        for _o in "${COMPOSE_OVERLAY_FILES[@]}"; do
            if [ "$_o" = "$_pgbouncer_overlay" ]; then
                _pgbouncer_found=true
                break
            fi
        done
        if ! $_pgbouncer_found; then
            COMPOSE_OVERLAY_FILES+=("$_pgbouncer_overlay")
            info "Adding overlay $_pgbouncer_overlay"
        fi

        # Warn if the database host/port point to PgBouncer (migrations should use direct Postgres)
        if [[ "${DATABASE_HOST:-postgres}" == "pgbouncer" ]] || [[ "${DATABASE_PORT:-5432}" == "6432" ]]; then
            warn "Database host/port point to PgBouncer. Migrations should use direct Postgres."
            info "Hint: Keep DATABASE_HOST=postgres and DATABASE_PORT=5432 for DDL/migrations"
        fi
    fi

    # Auto-inject monitoring overlay when Prometheus or Grafana is enabled.
    # Skip it during backend tests to avoid postgres-exporter consuming
    # connections and competing with the test database.
    if [ "${CMD:-}" != "test" ] && ([[ "${PROMETHEUS_ENABLED:-false}" == "true" ]] || [[ "${GRAFANA_ENABLED:-false}" == "true" ]]); then
        local _monitoring_overlays=("compose.monitoring.yml")
        if [ "${PGBOUNCER_ENABLED:-false}" = "true" ]; then
            _monitoring_overlays+=("compose.monitoring-pgbouncer.yml")
        fi
        for _monitoring_overlay in "${_monitoring_overlays[@]}"; do
            local _monitoring_found=false
            for _o in "${COMPOSE_OVERLAY_FILES[@]}"; do
                if [ "$_o" = "$_monitoring_overlay" ]; then
                    _monitoring_found=true
                    break
                fi
            done
            if ! $_monitoring_found; then
                COMPOSE_OVERLAY_FILES+=("$_monitoring_overlay")
                info "Adding overlay $_monitoring_overlay"
            fi
        done
    fi

    # Auto-inject Alertmanager overlay when enabled
    if [ "${NO_ALERTMANAGER:-false}" = "true" ]; then
        log_debug "Skipping Alertmanager overlay (--no-alertmanager / test mode)"
    elif [[ "${ALERTMANAGER_ENABLED:-false}" == "true" ]]; then
        local _alertmanager_overlay="compose.alertmanager.yml"
        local _alertmanager_found=false
        for _o in "${COMPOSE_OVERLAY_FILES[@]}"; do
            if [ "$_o" = "$_alertmanager_overlay" ]; then
                _alertmanager_found=true
                break
            fi
        done
        if ! $_alertmanager_found; then
            COMPOSE_OVERLAY_FILES+=("$_alertmanager_overlay")
            info "Adding overlay $_alertmanager_overlay"
        fi
    fi

    # Auto-inject tracing overlay when enabled
    if [[ "${TRACING_ENABLED:-false}" == "true" ]]; then
        local _tracing_overlay="compose.tracing.yml"
        local _tracing_found=false
        for _o in "${COMPOSE_OVERLAY_FILES[@]}"; do
            if [ "$_o" = "$_tracing_overlay" ]; then
                _tracing_found=true
                break
            fi
        done
        if ! $_tracing_found; then
            COMPOSE_OVERLAY_FILES+=("$_tracing_overlay")
            info "Adding overlay $_tracing_overlay"
        fi
    fi

    # Deduplicate
    declare -A _seen_overlays
    for overlay in "${COMPOSE_OVERLAY_FILES[@]}"; do
        if [ -z "${_seen_overlays[$overlay]:-}" ]; then
            _seen_overlays[$overlay]=1
            if [ -f "$overlay" ]; then
                COMPOSE_ARGS+=(-f "$overlay")
            else
                warn "Compose overlay not found: $overlay"
            fi
        fi
    done
}

# ─── Pre-flight Validation ─────────────────────────────────────────────────
# Usage: preflight_checks
# Performs a set of cheap, host-side sanity checks before mutating commands
# such as start/build/update/test. Prints actionable errors and exits on
# failure. Set SKIP_PORT_CHECK=true to bypass the port checks.

_preflight_port_in_use() {
    local port="$1"
    if command -v ss > /dev/null 2>&1; then
        ss -tln 2> /dev/null | grep -Eq ":${port}[[:space:]]" && return 0
    elif command -v netstat > /dev/null 2>&1; then
        netstat -tln 2> /dev/null | grep -Eq ":${port}[[:space:]]" && return 0
    else
        # No tool available — warn once but do not block.
        if [ -z "${_PREFLIGHT_PORT_TOOL_WARNED:-}" ]; then
            _PREFLIGHT_PORT_TOOL_WARNED=1
            warn "Neither 'ss' nor 'netstat' found; skipping port availability check"
        fi
        return 1
    fi
    return 1
}

_preflight_check_ports() {
    local ports=(8080 8443)
    if $USE_DEV_MODE; then
        ports+=(5173)
    fi
    if [ "${PGBOUNCER_ENABLED:-false}" = "true" ]; then
        ports+=(6432)
    fi
    if [ "${TRACING_ENABLED:-false}" = "true" ]; then
        ports+=(4317 4318)
    fi

    local busy=()
    for port in "${ports[@]}"; do
        if _preflight_port_in_use "$port"; then
            busy+=("$port")
        fi
    done

    if [ ${#busy[@]} -gt 0 ]; then
        die "Port(s) already in use: ${busy[*]}\n\nFree them or choose different ports.\nUse --skip-port-check to bypass this check."
    fi
}

preflight_checks() {
    log_debug "Running pre-flight checks"

    # 1. Environment files
    if $USE_DEV_MODE; then
        if [ ! -f .env ] && [ ! -f .env.development ]; then
            die "No environment file found.\n\n  cp .env.example .env.development"
        fi
    else
        if [ ! -f .env ] && [ ! -f .env.development ]; then
            die "No environment file found.\n\n  cp .env.example .env"
        fi
    fi

    # 2. Container engine and daemon/socket reachability
    if ! command -v "$CONTAINER_ENGINE" > /dev/null 2>&1; then
        die "Container engine '$CONTAINER_ENGINE' not found"
    fi
    if ! "$CONTAINER_ENGINE" info > /dev/null 2>&1; then
        die "Container engine '$CONTAINER_ENGINE' is not running or not reachable\n\nPodman: podman machine start\nDocker: sudo systemctl start docker"
    fi

    # 3. Production secrets sanity check
    if [ "${APP_ENV:-development}" = "production" ]; then
        local jwt="${JWT_SECRET:-}"
        if [ -z "$jwt" ] || [[ "$jwt" == dev-jwt-secret-change-in-production* ]] || [ "${#jwt}" -lt 32 ]; then
            die "JWT_SECRET is unset or still using the development default.\nSet a strong, unique secret before running in production."
        fi

        local session="${SESSION_SECRET:-}"
        if [ -z "$session" ] || [[ "$session" == dev-session-secret-change-in-production* ]]; then
            die "SESSION_SECRET is unset or still using the development default.\nSet a strong, unique secret before running in production."
        fi
    fi

    # 4. Volume storage path
    # Required in both dev and prod because compose.yml mounts it into backend
    # and backend-test services.
    if [ -z "${VOLUME_STORAGE_PATH:-}" ]; then
        die "VOLUME_STORAGE_PATH is required but not set.\n\nSet it in .env or .env.development, for example:\n  VOLUME_STORAGE_PATH=/var/lib/nukelab/volumes\n\nFor local development you can use:\n  VOLUME_STORAGE_PATH=/tmp/nukelab-volumes"
    fi
    if [ ! -d "$VOLUME_STORAGE_PATH" ]; then
        if [ "${APP_ENV:-development}" = "production" ]; then
            die "VOLUME_STORAGE_PATH does not exist: $VOLUME_STORAGE_PATH"
        else
            warn "Creating VOLUME_STORAGE_PATH directory: $VOLUME_STORAGE_PATH"
            mkdir -p "$VOLUME_STORAGE_PATH" || die "Failed to create $VOLUME_STORAGE_PATH"
        fi
    fi

    # 5. Ports
    if [ "${SKIP_PORT_CHECK:-false}" != "true" ]; then
        _preflight_check_ports
    else
        log_debug "Skipping port checks (--skip-port-check)"
    fi

    log_debug "Pre-flight checks passed"
}

# ─── Concurrency Lock ──────────────────────────────────────────────────────
# Prevents two nukelabctl invocations from running conflicting operations at the
# same time. The lock file stores the PID and command of the holding process.
#
# When flock(1) is available the lock is an exclusive flock on a persistent
# fd: acquisition is atomic (no check-then-write race) and the kernel releases
# it when the process dies, even on SIGKILL. The lock file is never deleted or
# renamed on this path — flock is tied to the inode, so replacing the file
# would let two processes hold locks on different inodes at once. Without
# flock we fall back to atomic pidfile creation via `set -o noclobber`.
#
# Release is chained into the dispatcher's existing traps: _cleanup_trap,
# _interrupt_trap, and _error_trap already call _release_lock. _acquire_lock
# deliberately does NOT install its own trap — clobbering the dispatcher's
# handlers would let SIGTERM fall through without exiting and lose the
# Ctrl-C exit-130 semantics.

# Non-interactive service managers and detached verifier launchers may unset
# HOME. Docker reads its client config from HOME, and the lock lives below it,
# so resolve a usable directory instead of failing under `set -u`.
_nukelab_resolve_home() {
    local candidate="${HOME:-}"
    if [ -z "$candidate" ] && command -v getent > /dev/null 2>&1; then
        candidate=$(getent passwd "$(id -u)" 2> /dev/null | cut -d: -f6 || true)
    fi
    if [ -z "$candidate" ] || [ ! -d "$candidate" ]; then
        candidate="${TMPDIR:-/tmp}/nukelab-home-$(id -u)"
    fi
    printf '%s\n' "$candidate"
}

if [ -z "${HOME:-}" ]; then
    HOME="$(_nukelab_resolve_home)"
    export HOME
fi

LOCK_DIR="${XDG_RUNTIME_DIR:-$HOME/.local/share}/nukelab"
LOCK_FILE="$LOCK_DIR/manage.lock"
_LOCK_OWNER_PID=""
_LOCK_METHOD=""
_LOCK_FD=""

_acquire_lock() {
    mkdir -p "$LOCK_DIR"
    if command -v flock > /dev/null 2>&1; then
        _acquire_lock_flock
    else
        _acquire_lock_pidfile
    fi
    _LOCK_OWNER_PID=$BASHPID
}

_acquire_lock_flock() {
    exec {_LOCK_FD}>> "$LOCK_FILE"
    if ! flock -n "$_LOCK_FD"; then
        local other_pid other_cmd
        other_pid=$(awk 'NR==1' "$LOCK_FILE" 2> /dev/null || true)
        other_cmd=$(sed -n '2p' "$LOCK_FILE" 2> /dev/null || true)
        die "Another nukelabctl process is already running (PID ${other_pid:-unknown}, command: ${other_cmd:-unknown}).\nWait for it to finish or remove $LOCK_FILE if it crashed."
    fi
    # Holding the lock makes this truncate-and-rewrite safe: contenders only
    # read the file after their own flock attempt fails.
    printf '%s\n%s\n' "$BASHPID" "$CMD ${TARGET:-}" > "$LOCK_FILE"
    _LOCK_METHOD=flock
}

_acquire_lock_pidfile() {
    # $BASHPID must be captured OUTSIDE the noclobber subshells below: inside
    # them it would be the transient subshell PID, which is dead by the time a
    # contender checks liveness — the lock would look instantly stale.
    local _pid=$BASHPID
    if (
        set -o noclobber
        printf '%s\n%s\n' "$_pid" "$CMD ${TARGET:-}" > "$LOCK_FILE"
    ) 2> /dev/null; then
        _LOCK_METHOD=pidfile
        return
    fi

    local other_pid
    other_pid=$(awk 'NR==1' "$LOCK_FILE" 2> /dev/null || true)
    if [ -n "$other_pid" ] && kill -0 "$other_pid" 2> /dev/null; then
        local other_cmd
        other_cmd=$(sed -n '2p' "$LOCK_FILE" 2> /dev/null || true)
        die "Another nukelabctl process is already running (PID $other_pid, command: ${other_cmd:-unknown}).\nWait for it to finish or remove $LOCK_FILE if it crashed."
    fi
    warn "Stale lock found (PID ${other_pid:-unknown}). Removing..."
    rm -f "$LOCK_FILE"
    # Retry once; noclobber keeps this create atomic, so a simultaneous
    # contender either wins or dies here — never both.
    if (
        set -o noclobber
        printf '%s\n%s\n' "$_pid" "$CMD ${TARGET:-}" > "$LOCK_FILE"
    ) 2> /dev/null; then
        _LOCK_METHOD=pidfile
    else
        die "Could not acquire lock $LOCK_FILE (lost race with another nukelabctl). Try again."
    fi
}

# Release the lock. Only the process that acquired it may release it: ERR
# traps inherited via `set -E` also fire inside subshells (e.g. command
# substitutions), where $BASHPID differs from the lock owner and this becomes
# a no-op. $$ cannot be used for the check — it equals the parent PID there.
_release_lock() {
    [ -n "$_LOCK_OWNER_PID" ] && [ "$_LOCK_OWNER_PID" = "$BASHPID" ] || return 0
    case "$_LOCK_METHOD" in
        flock)
            if [ -n "$_LOCK_FD" ]; then
                flock -u "$_LOCK_FD" 2> /dev/null || true
                exec {_LOCK_FD}>&-
                _LOCK_FD=""
            fi
            ;;
        pidfile)
            rm -f "$LOCK_FILE"
            ;;
    esac
    _LOCK_OWNER_PID=""
    _LOCK_METHOD=""
}

# ─── Output Helpers ────────────────────────────────────────────────────────
# Run a command, hiding stdout unless --verbose is set. stderr is always shown
# so failures are visible.
_run_quiet_unless_verbose() {
    if $VERBOSE; then
        "$@"
    else
        "$@" > /dev/null
    fi
}

# Bring up services, suppressing the noisy "no container with name ..." warnings
# compose prints on a fresh start/restart unless --verbose is requested. The
# companion --build/--no-build flag is selected by START_BUILD which is set by
# parse_start_args / parse_restart_args before this is called.
_start_compose_up() {
    local _up_args=(-d)
    if ${START_BUILD:-true}; then
        _up_args+=(--build)
    else
        _up_args+=(--no-build)
    fi

    if $VERBOSE; then
        _run_quiet_unless_verbose $COMPOSE "${COMPOSE_ARGS[@]}" up "${_up_args[@]}" "$@"
    else
        local _up_out
        _up_out=$(mktemp)
        if ! $COMPOSE "${COMPOSE_ARGS[@]}" up "${_up_args[@]}" "$@" > "$_up_out" 2>&1; then
            cat "$_up_out" >&2
            rm -f "$_up_out"
            return 1
        fi
        rm -f "$_up_out"
    fi
}

# ─── Service / Container Helpers ───────────────────────────────────────────
is_frontend_running() {
    [ -f "$FRONTEND_PID_FILE" ] && kill -0 "$(cat "$FRONTEND_PID_FILE")" 2> /dev/null
}

kill_frontend() {
    if is_frontend_running; then
        local pid
        pid=$(cat "$FRONTEND_PID_FILE")
        # PIDs get recycled: before signalling, confirm the process still
        # looks like the Vite/npm/node dev server. If not, the pidfile is
        # stale — drop it instead of killing an unrelated process.
        local cmdline
        cmdline=$(tr '\0' ' ' < "/proc/$pid/cmdline" 2> /dev/null || ps -p "$pid" -o args= 2> /dev/null || true)
        if [[ ! "$cmdline" =~ node|npm|vite ]]; then
            warn "PID $pid from $FRONTEND_PID_FILE is not a node/npm/vite process (${cmdline:-unknown}); removing stale PID file"
            rm -f "$FRONTEND_PID_FILE"
            return
        fi
        log "Stopping frontend (PID: $pid)..."
        # Vite is spawned by npm/node; kill child processes first so the
        # dev server does not outlive the PID file.
        local children
        children=$(pgrep -P "$pid" 2> /dev/null || true)
        if [ -n "$children" ]; then
            kill $children 2> /dev/null || true
            sleep 0.2
        fi
        kill "$pid" 2> /dev/null || true
        rm -f "$FRONTEND_PID_FILE"
        ok "Frontend stopped"
    fi
}

_container_exists() {
    local name="$1"
    local _cmd="podman"
    [ "$CONTAINER_ENGINE" = "docker" ] && _cmd="docker"
    $_cmd ps -a --filter "name=^${name}$" --format "{{.Names}}" 2> /dev/null | grep -qx "$name"
}

_container_running() {
    local name="$1"
    local _cmd="podman"
    [ "$CONTAINER_ENGINE" = "docker" ] && _cmd="docker"
    $_cmd ps --filter "name=^${name}$" --filter "status=running" --format "{{.Names}}" 2> /dev/null | grep -qx "$name"
}

_stop_orphan_container() {
    local name="$1"
    local _cmd="podman"
    [ "$CONTAINER_ENGINE" = "docker" ] && _cmd="docker"
    if $_cmd ps --filter "name=^${name}$" --filter "status=running" --format "{{.Names}}" 2> /dev/null | grep -qx "$name"; then
        log "Stopping orphan container ${BOLD}$name${RESET}..."
        $_cmd stop -t 10 "$name" > /dev/null 2>&1 || true
    fi
}

# Stop a container only when it is not already managed through compose.
_stop_orphan_if_unmanaged() {
    local overlay="$1"
    local name="$2"
    # If the current compose configuration already includes the overlay,
    # the regular compose stop/rm will handle it; no orphan cleanup needed.
    if _has_overlay "$overlay"; then
        return
    fi
    _stop_orphan_container "$name"
}

is_backend_container_running() {
    # Prefer compose service state so isolated projects (and custom container
    # names) work without hardcoded names. `ps -q` only prints running
    # containers for the selected service.
    if $COMPOSE "${COMPOSE_ARGS[@]}" ps -q backend 2> /dev/null | grep -q .; then
        return 0
    fi

    # Fall back to checking the container engine directly. This lets
    # `nukelabctl test backend` work even when the stack was started with a
    # slightly different set of overlays (e.g. dev mode) because the container
    # name stays the same.
    local _prefix="${NUKELAB_CONTAINER_PREFIX:-nukelab}"
    local _container_cmd="podman"
    if [ "$CONTAINER_ENGINE" = "docker" ]; then
        _container_cmd="docker"
    fi
    $_container_cmd ps --filter "name=^${_prefix}-backend$" --filter "status=running" --format "{{.Names}}" 2> /dev/null | grep -qx "${_prefix}-backend"
}

_has_overlay() {
    # Return 0 if the given compose overlay file is in COMPOSE_ARGS.
    local file="$1"
    for arg in "${COMPOSE_ARGS[@]}"; do
        if [[ "$arg" == "$file" ]]; then
            return 0
        fi
    done
    return 1
}

_backend_services() {
    # Print the list of backend services, including PgBouncer, monitoring, and
    # tracing overlays when enabled.
    local services="traefik postgres redis backend celery-worker celery-beat"
    if _has_overlay "compose.pgbouncer.yml"; then
        services="$services pgbouncer"
    fi
    if _has_overlay "compose.monitoring.yml"; then
        services="$services prometheus grafana postgres-exporter redis-exporter node-exporter celery-exporter"
    fi
    if _has_overlay "compose.alertmanager.yml"; then
        services="$services alertmanager"
    fi
    if _has_overlay "compose.tracing.yml"; then
        services="$services otel-collector jaeger"
    fi
    echo "$services"
}

# Pull an explicitly configured remote volume helper image. Local helper names
# such as `nukelab-volume-helper:latest` are built from this checkout and are
# intentionally skipped. Failures stay non-fatal: recovery capability remains
# unavailable until an operator provides the image.
_pull_volume_helper_image() {
    local image="${VOLUME_BACKUP_HELPER_IMAGE:-}"
    [ -n "$image" ] || return 0
    case "$image" in
        ghcr.io/* | docker.io/* | *.*/*)
            log "Pulling volume helper image: $image"
            $CONTAINER_ENGINE pull "$image" \
                || warn "Could not pull volume helper image: $image"
            ;;
    esac
}

_pullable_infra_services() {
    # Print pullable (non-buildable) infra services, including overlay services
    # when enabled. The app services (backend, celery-worker, celery-beat,
    # frontend) have both image: and build: blocks; in source-build mode their
    # ghcr.io tags may be unavailable without registry auth, so infra pulls
    # must exclude them. Pull-based deploy mode pulls them explicitly.
    local services="traefik postgres redis"
    if _has_overlay "compose.pgbouncer.yml"; then
        services="$services pgbouncer"
    fi
    if _has_overlay "compose.monitoring.yml"; then
        services="$services prometheus grafana postgres-exporter redis-exporter node-exporter celery-exporter"
    fi
    if _has_overlay "compose.alertmanager.yml"; then
        services="$services alertmanager"
    fi
    if _has_overlay "compose.tracing.yml"; then
        services="$services otel-collector jaeger"
    fi
    echo "$services"
}

_stop_dev_stack() {
    # Dev-mode Ctrl+C handler: stop Vite and all backend/monitoring/tracing containers.
    echo ""
    step "Shutting down..."
    kill_frontend
    $COMPOSE "${COMPOSE_ARGS[@]}" stop $(_backend_services) > /dev/null 2>&1 || true
    _stop_orphan_if_unmanaged "compose.pgbouncer.yml" nukelab-pgbouncer
    _stop_orphan_if_unmanaged "compose.tracing.yml" nukelab-otel-collector
    _stop_orphan_if_unmanaged "compose.tracing.yml" nukelab-jaeger
    _release_lock 2> /dev/null || true
    ok "Goodbye!"
    exit 0
}

# Returns a direct Postgres URL built from the database component env vars.
# This is useful for migrations and other DDL operations that must not go
# through PgBouncer.
_direct_database_url() {
    echo "postgresql+asyncpg://${DATABASE_USER:-nukelab}:${DATABASE_PASSWORD:-nukelab123}@${DATABASE_HOST:-postgres}:${DATABASE_PORT:-5432}/${DATABASE_NAME:-nukelab}"
}

# Usage: _pg_dump_backup <output_file>
# Run pg_dump for the configured database into <output_file>. Returns 0 on
# success and removes partial/empty files on failure. stdout is redirected to
# the file; stderr remains visible so errors surface.
_pg_dump_backup() {
    local output_file="$1"
    local backup_dir
    backup_dir=$(dirname "$output_file")
    mkdir -p "$backup_dir"

    local _dump_exit=0
    $COMPOSE "${COMPOSE_ARGS[@]}" exec -T postgres \
        pg_dump -U "${DATABASE_USER:-nukelab}" "${DATABASE_NAME:-nukelab}" \
        > "$output_file" || _dump_exit=$?

    if [ "$_dump_exit" -ne 0 ]; then
        rm -f "$output_file"
        return 1
    fi
    if [ ! -s "$output_file" ]; then
        rm -f "$output_file"
        return 1
    fi
    return 0
}

# Run a command with a timeout when `timeout`(1) is available, otherwise run
# it directly. Usage: _nukelab_timeout <seconds> <command> [args...]
_nukelab_timeout() {
    local seconds="$1"
    shift
    if command -v timeout > /dev/null 2>&1; then
        timeout "$seconds" "$@"
    else
        "$@"
    fi
}

# Read the persisted maintenance_mode value via the postgres container.
# Prints the raw value (may be empty when the table/row is missing) and
# returns non-zero when the query itself fails.
_maintenance_db_value() {
    local value=""
    local _rc=0
    # shellcheck disable=SC2086
    value=$(_nukelab_timeout 30 $COMPOSE "${COMPOSE_ARGS[@]}" exec -T postgres \
        psql -U "${DATABASE_USER:-nukelab}" -d "${DATABASE_NAME:-nukelab}" \
        -t -A -v ON_ERROR_STOP=1 \
        -c "SELECT value FROM system_settings WHERE key = 'maintenance_mode' LIMIT 1" \
        2> /dev/null < /dev/null | tr -d '[:space:]') || _rc=$?
    printf '%s\n' "$value"
    return "$_rc"
}

# Persist maintenance_mode through the private SettingService path.
# Usage: _nukelab_maintenance_set <true|false> [message]
# The boolean and message travel as container env vars (never interpolated
# into the Python source) and the persisted value is verified in the DB.
_nukelab_maintenance_set() {
    local enabled="$1"
    local message="${2:-}"
    case "$enabled" in
        true | false) ;;
        *) return 1 ;;
    esac

    local snippet='import asyncio, os

from app.db.session import AsyncSessionLocal
from app.services.setting_service import SettingService


async def main() -> None:
    async with AsyncSessionLocal() as db:
        await SettingService(db).save_maintenance(
            os.environ["NUKELAB_MAINTENANCE_ENABLED"] == "true",
            os.environ.get("NUKELAB_MAINTENANCE_MESSAGE") or None,
        )


asyncio.run(main())'

    # shellcheck disable=SC2086
    if ! _nukelab_timeout 120 $COMPOSE "${COMPOSE_ARGS[@]}" exec -T \
        -e "NUKELAB_MAINTENANCE_ENABLED=$enabled" \
        -e "NUKELAB_MAINTENANCE_MESSAGE=$message" \
        backend python -c "$snippet" < /dev/null > /dev/null 2>&1; then
        return 1
    fi

    local observed=""
    observed=$(_maintenance_db_value) || return 1
    [ "$observed" = "$enabled" ]
}

# Persist maintenance before a cutover so every later cold start of the
# backend (old or candidate) comes up in maintenance. Only the persisted
# value matters here: callers stop the current backend right after.
# Usage: _nukelab_maintenance_persist [message]
_nukelab_maintenance_persist() {
    local message="${1:-Deployment maintenance}"
    _nukelab_maintenance_set true "$message"
}

# Bounded recreate of only the backend service from its local image.
# Usage: _nukelab_backend_recreate_bounded [timeout_seconds]
_nukelab_backend_recreate_bounded() {
    local seconds="${1:-180}"
    # shellcheck disable=SC2086
    _nukelab_timeout "$seconds" $COMPOSE "${COMPOSE_ARGS[@]}" up -d \
        --no-deps --no-build --pull never --force-recreate backend < /dev/null
}

# Poll the backend container's internal health endpoint until it reports
# HTTP 200 {"status":"healthy"} or the bounded deadline passes. Used after
# clearing maintenance, when each uvicorn worker must reload settings.
# Usage: _nukelab_wait_backend_healthy [timeout_seconds]
_nukelab_wait_backend_healthy() {
    local seconds="${1:-180}"
    local deadline=$(($(date +%s) + seconds))
    local probe='import json, sys, urllib.request

try:
    with urllib.request.urlopen("http://127.0.0.1:8000/health", timeout=3) as resp:
        sys.exit(0 if resp.status == 200 and json.load(resp).get("status") == "healthy" else 1)
except Exception:
    sys.exit(1)'
    while :; do
        # shellcheck disable=SC2086
        if _nukelab_timeout 15 $COMPOSE "${COMPOSE_ARGS[@]}" exec -T backend \
            python -c "$probe" < /dev/null > /dev/null 2>&1; then
            return 0
        fi
        if [ "$(date +%s)" -ge "$deadline" ]; then
            return 1
        fi
        sleep 2
    done
}

# Clear maintenance through the private SettingService path, then force a
# bounded backend recreate so every uvicorn worker reloads the persisted
# setting, and require a healthy internal response. This is the canonical
# clear sequence: never clear only through the admin UI/API, where other
# workers keep serving the stale in-memory value.
_nukelab_maintenance_clear() {
    _nukelab_maintenance_set false "" || return 1
    _nukelab_backend_recreate_bounded || return 1
    _nukelab_wait_backend_healthy 180
}

wait_for_backend() {
    # Always check the local Traefik-exposed backend, not APP_URL. APP_URL may
    # point to an external hostname (e.g., https://lab.nukehub.org) that isn't
    # reachable from the host running nukelabctl during initial startup.
    # Disposable stacks on non-default ports override NUKELAB_HEALTH_URL.
    local url="${NUKELAB_HEALTH_URL:-http://localhost:8080/api/health}"
    local waited=0
    step "Waiting for backend..."
    while ! curl -sf --max-time 5 "$url" > /dev/null 2>&1; do
        sleep 2
        waited=$((waited + 2))
        [ "$waited" -ge 60 ] && {
            warn "Timeout, continuing..."
            return 1
        }
        printf "."
    done
    echo ""
    ok "Backend ready (${waited}s)"
}

# ─── Shared Dev Virtualenv ─────────────────────────────────────────────────
# A single project-local venv at backend/.venv-dev hosts the dev tools listed
# in backend/requirements-dev.txt. Both `lint` (ruff) and `security` (bandit,
# pip-audit) source this; keep it in lib.sh so there is exactly one copy.

DEV_VENV="${DIR}/backend/.venv-dev"

# Ensure the dev venv exists and contains the dev tools. Idempotent and fast:
# once the binaries are present this is a no-op.
_ensure_dev_venv() {
    if [ -x "${DEV_VENV}/bin/ruff" ] && [ -x "${DEV_VENV}/bin/bandit" ] && [ -x "${DEV_VENV}/bin/pip-audit" ]; then
        return 0
    fi

    log_warn "Dev tools not found; creating isolated venv at ${DEV_VENV}..."
    python3 -m venv "$DEV_VENV"
    "$DEV_VENV/bin/pip" install -q --upgrade pip
    "$DEV_VENV/bin/pip" install -q -r "$DIR/backend/requirements-dev.txt"

    if [ ! -x "${DEV_VENV}/bin/ruff" ] || [ ! -x "${DEV_VENV}/bin/bandit" ] || [ ! -x "${DEV_VENV}/bin/pip-audit" ]; then
        die "Failed to install dev tools. Install manually or check network access."
    fi
}

# Resolve a Python dev tool, preferring a global install and falling back to
# the shared dev venv. Prints the absolute path of the binary on stdout.
_ensure_venv_tool() {
    local tool_name="$1"

    if command -v "$tool_name" > /dev/null 2>&1; then
        command -v "$tool_name"
        return 0
    fi

    _ensure_dev_venv
    echo "${DEV_VENV}/bin/${tool_name}"
}

# ─── Version String ─────────────────────────────────────────────────────────
# Resolve the NukeLab version string. Preference order:
#   1. $DIR/VERSION file (publishable artifact)
#   2. git describe --tags (e.g. v2.0, v2.0-3-gabc123)
#   3. hardcoded development fallback (must never look like a release)
#
# Lives in lib.sh (not scripts/manage.d/version.sh) because print_help() in
# nukelabctl calls it before any command module has been sourced.
_nukelab_version() {
    local version
    if [ -f "$DIR/VERSION" ]; then
        version=$(tr -d '[:space:]' < "$DIR/VERSION" 2> /dev/null || true)
        if [ -n "$version" ]; then
            echo "$version"
            return
        fi
    fi
    if command -v git > /dev/null 2>&1 && [ -d "$DIR/.git" ]; then
        # --tags only succeeds when at least one tag exists; --always is
        # intentionally omitted so a bare short-sha never masks the
        # development fallback. The trailing `|| true` plus the `if`
        # guard both neutralize the ERR trap inherited via `set -E` so a
        # tag-less repo falls through to the 0.0.0-dev fallback instead of
        # aborting.
        if version=$(cd "$DIR" && git describe --tags 2> /dev/null || true); then
            if [ -n "$version" ]; then
                echo "$version"
                return
            fi
        fi
    fi
    echo "0.0.0-dev"
}

# ─── Storage Inventory Helpers ──────────────────────────────────────────────
# Read-only inventory shared by `nukelabctl storage` and `nukelabctl clean`.
# Nothing here pulls images, starts/stops containers, prunes resources, or
# writes to the engine/database. Engine and database probes are bounded and
# discard stderr. Collected metadata never includes environment variables,
# owner identifiers, mounts, or credentials.

_STORAGE_SCHEMA="nukelab.storage/v1"

_storage_reset() {
    _STORAGE_DATA_ROOT=""
    _STORAGE_ENGINE_AVAILABLE=false
    _STORAGE_SYSTEM_DF_AVAILABLE=false
    _STORAGE_CONTAINERS_AVAILABLE=false
    _STORAGE_IMAGES_AVAILABLE=false
    _STORAGE_VOLUMES_AVAILABLE=false
    _STORAGE_DB_AVAILABLE=false
    _STORAGE_TEMPLATES_AVAILABLE=false
    _STORAGE_REVISIONS_AVAILABLE=false
    _STORAGE_ORPHAN_DB_AVAILABLE=false
    _STORAGE_NOW_EPOCH=$(date +%s)
    _STORAGE_HOST_PATHS=()
    _STORAGE_SYSTEM_DF=()
    _STORAGE_CONTAINER_IDS=()
    _STORAGE_IMAGE_IDS=()
    _STORAGE_VOLUME_NAMES=()
    _STORAGE_DB_VOLUME_ORDER=()
    declare -gA _STORAGE_PROTECTED_KEYS=()
    declare -gA _STORAGE_DB_VOLUME_IDS_BY_NAME=()
    declare -gA _STORAGE_DB_VOLUME_NAMES_BY_ID=()
    declare -gA _STORAGE_DB_VOLUME_SIZE=()
    declare -gA _STORAGE_DB_VOLUME_QUOTA=()
    declare -gA _STORAGE_DB_VOLUME_STATUS=()
    declare -gA _STORAGE_DB_VOLUME_LAST_MOUNTED=()
    declare -gA _STORAGE_CONTAINER_NAME=()
    declare -gA _STORAGE_CONTAINER_IMAGE=()
    declare -gA _STORAGE_CONTAINER_RUNNING=()
    declare -gA _STORAGE_CONTAINER_COMPOSE=()
    declare -gA _STORAGE_CONTAINER_MANAGED=()
    declare -gA _STORAGE_CONTAINER_SERVER_ID=()
    declare -gA _STORAGE_CONTAINER_JOB_ID=()
    declare -gA _STORAGE_CONTAINER_BATCH_PREP=()
    declare -gA _STORAGE_CONTAINER_LAUNCH_ID=()
    declare -gA _STORAGE_CONTAINER_RECOVERY=()
    declare -gA _STORAGE_CONTAINER_TOOLCHAIN_LOCK=()
    declare -gA _STORAGE_CONTAINER_TOOLCHAIN_POPULATE=()
    declare -gA _STORAGE_CONTAINER_VOLUME_ID=()
    declare -gA _STORAGE_CONTAINER_MOUNTS=()
    declare -gA _STORAGE_CONTAINER_CLASS=()
    declare -gA _STORAGE_CONTAINER_PROTECTED=()
    declare -gA _STORAGE_CONTAINER_IMAGE_IDS=()
    declare -gA _STORAGE_RUNNING_IMAGE_IDS=()
    declare -gA _STORAGE_IMAGE_REFS=()
    declare -gA _STORAGE_IMAGE_DIGESTS=()
    declare -gA _STORAGE_IMAGE_UNTAGGED_REPOS=()
    declare -gA _STORAGE_IMAGE_SIZE=()
    declare -gA _STORAGE_IMAGE_CREATED=()
    declare -gA _STORAGE_IMAGE_CLASS=()
    declare -gA _STORAGE_IMAGE_PROTECTED=()
    declare -gA _STORAGE_IMAGE_SEEN=()
    declare -gA _STORAGE_VOLUME_MANAGED=()
    declare -gA _STORAGE_VOLUME_LABEL_ID=()
    declare -gA _STORAGE_VOLUME_COMPOSE=()
    declare -gA _STORAGE_VOLUME_TOOLCHAIN_IMMUTABLE=()
    declare -gA _STORAGE_VOLUME_TOOLCHAIN_IMAGE=()
    declare -gA _STORAGE_VOLUME_CLASS=()
    declare -gA _STORAGE_VOLUME_PROTECTED=()
    declare -gA _STORAGE_VOLUME_USERS=()
    declare -gA _STORAGE_EXISTING_SERVER_IDS=()
    declare -gA _STORAGE_EXISTING_JOB_IDS=()
    declare -gA _STORAGE_EXISTING_LAUNCH_IDS=()
    declare -gA _STORAGE_EXISTING_VOLUME_REF_IDS=()
    declare -gA _STORAGE_EXISTING_VOLUME_REF_NAMES=()
}

_storage_norm() {
    local value="$1"
    case "$value" in
        "<no value>" | "<nil>" | "null") printf '' ;;
        *) printf '%s' "$value" ;;
    esac
}

_storage_is_uuid() {
    [[ "${1:-}" =~ ^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$ ]]
}

_storage_is_volume_name() {
    [[ "${1:-}" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$ ]]
}

_storage_json_escape() {
    local value="${1:-}"
    value="${value//\\/\\\\}"
    value="${value//\"/\\\"}"
    value="${value//$'\n'/\\n}"
    value="${value//$'\r'/\\r}"
    value="${value//$'\t'/\\t}"
    printf '%s' "$value"
}

_storage_human_bytes() {
    local bytes="${1:-0}"
    [[ "$bytes" =~ ^[0-9]+$ ]] || bytes=0
    if [ "$bytes" -lt 1024 ]; then
        printf '%d B' "$bytes"
    elif [ "$bytes" -lt 1048576 ]; then
        awk -v b="$bytes" 'BEGIN { printf "%.2f KiB", b / 1024 }'
    elif [ "$bytes" -lt 1073741824 ]; then
        awk -v b="$bytes" 'BEGIN { printf "%.2f MiB", b / 1048576 }'
    elif [ "$bytes" -lt 1099511627776 ]; then
        awk -v b="$bytes" 'BEGIN { printf "%.2f GiB", b / 1073741824 }'
    else
        awk -v b="$bytes" 'BEGIN { printf "%.2f TiB", b / 1099511627776 }'
    fi
}

_storage_human_age() {
    local seconds="${1:-0}"
    [[ "$seconds" =~ ^[0-9]+$ ]] || {
        printf 'unknown'
        return 0
    }
    if [ "$seconds" -lt 60 ]; then
        printf '%ds' "$seconds"
    elif [ "$seconds" -lt 3600 ]; then
        printf '%dm' $((seconds / 60))
    elif [ "$seconds" -lt 86400 ]; then
        printf '%dh' $((seconds / 3600))
    else
        printf '%dd' $((seconds / 86400))
    fi
}

# Bounded, SELECT-only query through the stack's postgres service. Callers only
# pass fixed SQL or validated UUID/volume-name literals. Returns nonzero when
# the database is unavailable or the query fails; stderr is discarded.
_storage_psql() {
    local sql="$1"
    [ -n "${COMPOSE:-}" ] || return 1
    local -a compose_args=()
    if declare -p COMPOSE_ARGS > /dev/null 2>&1; then
        compose_args=("${COMPOSE_ARGS[@]}")
    fi
    # COMPOSE may be a multi-word command ("docker compose"); the split is
    # intentional, matching the rest of the management scripts.
    local _rc=0
    # shellcheck disable=SC2086
    _nukelab_timeout 15 $COMPOSE ${compose_args[@]+"${compose_args[@]}"} exec -T postgres \
        psql -X -q -t -A -F '|' -v ON_ERROR_STOP=1 \
        -U "${DATABASE_USER:-nukelab}" -d "${DATABASE_NAME:-nukelab}" \
        -c "$sql" 2> /dev/null < /dev/null || _rc=$?
    return "$_rc"
}

_storage_add_protected_key() {
    local raw="${1:-}" reason="${2:-approved_revision}"
    raw="${raw,,}"
    raw="${raw#"${raw%%[![:space:]]*}"}"
    raw="${raw%"${raw##*[![:space:]]}"}"
    [ -n "$raw" ] || return 0
    [ "$raw" = "<none>" ] && return 0
    if [ -z "${_STORAGE_PROTECTED_KEYS[$raw]:-}" ]; then
        _STORAGE_PROTECTED_KEYS["$raw"]="$reason"
    fi
    local repo=""
    if [[ "$raw" == *@* ]]; then
        repo="${raw%%@*}"
    elif [[ "$raw" != sha256:* ]]; then
        repo="$raw"
        if [[ "$raw" =~ ^(.+):([^:/]+)$ ]]; then
            repo="${BASH_REMATCH[1]}"
        elif [ "$raw" = "$repo" ]; then
            local latest_key="${raw}:latest"
            if [ -z "${_STORAGE_PROTECTED_KEYS[$latest_key]:-}" ]; then
                _STORAGE_PROTECTED_KEYS["$latest_key"]="$reason"
            fi
        fi
    fi
    if [ -n "$repo" ] && [ -z "${_STORAGE_PROTECTED_KEYS[$repo]:-}" ]; then
        _STORAGE_PROTECTED_KEYS["$repo"]="$reason"
    fi
    return 0
}

_storage_image_protection_reason() {
    local key lower repo
    for key in "$@"; do
        [ -n "$key" ] || continue
        lower="${key,,}"
        if [ -n "${_STORAGE_PROTECTED_KEYS[$lower]:-}" ]; then
            printf '%s\n' "${_STORAGE_PROTECTED_KEYS[$lower]}"
            return 0
        fi
        if [[ "$lower" != sha256:* && "$lower" != *@* ]]; then
            repo="$lower"
            if [[ "$lower" =~ ^(.+):([^:/]+)$ ]]; then
                repo="${BASH_REMATCH[1]}"
            fi
            if [ -n "${_STORAGE_PROTECTED_KEYS[$repo]:-}" ]; then
                printf '%s\n' "${_STORAGE_PROTECTED_KEYS[$repo]}"
                return 0
            fi
        fi
    done
    return 1
}

_storage_protection_metadata_complete() {
    [ "$_STORAGE_DB_AVAILABLE" = true ] \
        && [ "$_STORAGE_TEMPLATES_AVAILABLE" = true ] \
        && [ "$_STORAGE_REVISIONS_AVAILABLE" = true ]
}

_storage_load_db_metadata() {
    local out=""
    local id name size quota status last_mounted
    if out=$(_storage_psql "SELECT id::text, name, COALESCE(size_bytes, 0)::text, CASE WHEN max_size_bytes IS NULL THEN '' ELSE max_size_bytes::text END, COALESCE(status, ''), COALESCE(FLOOR(EXTRACT(EPOCH FROM last_mounted_at))::bigint, 0)::text FROM volumes ORDER BY COALESCE(size_bytes, 0) DESC, name"); then
        _STORAGE_DB_AVAILABLE=true
        while IFS='|' read -r id name size quota status last_mounted || [[ -n "$id" ]]; do
            [ -n "$name" ] || continue
            _STORAGE_DB_VOLUME_ORDER+=("$name")
            _STORAGE_DB_VOLUME_IDS_BY_NAME["$name"]="$id"
            _STORAGE_DB_VOLUME_NAMES_BY_ID["${id,,}"]="$name"
            _STORAGE_DB_VOLUME_SIZE["$name"]="${size:-0}"
            _STORAGE_DB_VOLUME_QUOTA["$name"]="${quota:-}"
            _STORAGE_DB_VOLUME_STATUS["$name"]="${status:-}"
            _STORAGE_DB_VOLUME_LAST_MOUNTED["$name"]="${last_mounted:-0}"
        done <<< "$out"
    fi

    local image tool_image
    if out=$(_storage_psql "SELECT COALESCE(image, ''), COALESCE(tool_image, '') FROM environment_templates"); then
        _STORAGE_TEMPLATES_AVAILABLE=true
        while IFS='|' read -r image tool_image || [[ -n "$image" ]]; do
            [ -n "$image" ] && _storage_add_protected_key "$image" environment_template
            [ -n "$tool_image" ] && _storage_add_protected_key "$tool_image" environment_template
        done <<< "$out"
    fi

    local rl rv rr tl tv tr ci cti key
    if out=$(_storage_psql "SELECT COALESCE(runtime_identity->>'local_id', ''), COALESCE(runtime_identity->>'verified_reference', ''), COALESCE(runtime_identity->>'requested_reference', ''), COALESCE(toolchain_identity->>'local_id', ''), COALESCE(toolchain_identity->>'verified_reference', ''), COALESCE(toolchain_identity->>'requested_reference', ''), COALESCE(configuration->>'image', ''), COALESCE(configuration->>'tool_image', '') FROM environment_revisions"); then
        _STORAGE_REVISIONS_AVAILABLE=true
        while IFS='|' read -r rl rv rr tl tv tr ci cti || [[ -n "$rl" ]]; do
            for key in "$rl" "$rv" "$rr" "$tl" "$tv" "$tr" "$ci" "$cti"; do
                [ -n "$key" ] && _storage_add_protected_key "$key" approved_revision
            done
        done <<< "$out"
    fi
    return 0
}

_storage_collect_engine() {
    if ! command -v "$CONTAINER_ENGINE" > /dev/null 2>&1; then
        return 0
    fi
    local root="" alt=""
    if root=$(_nukelab_timeout 10 "$CONTAINER_ENGINE" info --format '{{.DockerRootDir}}' 2> /dev/null < /dev/null); then
        _STORAGE_ENGINE_AVAILABLE=true
    fi
    root=$(_storage_norm "$root")
    if [ -z "$root" ] || [ "$root" = "unavailable" ]; then
        root=""
        if alt=$(_nukelab_timeout 10 "$CONTAINER_ENGINE" info --format '{{.Store.GraphRoot}}' 2> /dev/null < /dev/null); then
            _STORAGE_ENGINE_AVAILABLE=true
            alt=$(_storage_norm "$alt")
            [ "$alt" = "unavailable" ] && alt=""
            root="$alt"
        fi
    fi
    _STORAGE_DATA_ROOT="$root"
    if [ "$_STORAGE_ENGINE_AVAILABLE" != true ]; then
        if _nukelab_timeout 10 "$CONTAINER_ENGINE" info > /dev/null 2>&1 < /dev/null; then
            _STORAGE_ENGINE_AVAILABLE=true
        fi
    fi
    return 0
}

_storage_collect_filesystems() {
    local -a paths=()
    local -A seen=()
    local path
    for path in "$DIR" "/data" "${VOLUME_STORAGE_PATH:-}" "$_STORAGE_DATA_ROOT"; do
        [ -n "$path" ] || continue
        [ -z "${seen[$path]:-}" ] || continue
        seen["$path"]=1
        paths+=("$path")
    done

    for path in "${paths[@]}"; do
        if [ ! -e "$path" ]; then
            _STORAGE_HOST_PATHS+=("$path|0|0|0|0||")
            continue
        fi
        local line="" total="" used="" avail="" cap="" mnt=""
        line=$(df -Pk "$path" 2> /dev/null | awk 'NR==2 {print $2 "|" $3 "|" $4 "|" $5 "|" $6}') || line=""
        if [ -z "$line" ]; then
            _STORAGE_HOST_PATHS+=("$path|1|0|0|0||")
            continue
        fi
        IFS='|' read -r total used avail cap mnt <<< "$line"
        [[ "$total" =~ ^[0-9]+$ ]] || total=0
        [[ "$used" =~ ^[0-9]+$ ]] || used=0
        [[ "$avail" =~ ^[0-9]+$ ]] || avail=0
        [ -n "$mnt" ] || mnt="$path"
        _STORAGE_HOST_PATHS+=("$path|1|$((total * 1024))|$((used * 1024))|$((avail * 1024))|$cap|$mnt")
    done
    return 0
}

_storage_collect_system_df() {
    local out=""
    if out=$(_nukelab_timeout 20 "$CONTAINER_ENGINE" system df --format '{{.Type}}|{{.TotalCount}}|{{.Active}}|{{.Size}}|{{.Reclaimable}}' 2> /dev/null < /dev/null) && [ -n "$out" ]; then
        local type total active size reclaim
        while IFS='|' read -r type total active size reclaim || [[ -n "$type" ]]; do
            [ -n "$type" ] || continue
            [ "${type^^}" = "TYPE" ] && continue
            type=$(_storage_norm "$type")
            total=$(_storage_norm "$total")
            active=$(_storage_norm "$active")
            size=$(_storage_norm "$size")
            reclaim=$(_storage_norm "$reclaim")
            _STORAGE_SYSTEM_DF+=("$type|$total|$active|$size|$reclaim")
        done <<< "$out"
        _STORAGE_SYSTEM_DF_AVAILABLE=true
        return 0
    fi

    # Fallback for engines whose `system df --format` differs: parse the plain
    # table without relying on Docker's reclaimable value for any decision.
    local raw=""
    if raw=$(_nukelab_timeout 20 "$CONTAINER_ENGINE" system df 2> /dev/null < /dev/null) && [ -n "$raw" ]; then
        local line type rest total active size reclaim
        while IFS= read -r line || [[ -n "$line" ]]; do
            type=""
            rest=""
            case "$line" in
                Images[[:space:]]*)
                    type="Images"
                    rest="${line#Images}"
                    ;;
                Containers[[:space:]]*)
                    type="Containers"
                    rest="${line#Containers}"
                    ;;
                "Local Volumes"[[:space:]]*)
                    type="Local Volumes"
                    rest="${line#Local Volumes}"
                    ;;
                "Build Cache"[[:space:]]*)
                    type="Build Cache"
                    rest="${line#Build Cache}"
                    ;;
                *) continue ;;
            esac
            read -r total active size reclaim <<< "$rest"
            _STORAGE_SYSTEM_DF+=("$type|$total|$active|$size|$reclaim")
        done <<< "$raw"
        if [ ${#_STORAGE_SYSTEM_DF[@]} -gt 0 ]; then
            _STORAGE_SYSTEM_DF_AVAILABLE=true
        fi
    fi
    return 0
}

_storage_collect_containers() {
    local ids_out=""
    if ! ids_out=$(_nukelab_timeout 15 "$CONTAINER_ENGINE" ps -aq 2> /dev/null < /dev/null); then
        return 0
    fi
    local -a ids=()
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
        [ -n "$line" ] && ids+=("$line")
    done <<< "$ids_out"
    _STORAGE_CONTAINERS_AVAILABLE=true
    [ ${#ids[@]} -gt 0 ] || return 0

    local fmt='{{.Id}}|{{.Image}}|{{.Name}}|{{.State.Running}}|{{index .Config.Labels "com.docker.compose.project"}}|{{index .Config.Labels "nukelab.managed"}}|{{index .Config.Labels "nukelab.server.id"}}|{{index .Config.Labels "nukelab.job.id"}}|{{index .Config.Labels "nukelab.batch.prep"}}|{{index .Config.Labels "nukelab.launch.id"}}|{{index .Config.Labels "nukelab.recovery.operation"}}|{{index .Config.Labels "nukelab.toolchain.lock"}}|{{index .Config.Labels "nukelab.toolchain.populate"}}|{{index .Config.Labels "nukelab.volume.id"}}|{{range .Mounts}}{{.Name}},{{end}}'
    local out=""
    if ! out=$(_nukelab_timeout 20 "$CONTAINER_ENGINE" inspect --format "$fmt" "${ids[@]}" 2> /dev/null < /dev/null); then
        # One container may have disappeared between ps and inspect; retry
        # individually and keep the ones that still exist.
        out=""
        local id one
        for id in "${ids[@]}"; do
            one=""
            if one=$(_nukelab_timeout 10 "$CONTAINER_ENGINE" inspect --format "$fmt" "$id" 2> /dev/null < /dev/null); then
                out+="$one"$'\n'
            fi
        done
        [ -n "$out" ] || return 0
    fi

    local cid image cname running compose managed server_id job_id batch_prep launch_id
    local recovery toolchain_lock toolchain_populate volume_id mounts_raw
    while IFS='|' read -r cid image cname running compose managed server_id job_id batch_prep launch_id recovery toolchain_lock toolchain_populate volume_id mounts_raw || [[ -n "$cid" ]]; do
        [ -n "$cid" ] || continue
        cid="${cid,,}"
        image=$(_storage_norm "${image,,}")
        cname="${cname#/}"
        cname=$(_storage_norm "$cname")
        running=$(_storage_norm "$running")
        compose=$(_storage_norm "$compose")
        managed=$(_storage_norm "$managed")
        server_id=$(_storage_norm "$server_id")
        job_id=$(_storage_norm "$job_id")
        batch_prep=$(_storage_norm "$batch_prep")
        launch_id=$(_storage_norm "$launch_id")
        recovery=$(_storage_norm "$recovery")
        toolchain_lock=$(_storage_norm "$toolchain_lock")
        toolchain_populate=$(_storage_norm "$toolchain_populate")
        volume_id=$(_storage_norm "$volume_id")
        mounts_raw=$(_storage_norm "$mounts_raw")
        if [ "$running" = "true" ] || [ "$running" = "True" ] || [ "$running" = "1" ]; then
            running=true
        else
            running=false
        fi
        mounts_raw="${mounts_raw%,}"

        _STORAGE_CONTAINER_IDS+=("$cid")
        _STORAGE_CONTAINER_NAME["$cid"]="$cname"
        _STORAGE_CONTAINER_IMAGE["$cid"]="$image"
        _STORAGE_CONTAINER_RUNNING["$cid"]="$running"
        _STORAGE_CONTAINER_COMPOSE["$cid"]="$compose"
        _STORAGE_CONTAINER_MANAGED["$cid"]="$managed"
        _STORAGE_CONTAINER_SERVER_ID["$cid"]="$server_id"
        _STORAGE_CONTAINER_JOB_ID["$cid"]="$job_id"
        _STORAGE_CONTAINER_BATCH_PREP["$cid"]="$batch_prep"
        _STORAGE_CONTAINER_LAUNCH_ID["$cid"]="$launch_id"
        _STORAGE_CONTAINER_RECOVERY["$cid"]="$recovery"
        _STORAGE_CONTAINER_TOOLCHAIN_LOCK["$cid"]="$toolchain_lock"
        _STORAGE_CONTAINER_TOOLCHAIN_POPULATE["$cid"]="$toolchain_populate"
        _STORAGE_CONTAINER_VOLUME_ID["$cid"]="$volume_id"
        _STORAGE_CONTAINER_MOUNTS["$cid"]="$mounts_raw"

        if [ -n "$image" ]; then
            _STORAGE_CONTAINER_IMAGE_IDS["$image"]=1
            if [ "$running" = "true" ]; then
                _STORAGE_RUNNING_IMAGE_IDS["$image"]=1
            fi
        fi
        if [ -n "$mounts_raw" ]; then
            local -a mounts=()
            local mount
            IFS=',' read -ra mounts <<< "$mounts_raw"
            for mount in "${mounts[@]}"; do
                [ -n "$mount" ] || continue
                _STORAGE_VOLUME_USERS["$mount"]+="$cid"$'\n'
            done
        fi
    done <<< "$out"
    return 0
}

_storage_collect_images() {
    local out=""
    local fmt6='{{.ID}}|{{.Repository}}|{{.Tag}}|{{.CreatedSince}}|{{.Size}}|{{.Digest}}'
    local fmt5='{{.ID}}|{{.Repository}}|{{.Tag}}|{{.CreatedSince}}|{{.Size}}'
    local has_digest=true
    if out=$(_nukelab_timeout 30 "$CONTAINER_ENGINE" images -a --no-trunc --format "$fmt6" 2> /dev/null < /dev/null); then
        _STORAGE_IMAGES_AVAILABLE=true
    elif out=$(_nukelab_timeout 30 "$CONTAINER_ENGINE" images -a --no-trunc --format "$fmt5" 2> /dev/null < /dev/null); then
        _STORAGE_IMAGES_AVAILABLE=true
        has_digest=false
    else
        return 0
    fi
    [ -n "$out" ] || return 0

    local id repo tag created size digest
    while IFS='|' read -r id repo tag created size digest || [[ -n "$id" ]]; do
        [ -n "$id" ] || continue
        id="${id,,}"
        if [ -z "${_STORAGE_IMAGE_SEEN[$id]:-}" ]; then
            _STORAGE_IMAGE_SEEN["$id"]=1
            _STORAGE_IMAGE_IDS+=("$id")
            _STORAGE_IMAGE_SIZE["$id"]="${size:-}"
            _STORAGE_IMAGE_CREATED["$id"]="${created:-}"
            _STORAGE_IMAGE_REFS["$id"]=""
            _STORAGE_IMAGE_DIGESTS["$id"]=""
            _STORAGE_IMAGE_UNTAGGED_REPOS["$id"]=""
        fi
        if $has_digest; then
            digest=$(_storage_norm "${digest:-}")
        else
            digest=""
        fi
        repo=$(_storage_norm "${repo:-}")
        tag=$(_storage_norm "${tag:-}")
        if [ -n "$digest" ] && [[ "$digest" == sha256:* ]]; then
            _STORAGE_IMAGE_DIGESTS["$id"]+="$digest"$'\n'
        fi
        if [ -n "$repo" ] && [ "$repo" != "<none>" ]; then
            if [ -n "$tag" ] && [ "$tag" != "<none>" ]; then
                _STORAGE_IMAGE_REFS["$id"]+="${repo}:${tag}|${repo}|${tag}"$'\n'
            else
                _STORAGE_IMAGE_UNTAGGED_REPOS["$id"]+="$repo"$'\n'
            fi
        fi
    done <<< "$out"
    return 0
}

_storage_collect_volumes() {
    local names_out=""
    if ! names_out=$(_nukelab_timeout 15 "$CONTAINER_ENGINE" volume ls -q 2> /dev/null < /dev/null); then
        return 0
    fi
    local -a names=()
    local line
    while IFS= read -r line || [[ -n "$line" ]]; do
        [ -n "$line" ] && names+=("$line")
    done <<< "$names_out"
    _STORAGE_VOLUMES_AVAILABLE=true
    [ ${#names[@]} -gt 0 ] || return 0

    local fmt='{{.Name}}|{{.Driver}}|{{index .Labels "nukelab.managed"}}|{{index .Labels "nukelab.volume.id"}}|{{index .Labels "com.docker.compose.project"}}|{{index .Labels "nukelab.toolchain.immutable"}}|{{index .Labels "nukelab.toolchain.image"}}'
    local out=""
    if ! out=$(_nukelab_timeout 20 "$CONTAINER_ENGINE" volume inspect --format "$fmt" "${names[@]}" 2> /dev/null < /dev/null); then
        out=""
        local name one
        for name in "${names[@]}"; do
            one=""
            if one=$(_nukelab_timeout 10 "$CONTAINER_ENGINE" volume inspect --format "$fmt" "$name" 2> /dev/null < /dev/null); then
                out+="$one"$'\n'
            fi
        done
        [ -n "$out" ] || return 0
    fi

    local vname driver managed volume_id compose toolchain_immutable toolchain_image
    while IFS='|' read -r vname driver managed volume_id compose toolchain_immutable toolchain_image || [[ -n "$vname" ]]; do
        [ -n "$vname" ] || continue
        vname=$(_storage_norm "$vname")
        driver=$(_storage_norm "$driver")
        managed=$(_storage_norm "$managed")
        volume_id=$(_storage_norm "$volume_id")
        compose=$(_storage_norm "$compose")
        toolchain_immutable=$(_storage_norm "$toolchain_immutable")
        toolchain_image=$(_storage_norm "$toolchain_image")
        _STORAGE_VOLUME_NAMES+=("$vname")
        _STORAGE_VOLUME_MANAGED["$vname"]="$managed"
        _STORAGE_VOLUME_LABEL_ID["$vname"]="$volume_id"
        _STORAGE_VOLUME_COMPOSE["$vname"]="$compose"
        _STORAGE_VOLUME_TOOLCHAIN_IMMUTABLE["$vname"]="$toolchain_immutable"
        _STORAGE_VOLUME_TOOLCHAIN_IMAGE["$vname"]="$toolchain_image"
    done <<< "$out"
    return 0
}

_storage_sql_in_list() {
    local first=true value
    for value in "$@"; do
        if $first; then
            first=false
        else
            printf ','
        fi
        printf "'%s'" "$value"
    done
}

_storage_sql_like_clauses() {
    local column="$1" first=true value
    shift
    for value in "$@"; do
        if $first; then
            first=false
        else
            printf ' OR '
        fi
        printf "%s LIKE '%%%s%%'" "$column" "$value"
    done
}

_storage_collect_orphan_refs() {
    _STORAGE_ORPHAN_DB_AVAILABLE=false
    declare -gA _STORAGE_EXISTING_SERVER_IDS=()
    declare -gA _STORAGE_EXISTING_JOB_IDS=()
    declare -gA _STORAGE_EXISTING_LAUNCH_IDS=()
    declare -gA _STORAGE_EXISTING_VOLUME_REF_IDS=()
    declare -gA _STORAGE_EXISTING_VOLUME_REF_NAMES=()

    local -A cand_server=() cand_job=() cand_launch=() cand_volume=() cand_volume_name=()
    local cid value vname
    for cid in "${_STORAGE_CONTAINER_IDS[@]}"; do
        value="${_STORAGE_CONTAINER_SERVER_ID[$cid]:-}"
        if [ -n "$value" ] && _storage_is_uuid "$value"; then
            cand_server["${value,,}"]=1
        fi
        for value in "${_STORAGE_CONTAINER_JOB_ID[$cid]:-}" "${_STORAGE_CONTAINER_BATCH_PREP[$cid]:-}"; do
            if [ -n "$value" ] && _storage_is_uuid "$value"; then
                cand_job["${value,,}"]=1
            fi
        done
        value="${_STORAGE_CONTAINER_LAUNCH_ID[$cid]:-}"
        if [ -n "$value" ] && _storage_is_uuid "$value"; then
            cand_launch["${value,,}"]=1
        fi
        value="${_STORAGE_CONTAINER_VOLUME_ID[$cid]:-}"
        if [ -n "$value" ] && _storage_is_uuid "$value"; then
            cand_volume["${value,,}"]=1
        fi
    done
    for vname in "${_STORAGE_VOLUME_NAMES[@]}"; do
        value="${_STORAGE_VOLUME_LABEL_ID[$vname]:-}"
        if [ -n "$value" ] && _storage_is_uuid "$value"; then
            cand_volume["${value,,}"]=1
        fi
        if [ -n "${_STORAGE_VOLUME_MANAGED[$vname]:-}" ] || [ -n "$value" ]; then
            if _storage_is_volume_name "$vname"; then
                cand_volume_name["$vname"]=1
            fi
        fi
    done

    [ "$_STORAGE_DB_AVAILABLE" = true ] || return 0
    if [ ${#cand_server[@]} -eq 0 ] && [ ${#cand_job[@]} -eq 0 ] \
        && [ ${#cand_launch[@]} -eq 0 ] && [ ${#cand_volume[@]} -eq 0 ]; then
        _STORAGE_ORPHAN_DB_AVAILABLE=true
        return 0
    fi

    local -a parts=()
    local list
    if [ ${#cand_server[@]} -gt 0 ]; then
        list=$(_storage_sql_in_list "${!cand_server[@]}")
        parts+=("SELECT 'server|' || id::text FROM servers WHERE id IN ($list)")
    fi
    if [ ${#cand_job[@]} -gt 0 ]; then
        list=$(_storage_sql_in_list "${!cand_job[@]}")
        parts+=("SELECT 'job|' || id::text FROM batch_jobs WHERE id IN ($list)")
    fi
    if [ ${#cand_launch[@]} -gt 0 ]; then
        list=$(_storage_sql_in_list "${!cand_launch[@]}")
        parts+=("SELECT 'launch|' || id::text FROM server_launch_operations WHERE id IN ($list)")
    fi
    if [ ${#cand_volume[@]} -gt 0 ]; then
        local vlist vlike alike mlike pmlike nlist
        vlist=$(_storage_sql_in_list "${!cand_volume[@]}")
        alike=$(_storage_sql_like_clauses "input_volumes::text" "${!cand_volume[@]}")
        vlike=$(_storage_sql_like_clauses "volume_snapshot::text" "${!cand_volume[@]}")
        mlike=$(_storage_sql_like_clauses "mounts::text" "${!cand_volume[@]}")
        pmlike=$(_storage_sql_like_clauses "previous_mounts::text" "${!cand_volume[@]}")
        parts+=("SELECT 'volume_ref|' || id::text FROM servers WHERE volume_id IN ($vlist)")
        parts+=("SELECT 'volume_ref|' || volume_id::text FROM server_volumes WHERE volume_id IN ($vlist)")
        parts+=("SELECT 'volume_ref|' || id::text FROM batch_jobs WHERE volume_id IN ($vlist) OR $alike OR $vlike")
        parts+=("SELECT 'volume_ref|' || id::text FROM batch_job_groups WHERE volume_id IN ($vlist) OR $alike")
        parts+=("SELECT 'volume_ref|' || volume_id::text FROM volume_operations WHERE volume_id IN ($vlist)")
        parts+=("SELECT 'volume_ref|' || id::text FROM server_launch_operations WHERE $mlike OR $pmlike")
        parts+=("SELECT 'volume_ref|' || source_volume_id::text FROM volume_backups WHERE source_volume_id IN ($vlist)")
        parts+=("SELECT 'volume_ref|' || destination_volume_id::text FROM volume_restores WHERE destination_volume_id IN ($vlist)")
        if [ ${#cand_volume_name[@]} -gt 0 ]; then
            nlist=$(_storage_sql_in_list "${!cand_volume_name[@]}")
            parts+=("SELECT 'volume_ref_name|' || volume_name FROM volume_backups WHERE volume_name IN ($nlist)")
            parts+=("SELECT 'volume_ref_name|' || destination_name FROM volume_restores WHERE destination_name IN ($nlist)")
        fi
    fi

    local sql="" part
    for part in "${parts[@]}"; do
        [ -n "$sql" ] && sql+=$'\nUNION ALL\n'
        sql+="$part"
    done
    local out=""
    if ! out=$(_storage_psql "$sql"); then
        return 0
    fi
    local kind ref
    while IFS='|' read -r kind ref || [[ -n "$kind" ]]; do
        [ -n "$kind" ] || continue
        case "$kind" in
            server) _STORAGE_EXISTING_SERVER_IDS["${ref,,}"]=1 ;;
            job) _STORAGE_EXISTING_JOB_IDS["${ref,,}"]=1 ;;
            launch) _STORAGE_EXISTING_LAUNCH_IDS["${ref,,}"]=1 ;;
            volume_ref) _STORAGE_EXISTING_VOLUME_REF_IDS["${ref,,}"]=1 ;;
            volume_ref_name) _STORAGE_EXISTING_VOLUME_REF_NAMES["$ref"]=1 ;;
        esac
    done <<< "$out"
    _STORAGE_ORPHAN_DB_AVAILABLE=true
    return 0
}

_storage_classify_containers() {
    local cid class protected refs_present invalid any_existing value managed
    for cid in "${_STORAGE_CONTAINER_IDS[@]}"; do
        class=""
        protected=""
        managed="${_STORAGE_CONTAINER_MANAGED[$cid]:-}"
        if [ -n "${_STORAGE_CONTAINER_COMPOSE[$cid]:-}" ]; then
            class="compose_service"
            protected="compose_project"
        elif [ -n "${_STORAGE_CONTAINER_RECOVERY[$cid]:-}" ] \
            || [ -n "${_STORAGE_CONTAINER_TOOLCHAIN_LOCK[$cid]:-}" ] \
            || [ -n "${_STORAGE_CONTAINER_TOOLCHAIN_POPULATE[$cid]:-}" ]; then
            class="protected_helper"
            protected="active_helper_label"
        else
            refs_present=false
            invalid=false
            any_existing=false
            value="${_STORAGE_CONTAINER_SERVER_ID[$cid]:-}"
            if [ -n "$value" ]; then
                refs_present=true
                if _storage_is_uuid "$value"; then
                    if [ -n "${_STORAGE_EXISTING_SERVER_IDS[${value,,}]:-}" ]; then
                        any_existing=true
                    fi
                else
                    invalid=true
                fi
            fi
            for value in "${_STORAGE_CONTAINER_JOB_ID[$cid]:-}" "${_STORAGE_CONTAINER_BATCH_PREP[$cid]:-}"; do
                if [ -n "$value" ]; then
                    refs_present=true
                    if _storage_is_uuid "$value"; then
                        if [ -n "${_STORAGE_EXISTING_JOB_IDS[${value,,}]:-}" ]; then
                            any_existing=true
                        fi
                    else
                        invalid=true
                    fi
                fi
            done
            value="${_STORAGE_CONTAINER_LAUNCH_ID[$cid]:-}"
            if [ -n "$value" ]; then
                refs_present=true
                if _storage_is_uuid "$value"; then
                    if [ -n "${_STORAGE_EXISTING_LAUNCH_IDS[${value,,}]:-}" ]; then
                        any_existing=true
                    fi
                else
                    invalid=true
                fi
            fi
            value="${_STORAGE_CONTAINER_VOLUME_ID[$cid]:-}"
            if [ -n "$value" ] && ! _storage_is_uuid "$value"; then
                invalid=true
            fi

            if $invalid; then
                class="nukelab_managed_unknown"
                protected="unclassified_reference"
            elif $refs_present; then
                if $any_existing; then
                    class="nukelab_managed"
                    protected="live_reference"
                elif [ "$_STORAGE_ORPHAN_DB_AVAILABLE" = true ]; then
                    class="orphan_container"
                    protected=""
                else
                    class="nukelab_managed_unknown"
                    protected="orphan_db_unavailable"
                fi
            elif [ "$managed" = "true" ]; then
                class="nukelab_managed_unknown"
                protected="no_reference_label"
            else
                class="external_container"
                protected=""
            fi
        fi
        _STORAGE_CONTAINER_CLASS["$cid"]="$class"
        _STORAGE_CONTAINER_PROTECTED["$cid"]="$protected"
    done
    return 0
}

_storage_classify_volumes() {
    local vname class protected vid lower_vid
    for vname in "${_STORAGE_VOLUME_NAMES[@]}"; do
        class=""
        protected=""
        vid="${_STORAGE_VOLUME_LABEL_ID[$vname]:-}"
        lower_vid="${vid,,}"
        if [ "${_STORAGE_VOLUME_TOOLCHAIN_IMMUTABLE[$vname]:-}" = "true" ] \
            || [ -n "${_STORAGE_VOLUME_TOOLCHAIN_IMAGE[$vname]:-}" ] \
            || [[ "$vname" == nukelab-toolchain-* ]]; then
            class="toolchain_cache"
            protected="toolchain_cache"
        elif [ -n "${_STORAGE_DB_VOLUME_IDS_BY_NAME[$vname]:-}" ] \
            || { [ -n "$vid" ] && [ -n "${_STORAGE_DB_VOLUME_NAMES_BY_ID[$lower_vid]:-}" ]; }; then
            class="db_user_volume"
            protected="db_user_volume"
        elif [ -n "${_STORAGE_VOLUME_COMPOSE[$vname]:-}" ]; then
            class="shared_compose_volume"
            protected="shared_compose_volume"
        elif [ -n "$vid" ]; then
            if ! _storage_is_uuid "$vid"; then
                class="nukelab_managed_volume"
                protected="unclassified_reference"
            elif [ "$_STORAGE_ORPHAN_DB_AVAILABLE" != true ]; then
                class="nukelab_managed_volume"
                protected="orphan_db_unavailable"
            elif [ -n "${_STORAGE_EXISTING_VOLUME_REF_IDS[$lower_vid]:-}" ] \
                || [ -n "${_STORAGE_EXISTING_VOLUME_REF_NAMES[$vname]:-}" ]; then
                class="recovery_referenced_volume"
                protected="recovery_reference"
            else
                class="orphan_volume"
                protected=""
            fi
        elif [ "${_STORAGE_VOLUME_MANAGED[$vname]:-}" = "true" ]; then
            class="nukelab_managed_volume"
            protected="unclassified_managed_volume"
        else
            class="external_volume"
            protected=""
        fi
        _STORAGE_VOLUME_CLASS["$vname"]="$class"
        _STORAGE_VOLUME_PROTECTED["$vname"]="$protected"
    done
    return 0
}

_storage_repo_is_nukelab_app() {
    case "${1##*/}" in
        nukelab-backend | nukelab-backend-test | nukelab-frontend | nukelab-auth-sidecar | nukelab-volume-helper)
            return 0
            ;;
    esac
    return 1
}

_storage_repo_is_environment_template() {
    local repo="$1" base="${1##*/}"
    case "$base" in
        nukelab-environment-* | nukelab-environments-* | nukelab-workspace* | nukelab-radiation-transport*)
            return 0
            ;;
    esac
    if [[ "$repo" == nukelab/* || "$repo" == nukelab-* ]]; then
        _storage_repo_is_nukelab_app "$repo" && return 1
        return 0
    fi
    return 1
}

_storage_is_release_tag() {
    [[ "${1:-}" =~ ^v?[0-9]+\.[0-9]+\.[0-9]+([._+-][A-Za-z0-9._-]+)?$ ]]
}

_storage_current_version() {
    local version="${NUKELAB_VERSION:-}"
    if [ -z "$version" ]; then
        version=$(_nukelab_version 2> /dev/null || true)
    fi
    printf '%s\n' "${version#v}"
}

_storage_classify_images() {
    local id class protected reason meta_complete=false
    _storage_protection_metadata_complete && meta_complete=true
    local current_version
    current_version=$(_storage_current_version)
    local current_tag="${NUKELAB_IMAGE_TAG:-}"

    for id in "${_STORAGE_IMAGE_IDS[@]}"; do
        class=""
        protected=""
        if [ -n "${_STORAGE_RUNNING_IMAGE_IDS[$id]:-}" ]; then
            class="running"
            protected="running_service"
        else
            local -a refs=() repos=() tags=()
            local ref repo tag
            while IFS='|' read -r ref repo tag || [[ -n "$ref" ]]; do
                [ -n "$ref" ] || continue
                refs+=("$ref")
                repos+=("$repo")
                tags+=("$tag")
            done <<< "${_STORAGE_IMAGE_REFS[$id]:-}"

            local -a digests=() untagged_repos=()
            local digest untagged_repo
            while IFS= read -r digest || [[ -n "$digest" ]]; do
                [ -n "$digest" ] && digests+=("$digest")
            done <<< "${_STORAGE_IMAGE_DIGESTS[$id]:-}"
            while IFS= read -r untagged_repo || [[ -n "$untagged_repo" ]]; do
                [ -n "$untagged_repo" ] && untagged_repos+=("$untagged_repo")
            done <<< "${_STORAGE_IMAGE_UNTAGGED_REPOS[$id]:-}"

            reason=""
            if reason=$(_storage_image_protection_reason "$id"); then
                :
            else
                reason=""
            fi
            local idx
            if [ -z "$reason" ]; then
                for idx in "${!refs[@]}"; do
                    if reason=$(_storage_image_protection_reason "${refs[$idx]}" "${repos[$idx]}"); then
                        break
                    fi
                    reason=""
                done
            fi
            if [ -z "$reason" ]; then
                for idx in "${!repos[@]}"; do
                    for digest in "${digests[@]}"; do
                        if reason=$(_storage_image_protection_reason "${repos[$idx]}@${digest}"); then
                            break 2
                        fi
                        reason=""
                    done
                done
            fi
            if [ -z "$reason" ]; then
                for untagged_repo in "${untagged_repos[@]}"; do
                    if reason=$(_storage_image_protection_reason "$untagged_repo"); then
                        break
                    fi
                    reason=""
                    for digest in "${digests[@]}"; do
                        if reason=$(_storage_image_protection_reason "${untagged_repo}@${digest}"); then
                            break 2
                        fi
                        reason=""
                    done
                done
            fi

            case "$reason" in
                approved_revision | environment_template)
                    class="$reason"
                    protected="$reason"
                    ;;
            esac

            if [ -z "$protected" ]; then
                for repo in "${repos[@]}" "${untagged_repos[@]}"; do
                    [ -n "$repo" ] || continue
                    if _storage_repo_is_environment_template "$repo"; then
                        class="environment_template"
                        protected="environment_template"
                        break
                    fi
                done
            fi

            if [ -z "$protected" ]; then
                local has_app=false is_current=false is_release=false
                local tag_no_v version_no_v
                for idx in "${!refs[@]}"; do
                    repo="${repos[$idx]}"
                    tag="${tags[$idx]}"
                    if _storage_repo_is_nukelab_app "$repo"; then
                        has_app=true
                        tag_no_v="${tag#v}"
                        version_no_v="${current_version#v}"
                        if [ "$tag" = "latest" ] \
                            || { [ -n "$current_tag" ] && [ "$tag" = "$current_tag" ]; } \
                            || { [ -n "$version_no_v" ] && [ "$tag_no_v" = "$version_no_v" ]; } \
                            || { [ -n "${NUKELAB_VERSION:-}" ] && [ "$tag_no_v" = "${NUKELAB_VERSION#v}" ]; }; then
                            is_current=true
                        fi
                        if _storage_is_release_tag "$tag"; then
                            is_release=true
                        fi
                    fi
                done
                if $has_app; then
                    if $is_current; then
                        class="current_release"
                        protected="current_release_image"
                    elif $is_release; then
                        class="rollback"
                        protected="rollback_image"
                    else
                        class="old_tag"
                        if [ -n "${_STORAGE_CONTAINER_IMAGE_IDS[$id]:-}" ]; then
                            protected="container_image"
                        elif [ "$meta_complete" != true ]; then
                            protected="revision_metadata_unavailable"
                        fi
                    fi
                elif [ ${#refs[@]} -eq 0 ]; then
                    if [ ${#untagged_repos[@]} -gt 0 ]; then
                        class="other"
                        if [ -n "${_STORAGE_CONTAINER_IMAGE_IDS[$id]:-}" ]; then
                            protected="container_image"
                        else
                            protected="untagged_image"
                        fi
                    else
                        class="dangling"
                        if [ -n "${_STORAGE_CONTAINER_IMAGE_IDS[$id]:-}" ]; then
                            protected="container_image"
                        elif [ "$meta_complete" != true ]; then
                            protected="revision_metadata_unavailable"
                        fi
                    fi
                else
                    class="other"
                    if [ -n "${_STORAGE_CONTAINER_IMAGE_IDS[$id]:-}" ]; then
                        protected="container_image"
                    fi
                fi
            fi
        fi
        _STORAGE_IMAGE_CLASS["$id"]="$class"
        _STORAGE_IMAGE_PROTECTED["$id"]="$protected"
    done
    return 0
}

# Collect the complete read-only storage inventory into the _STORAGE_* globals.
_nukelab_storage_collect() {
    _storage_reset
    _storage_collect_engine
    _storage_collect_filesystems
    if [ "$_STORAGE_ENGINE_AVAILABLE" = true ]; then
        _storage_load_db_metadata
        _storage_collect_system_df
        _storage_collect_containers
        _storage_collect_images
        _storage_collect_volumes
    fi
    _storage_collect_orphan_refs
    _storage_classify_containers
    _storage_classify_volumes
    _storage_classify_images
}
