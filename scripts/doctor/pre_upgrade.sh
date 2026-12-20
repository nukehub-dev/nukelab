#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Read-only pre-upgrade verification helpers for `nukelabctl doctor`.
# Sourced by scripts/manage.d/doctor.sh after its output and preflight helpers.
#
# This mode never writes SQL, migrates, restarts, pulls, or changes the running
# stack. Candidate identity is resolved from the rendered Compose project and
# the inspected local image IDs. Frontend release identity comes from the
# requested release's OCI version label, with expected-version local tag
# fallback for unlabeled images.
# Alembic probes run against that local ID with an explicit no-pull policy. The
# proxy probe is isolated, read-only and networkless. Secret values, payloads,
# mounts and owner identifiers are never printed.

_DOCTOR_PRE_TOTAL_CHECKS=8
_DOCTOR_PRE_CHECK_INDEX=0
_DOCTOR_PRE_RENDERED_CONFIG=""
_DOCTOR_PRE_EXPECTED_VERSION=""
_DOCTOR_PRE_BACKEND_IMAGE_ID=""
_DOCTOR_PRE_CANDIDATE_HEAD=""

_DOCTOR_PRE_ENGINE_STATE="unknown"
_DOCTOR_PRE_CONFIG_STATE="unknown"
_DOCTOR_PRE_IMAGES_STATE="unknown"
_DOCTOR_PRE_SETTINGS_STATE="unknown"
_DOCTOR_PRE_SCHEMA_STATE="unknown"
_DOCTOR_PRE_MAINTENANCE_STATE="unknown"
_DOCTOR_PRE_LIVE_WORK_STATE="unknown"
_DOCTOR_PRE_PROXY_STATE="unknown"

_doctor_pre_progress() {
    _DOCTOR_PRE_CHECK_INDEX=$((_DOCTOR_PRE_CHECK_INDEX + 1))
    _doctor_info "[${_DOCTOR_PRE_CHECK_INDEX}/${_DOCTOR_PRE_TOTAL_CHECKS}] $*"
}

_doctor_pre_timeout() {
    local desired="$1"
    local seconds
    seconds=$(_doctor_probe_timeout "$desired")
    if [ "$seconds" -le 0 ]; then
        return 124
    fi
    _doctor_timeout "$seconds" "${@:2}"
}

# ─── Effective Compose rendering ───────────────────────────────────────────

_doctor_pre_load_render() {
    if [ -n "$_DOCTOR_PRE_RENDERED_CONFIG" ]; then
        return 0
    fi
    local rendered
    # shellcheck disable=SC2086
    if ! rendered=$(_doctor_pre_timeout 30 $COMPOSE "${COMPOSE_ARGS[@]}" config 2> /dev/null < /dev/null); then
        return 1
    fi
    if [ -z "$rendered" ]; then
        return 1
    fi
    _DOCTOR_PRE_RENDERED_CONFIG="$rendered"
    return 0
}

# Print the rendered service block for one service. Dependencies that Compose
# appends to a service-specific render are ignored, so required keys must come
# from the requested service itself.
_doctor_pre_service_block() {
    local service="$1"
    _doctor_pre_load_render || return 1
    awk -v svc="$service" '
        index($0, "  " svc ":") == 1 { found = 1; next }
        found && /^  [A-Za-z0-9_.-]+:/ { exit }
        found { print }
    ' <<< "$_DOCTOR_PRE_RENDERED_CONFIG"
}

_doctor_pre_service_image() {
    local service="$1" block
    block=$(_doctor_pre_service_block "$service") || return 1
    [ -n "$block" ] || return 1
    awk '
        /^    image:[[:space:]]*/ {
            sub(/^    image:[[:space:]]*/, "")
            print
            exit
        }
    ' <<< "$block"
}

# Print the active Compose configuration files in merge order. COMPOSE_ARGS is
# what the effective rendering actually used; fall back to COMPOSE_OVERLAYS
# only when no -f list is available.
_doctor_pre_config_files() {
    local -a files=()
    local i entry
    if [ ${#COMPOSE_ARGS[@]} -gt 0 ]; then
        for ((i = 0; i < ${#COMPOSE_ARGS[@]}; i++)); do
            entry="${COMPOSE_ARGS[$i]}"
            case "$entry" in
                -f | --file)
                    if [ $((i + 1)) -lt ${#COMPOSE_ARGS[@]} ]; then
                        files+=("${COMPOSE_ARGS[$((i + 1))]}")
                        i=$((i + 1))
                    fi
                    ;;
                --file=*)
                    files+=("${entry#*=}")
                    ;;
            esac
        done
    fi
    if [ ${#files[@]} -eq 0 ] && [ -n "${COMPOSE_OVERLAYS:-}" ]; then
        read -ra files <<< "$COMPOSE_OVERLAYS"
    fi
    if [ ${#files[@]} -eq 0 ] && [ -n "${COMPOSE_FILE:-}" ]; then
        files+=("$COMPOSE_FILE")
    fi
    local -a env_overlays=()
    if [ -n "${COMPOSE_OVERLAYS:-}" ]; then
        read -ra env_overlays <<< "$COMPOSE_OVERLAYS"
        files+=("${env_overlays[@]}")
    fi
    local seen=" " file
    for file in "${files[@]}"; do
        [ -n "$file" ] || continue
        case "$seen" in
            *" ${file} "*) continue ;;
        esac
        if [ ! -f "$file" ] && [ ! -f "${DIR:-.}/${file}" ]; then
            continue
        fi
        seen="${seen}${file} "
        printf '%s\n' "$file"
    done
}

_doctor_pre_config_file_read_path() {
    local file="$1"
    if [ -f "$file" ]; then
        printf '%s\n' "$file"
        return 0
    fi
    case "$file" in
        /*) return 1 ;;
        *) [ -f "${DIR:-.}/${file}" ] && printf '%s\n' "${DIR:-.}/${file}" && return 0 ;;
    esac
    return 1
}

# Read the image declaration for a service from one Compose/overlay file.
# Interpolation is intentionally left unresolved; the rendered config is the
# authority for the effective reference.
_doctor_pre_file_service_image() {
    local file="$1" service="$2"
    local read_path=""
    read_path=$(_doctor_pre_config_file_read_path "$file" 2> /dev/null || true)
    [ -n "$read_path" ] || return 1
    awk -v svc="$service" '
        function trim(value) {
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            if (value ~ /^".*"$/ || value ~ /^\x27.*\x27$/) {
                value = substr(value, 2, length(value) - 2)
            }
            return value
        }
        /^services:[[:space:]]*(#.*)?$/ { in_services = 1; next }
        in_services && /^[^[:space:]#]/ { exit }
        in_services && /^[[:space:]]*#/ { next }
        in_services && /^[[:space:]]*$/ { next }
        in_services {
            match($0, /^[[:space:]]*/)
            ind = RLENGTH
            rest = substr($0, ind + 1)
            if (!service_indent_set) {
                service_indent = ind
                service_indent_set = 1
            }
            if (ind == service_indent && rest ~ /^[A-Za-z0-9_.-]+:/) {
                current = rest
                sub(/:.*/, "", current)
                prop_indent = -1
                next
            }
            if (current == svc) {
                if (ind <= service_indent) {
                    current = ""
                    next
                }
                if (rest ~ /^image:[[:space:]]*/) {
                    if (prop_indent == -1 || ind == prop_indent) {
                        value = rest
                        sub(/^image:[[:space:]]*/, "", value)
                        sub(/[[:space:]]+#.*$/, "", value)
                        value = trim(value)
                        if (value != "") {
                            print value
                            exit
                        }
                    }
                }
                if (prop_indent == -1 && rest != "") {
                    prop_indent = ind
                }
            }
        }
    ' "$read_path"
}

# Print the file/overlay that supplied the effective image for one service:
# the last active Compose file declaring an image for that service.
_doctor_pre_service_image_source() {
    local service="$1" file last=""
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        if [ -n "$(_doctor_pre_file_service_image "$file" "$service" 2> /dev/null)" ]; then
            last="$file"
        fi
    done < <(_doctor_pre_config_files)
    [ -n "$last" ] || return 1
    printf '%s\n' "$last"
}

_doctor_pre_env_has_key() {
    local block="$1" key="$2"
    awk -v key="$key" '
        index($0, "      " key ":") == 1 { found = 1; exit }
        END { exit(found ? 0 : 1) }
    ' <<< "$block"
}

_doctor_pre_env_value() {
    local block="$1" key="$2"
    awk -v key="$key" '
        index($0, "      " key ":") == 1 {
            value = substr($0, length("      " key ":") + 1)
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            if (value ~ /^".*"$/) {
                value = substr(value, 2, length(value) - 2)
            }
            print value
            exit
        }
    ' <<< "$block"
}

# ─── Candidate release identity ────────────────────────────────────────────

# An explicit --expected-version wins; otherwise use the resolved
# NUKELAB_VERSION, then the checkout version helper. A leading "v" is
# normalized away to match the bare-semver image tags CI publishes.
_doctor_pre_expected_version() {
    local version="${DOCTOR_EXPECTED_VERSION:-}"
    if [ -z "$version" ]; then
        version="${NUKELAB_VERSION:-}"
    fi
    if [ -z "$version" ] && declare -F _nukelab_version > /dev/null 2>&1; then
        version="$(_nukelab_version)"
    fi
    printf '%s\n' "${version#v}"
}

_doctor_pre_ref_is_digest() {
    case "$1" in
        *"@sha256:"*)
            return 0
            ;;
        sha256:*)
            [[ "${1#sha256:}" =~ ^[0-9a-f]{64}$ ]] && return 0
            ;;
    esac
    return 1
}

_doctor_pre_ref_is_pinned() {
    local ref="$1" last
    if _doctor_pre_ref_is_digest "$ref"; then
        return 0
    fi
    last="${ref##*/}"
    [[ "$last" == *:* ]] || return 1
    [ "${last##*:}" != "latest" ]
}

# Print the repository portion of a reference (everything before a digest or
# the final tag).
_doctor_pre_ref_repository() {
    local ref="$1" last
    if _doctor_pre_ref_is_digest "$ref"; then
        printf '%s\n' "${ref%%@*}"
        return 0
    fi
    last="${ref##*/}"
    if [[ "$last" == *:* ]]; then
        printf '%s\n' "${ref%:*}"
        return 0
    fi
    printf '%s\n' "$ref"
}

# Resolve a reference to a local image ID. `image inspect` never pulls.
_doctor_pre_inspect_image() {
    local ref="$1" image_id
    image_id=$(_doctor_pre_timeout 15 "$CONTAINER_ENGINE" image inspect "$ref" \
        --format '{{.Id}}' 2> /dev/null < /dev/null) || return 1
    [ -n "$image_id" ] || return 1
    printf '%s\n' "$image_id"
}

# Read the baked release version from the local backend image environment.
_doctor_pre_image_app_version() {
    local image_id="$1" envs
    envs=$(_doctor_pre_timeout 15 "$CONTAINER_ENGINE" image inspect "$image_id" \
        --format '{{range .Config.Env}}{{println .}}{{end}}' 2> /dev/null < /dev/null) || return 1
    awk '
        index($0, "APP_VERSION=") == 1 {
            value = substr($0, length("APP_VERSION=") + 1)
            print value
            exit
        }
    ' <<< "$envs"
}

# Read the OCI release version label from a local image. Docker and Podman
# expose it under Config.Labels; Podman also mirrors Labels at the top level.
# A missing label is not an error; the caller falls back to tag evidence. The
# leading "v" is normalized away so labels match bare-semver expected versions.
_doctor_pre_image_release_label() {
    local image_id="$1" label=""
    label=$(_doctor_pre_timeout 15 "$CONTAINER_ENGINE" image inspect "$image_id" \
        --format '{{index .Config.Labels "org.opencontainers.image.version"}}' 2> /dev/null < /dev/null) || label=""
    if [ -z "$label" ] || [ "$label" = "<no value>" ]; then
        label=$(_doctor_pre_timeout 15 "$CONTAINER_ENGINE" image inspect "$image_id" \
            --format '{{index .Labels "org.opencontainers.image.version"}}' 2> /dev/null < /dev/null) || label=""
    fi
    case "$label" in
        "" | "<no value>") return 1 ;;
    esac
    printf '%s\n' "${label#v}"
}

# Print the local release evidence for a frontend image: `label` when the
# image carries the expected OCI version label, or `tag` when an unlabeled
# image matches the effective repository's expected-version local tag.
_doctor_pre_frontend_release_evidence() {
    local image_id="$1" ref="$2" expected="$3" label repo expected_id
    if label=$(_doctor_pre_image_release_label "$image_id"); then
        [ "$label" = "$expected" ] || return 1
        printf 'label\n'
        return 0
    fi
    repo=$(_doctor_pre_ref_repository "$ref") || return 1
    [ -n "$repo" ] || return 1
    expected_id=$(_doctor_pre_inspect_image "${repo}:${expected}") || return 1
    [ "$expected_id" = "$image_id" ] || return 1
    printf 'tag\n'
}

_doctor_pre_run_candidate() {
    local image_id="$1"
    shift
    # The inspected local image ID cannot be pulled; --pull=never makes the
    # no-pull contract explicit for engines that support the flag.
    _doctor_pre_timeout 30 "$CONTAINER_ENGINE" run --rm --network none --pull=never \
        "$image_id" alembic "$@" 2> /dev/null < /dev/null
}

# ─── Required checks ───────────────────────────────────────────────────────

_doctor_pre_check_engine() {
    if ! command -v "$CONTAINER_ENGINE" > /dev/null 2>&1; then
        _DOCTOR_PRE_ENGINE_STATE="fail"
        _doctor_fail "Container engine not found: ${CONTAINER_ENGINE}"
        return
    fi
    if ! _doctor_pre_timeout 15 "$CONTAINER_ENGINE" info > /dev/null 2>&1 < /dev/null; then
        _DOCTOR_PRE_ENGINE_STATE="fail"
        _doctor_fail "Container engine daemon is not reachable: ${CONTAINER_ENGINE}"
        return
    fi
    _doctor_pass "Container engine reachable: ${CONTAINER_ENGINE}"

    local version=""
    # shellcheck disable=SC2086
    if version=$(_doctor_pre_timeout 15 $COMPOSE version --short 2> /dev/null < /dev/null) && [ -n "$version" ]; then
        version="${version%%$'\n'*}"
    elif version=$(_doctor_pre_timeout 15 $COMPOSE version 2> /dev/null < /dev/null) && [ -n "$version" ]; then
        version="${version%%$'\n'*}"
    elif version=$(_doctor_pre_timeout 15 $COMPOSE --version 2> /dev/null < /dev/null) && [ -n "$version" ]; then
        version="${version%%$'\n'*}"
    else
        version=""
    fi

    if [ -n "$version" ]; then
        _DOCTOR_PRE_ENGINE_STATE="pass"
        _doctor_pass "Compose version: ${version}"
    else
        _DOCTOR_PRE_ENGINE_STATE="warn"
        _doctor_warn "Compose version could not be determined; the effective-config check still runs"
    fi
}

_doctor_pre_check_config() {
    # shellcheck disable=SC2086
    if _doctor_pre_timeout 30 $COMPOSE "${COMPOSE_ARGS[@]}" config --quiet > /dev/null 2>&1 < /dev/null; then
        _DOCTOR_PRE_CONFIG_STATE="pass"
        _doctor_pass "Effective Compose configuration renders with the active env and overlays"
    else
        _DOCTOR_PRE_CONFIG_STATE="fail"
        _doctor_fail "Effective Compose configuration failed to render; run ./nukelabctl check-env and review COMPOSE_OVERLAYS/COMPOSE_FILE before downtime"
    fi
}

_doctor_pre_check_images() {
    local -a services=(backend frontend celery-worker celery-beat)
    local service ref image_id source
    local failed=false
    local -A ids=() refs=() sources=()
    local expected

    _DOCTOR_PRE_BACKEND_IMAGE_ID=""
    _DOCTOR_PRE_EXPECTED_VERSION=""
    expected=$(_doctor_pre_expected_version)
    if [ -z "$expected" ]; then
        _DOCTOR_PRE_IMAGES_STATE="fail"
        _doctor_fail "Requested release version could not be resolved; pass --expected-version or pin NUKELAB_VERSION"
        return
    fi
    _DOCTOR_PRE_EXPECTED_VERSION="$expected"
    _doctor_info "Requested release version: ${expected}"

    for service in "${services[@]}"; do
        if ! ref=$(_doctor_pre_service_image "$service") || [ -z "$ref" ]; then
            _DOCTOR_PRE_IMAGES_STATE="fail"
            _doctor_fail "Effective image reference is unavailable for service: ${service}"
            failed=true
            continue
        fi
        refs["$service"]="$ref"
        source=$(_doctor_pre_service_image_source "$service" || true)
        [ -n "$source" ] || source="unknown"
        sources["$service"]="$source"
        _doctor_info "Service ${service} effective image: ${ref} (source: ${source})"

        if ! _doctor_pre_ref_is_pinned "$ref"; then
            _DOCTOR_PRE_IMAGES_STATE="fail"
            _doctor_fail "Candidate image reference is not pinned for service: ${service}; use a release tag other than latest or a digest; effective_ref=${ref} source=${source}"
            failed=true
            continue
        fi

        if ! image_id=$(_doctor_pre_inspect_image "$ref"); then
            _DOCTOR_PRE_IMAGES_STATE="fail"
            _doctor_fail "Candidate image is missing locally for service: ${service}; pull or build the candidate before downtime; effective_ref=${ref} source=${source}"
            failed=true
            continue
        fi
        ids["$service"]="$image_id"
    done

    local backend_id="${ids[backend]:-}"
    local worker_id="${ids["celery-worker"]:-}"
    local beat_id="${ids["celery-beat"]:-}"
    if [ -n "$backend_id" ] && [ -n "$worker_id" ] && [ -n "$beat_id" ]; then
        if [ "$backend_id" = "$worker_id" ] && [ "$backend_id" = "$beat_id" ]; then
            _DOCTOR_PRE_BACKEND_IMAGE_ID="$backend_id"
            _doctor_pass "Candidate backend, Celery worker and Beat resolve to one image ID: ${backend_id}"
        else
            failed=true
            _doctor_fail "Candidate backend service images differ across backend, celery-worker and celery-beat; pin one backend image for all three"
        fi
    fi

    if [ -n "$backend_id" ]; then
        local app_version=""
        if ! app_version=$(_doctor_pre_image_app_version "$backend_id"); then
            failed=true
            _doctor_fail "Candidate backend image does not report APP_VERSION for service: backend; effective_ref=${refs[backend]:-unknown} source=${sources[backend]:-unknown}"
        elif [ -z "$app_version" ]; then
            failed=true
            _doctor_fail "Candidate backend image has no baked release version for service: backend; expected=${expected}; effective_ref=${refs[backend]:-unknown} source=${sources[backend]:-unknown}"
        elif [ "$app_version" != "$expected" ]; then
            failed=true
            _doctor_fail "Candidate backend image release version does not match the requested release: expected=${expected} observed=${app_version} for service: backend; effective_ref=${refs[backend]:-unknown} source=${sources[backend]:-unknown}"
        else
            _doctor_pass "Candidate backend image baked release version matches the requested release: ${app_version}"
        fi
    elif ! $failed; then
        failed=true
        _doctor_fail "Candidate backend image identity is unavailable for service: backend"
    fi

    local frontend_id="${ids[frontend]:-}"
    if [ -n "$frontend_id" ]; then
        local evidence observed_label="none"
        observed_label=$(_doctor_pre_image_release_label "$frontend_id" 2> /dev/null || printf 'none')
        [ -n "$observed_label" ] || observed_label="none"
        if evidence=$(_doctor_pre_frontend_release_evidence "$frontend_id" "${refs[frontend]:-}" "$expected"); then
            _doctor_pass "Candidate frontend image matches the requested release: ${expected} (verified by local ${evidence})"
        else
            failed=true
            _doctor_fail "Candidate frontend image does not match the requested release: expected=${expected} for service: frontend; observed_label=${observed_label} effective_ref=${refs[frontend]:-unknown} source=${sources[frontend]:-unknown}; provide an image with the matching OCI version label, or an unlabeled image with a matching local release tag"
        fi
    fi

    if $failed; then
        _DOCTOR_PRE_IMAGES_STATE="fail"
        return
    fi
    _DOCTOR_PRE_IMAGES_STATE="pass"
    _doctor_pass "Pinned candidate images are present locally for backend, frontend, celery-worker and celery-beat"
}

_doctor_pre_check_settings() {
    local -a services=(backend celery-worker celery-beat)
    local -a required=(APP_ENV JWT_SECRET SESSION_SECRET USER_AUTH_SECRETS_DIR)
    local -A blocks=()
    local service key value
    local production=false
    local problems=0

    case "${APP_ENV:-}" in
        production) production=true ;;
    esac

    for service in "${services[@]}"; do
        if ! blocks["$service"]=$(_doctor_pre_service_block "$service") || [ -z "${blocks[$service]}" ]; then
            _doctor_fail "Rendered settings are unavailable for service: ${service}"
            problems=$((problems + 1))
            continue
        fi
        value=$(_doctor_pre_env_value "${blocks[$service]}" APP_ENV)
        if [ "$value" = "production" ]; then
            production=true
        fi
    done

    for service in "${services[@]}"; do
        [ -n "${blocks[$service]:-}" ] || continue
        local -a missing=()
        for key in "${required[@]}"; do
            _doctor_pre_env_has_key "${blocks[$service]}" "$key" || missing+=("$key")
        done
        if [ ${#missing[@]} -gt 0 ]; then
            problems=$((problems + 1))
            _doctor_fail "Rendered settings are missing required keys for ${service}: ${missing[*]}"
        fi

        if $production; then
            if _doctor_pre_env_has_key "${blocks[$service]}" APP_ENV; then
                value=$(_doctor_pre_env_value "${blocks[$service]}" APP_ENV)
                if [ "$value" != "production" ]; then
                    problems=$((problems + 1))
                    _doctor_fail "Rendered APP_ENV must be production for ${service} in a production deployment"
                fi
            fi
            if ! _doctor_pre_env_has_key "${blocks[$service]}" DEV_MODE; then
                problems=$((problems + 1))
                _doctor_fail "Rendered settings are missing required key for ${service}: DEV_MODE"
            else
                value=$(_doctor_pre_env_value "${blocks[$service]}" DEV_MODE)
                if [ "$value" != "false" ]; then
                    problems=$((problems + 1))
                    _doctor_fail "Rendered DEV_MODE must be false for ${service} in a production deployment"
                fi
            fi

            local key_name
            for key_name in JWT_SECRET SESSION_SECRET; do
                _doctor_pre_env_has_key "${blocks[$service]}" "$key_name" || continue
                value=$(_doctor_pre_env_value "${blocks[$service]}" "$key_name")
                case "$value" in
                    "" | "change-me" | "dev-jwt-secret" | "dev-jwt-secret-change-in-production-min-32-chars" | "dev-session-secret-change-in-production")
                        problems=$((problems + 1))
                        _doctor_fail "Rendered ${key_name} is empty or uses the development default for ${service}"
                        ;;
                esac
            done
        fi
    done

    if [ "$problems" -gt 0 ]; then
        _DOCTOR_PRE_SETTINGS_STATE="fail"
        return
    fi
    if $production; then
        _DOCTOR_PRE_SETTINGS_STATE="pass"
        _doctor_pass "Rendered settings include required keys for backend, celery-worker and celery-beat, with production APP_ENV and DEV_MODE=false"
    else
        _DOCTOR_PRE_SETTINGS_STATE="pass"
        _doctor_pass "Rendered settings include required keys for backend, celery-worker and celery-beat"
    fi
    _doctor_pre_advise_legacy_worker_overlay
}

_doctor_pre_advise_legacy_worker_overlay() {
    local service block
    for service in backend celery-worker celery-beat; do
        block=$(_doctor_pre_service_block "$service" || true)
        if [ -z "$block" ] || ! _doctor_pre_env_has_key "$block" SESSION_SECRET; then
            return 0
        fi
    done
    local file base read_path
    while IFS= read -r file; do
        [ -n "$file" ] || continue
        base="$(basename "$file")"
        read_path=$(_doctor_pre_config_file_read_path "$file" 2> /dev/null || true)
        case "$base" in
            *worker-session*) ;;
            *worker*)
                [ -n "$read_path" ] || continue
                grep -q 'SESSION_SECRET' "$read_path" 2> /dev/null || continue
                ;;
            *) continue ;;
        esac
        _doctor_warn "Legacy worker-session overlay detected: ${file}; release Compose already supplies SESSION_SECRET to backend, celery-worker and celery-beat; remove it manually after worker heartbeat and Beat verification"
    done < <(_doctor_pre_config_files)
}

_doctor_pre_current_revision() {
    local table_exists revisions revision current=""
    if ! table_exists=$(_doctor_psql "SELECT to_regclass('public.alembic_version') IS NOT NULL"); then
        return 1
    fi
    if [ "$table_exists" != "t" ]; then
        return 2
    fi
    if ! revisions=$(_doctor_psql "SELECT version_num FROM alembic_version"); then
        return 1
    fi
    while IFS= read -r revision; do
        revision="${revision//[[:space:]]/}"
        [ -n "$revision" ] || continue
        if [ -n "$current" ]; then
            return 3
        fi
        current="$revision"
    done <<< "$revisions"
    [ -n "$current" ] || return 2
    printf '%s\n' "$current"
}

_doctor_pre_check_schema() {
    local current
    _doctor_load_schema
    if [ "$_DOCTOR_DB_STATE" != "reachable" ]; then
        _DOCTOR_PRE_SCHEMA_STATE="unavailable"
        _doctor_fail "Current schema revision could not be read: $(_doctor_db_unavailable_label)"
        return
    fi

    local current_rc=0
    current=$(_doctor_pre_current_revision) || current_rc=$?
    if [ "$current_rc" -eq 3 ]; then
        _DOCTOR_PRE_SCHEMA_STATE="multiple"
        _doctor_fail "alembic_version contains multiple revisions; resolve migration branches before cutover"
        return
    elif [ "$current_rc" -eq 2 ]; then
        _DOCTOR_PRE_SCHEMA_STATE="missing"
        _doctor_fail "alembic_version is missing or empty; run ./nukelabctl db-migrate after taking a snapshot"
        return
    elif [ "$current_rc" -ne 0 ] || [ -z "$current" ]; then
        _DOCTOR_PRE_SCHEMA_STATE="unavailable"
        _doctor_fail "Current schema revision could not be read; the read-only alembic_version probe failed"
        return
    fi

    local backend_image_id="$_DOCTOR_PRE_BACKEND_IMAGE_ID"
    if [ -z "$backend_image_id" ]; then
        _DOCTOR_PRE_SCHEMA_STATE="unavailable"
        _doctor_fail "Candidate backend image is unavailable; the Alembic head cannot be read"
        return
    fi

    local heads_out
    if ! heads_out=$(_doctor_pre_run_candidate "$backend_image_id" heads); then
        _DOCTOR_PRE_SCHEMA_STATE="unavailable"
        _doctor_fail "Candidate backend image could not report an Alembic head; current=${current} observed=unavailable"
        return
    fi

    local -a head_revisions=()
    local line revision
    while IFS= read -r line; do
        case "$line" in
            *"(head)"*)
                revision="${line%%[[:space:]]*}"
                [ -n "$revision" ] && head_revisions+=("$revision")
                ;;
        esac
    done <<< "$heads_out"

    if [ ${#head_revisions[@]} -eq 0 ]; then
        _DOCTOR_PRE_SCHEMA_STATE="unavailable"
        _doctor_fail "Candidate backend image did not report an Alembic head; current=${current}"
        return
    fi
    if [ ${#head_revisions[@]} -gt 1 ]; then
        _DOCTOR_PRE_SCHEMA_STATE="multiple"
        _doctor_fail "Candidate backend image reports multiple Alembic heads (${head_revisions[*]}); expected one head"
        return
    fi

    _DOCTOR_PRE_CANDIDATE_HEAD="${head_revisions[0]}"
    if [ "$current" = "$_DOCTOR_PRE_CANDIDATE_HEAD" ]; then
        _DOCTOR_PRE_SCHEMA_STATE="pass"
        _doctor_pass "Current schema revision is known to the candidate backend image: current=${current} candidate_head=${_DOCTOR_PRE_CANDIDATE_HEAD}"
        return
    fi

    if _doctor_pre_run_candidate "$backend_image_id" show "$current" > /dev/null 2>&1; then
        _DOCTOR_PRE_SCHEMA_STATE="pass"
        _doctor_pass "Current schema revision is known to the candidate backend image: current=${current} candidate_head=${_DOCTOR_PRE_CANDIDATE_HEAD} (migration required)"
    else
        _DOCTOR_PRE_SCHEMA_STATE="fail"
        _doctor_fail "Current schema revision is unknown to the candidate backend image (newer or divergent): current=${current} candidate_head=${_DOCTOR_PRE_CANDIDATE_HEAD}; restore the matching snapshot before cutover"
    fi
}

_doctor_pre_check_maintenance() {
    if [ "$_DOCTOR_DB_STATE" != "reachable" ]; then
        _DOCTOR_PRE_MAINTENANCE_STATE="unavailable"
        _doctor_warn "Maintenance state is unavailable: $(_doctor_db_unavailable_label)"
        return
    fi

    local table_exists value
    if ! table_exists=$(_doctor_psql "SELECT to_regclass('public.system_settings') IS NOT NULL"); then
        _DOCTOR_PRE_MAINTENANCE_STATE="unavailable"
        _doctor_warn "Maintenance state is unavailable: the read-only system_settings probe failed"
        return
    fi
    if [ "$table_exists" != "t" ]; then
        _DOCTOR_PRE_MAINTENANCE_STATE="unavailable"
        _doctor_warn "Maintenance state is unavailable: the system_settings table is missing"
        return
    fi

    if ! value=$(_doctor_psql "SELECT value FROM system_settings WHERE key = 'maintenance_mode' LIMIT 1"); then
        _DOCTOR_PRE_MAINTENANCE_STATE="unavailable"
        _doctor_warn "Maintenance state is unavailable: the read-only maintenance_mode query failed"
        return
    fi

    if [ "${value,,}" = "true" ]; then
        _DOCTOR_PRE_MAINTENANCE_STATE="enabled"
        _doctor_warn "Maintenance mode is enabled in system_settings; disable it before accepting traffic after cutover"
    else
        _DOCTOR_PRE_MAINTENANCE_STATE="disabled"
        _doctor_pass "Maintenance mode is disabled in system_settings"
    fi
}

_doctor_pre_container_count() {
    local pattern="$1" output
    output=$(_doctor_pre_timeout 15 "$CONTAINER_ENGINE" ps --filter "name=^${pattern}" \
        --format '{{.Names}}' 2> /dev/null < /dev/null) || return 1
    awk 'NF { count++ } END { print count + 0 }' <<< "$output"
}

# The guard mirrors the application's active/protected states. The queries are
# read-only and repeatable after admission closes. Any unavailable observation
# fails closed; no protected row is ever modified or deleted.
_doctor_pre_check_live_work() {
    if [ "$_DOCTOR_DB_STATE" != "reachable" ]; then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not verify a drained stack: $(_doctor_db_unavailable_label)"
        return
    fi

    local queued launches recovery batch_active=0 batch_exists
    local active_servers backup_active restore_active volume_guards
    if ! queued=$(_doctor_psql "SELECT count(*) FROM server_queue WHERE status IN ('pending', 'scheduled', 'starting')"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count queued launches"
        return
    fi
    if ! launches=$(_doctor_psql "SELECT count(*) FROM server_launch_operations WHERE state IN ('prepared', 'executing')"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count active launch operations"
        return
    fi
    if ! active_servers=$(_doctor_psql "SELECT count(*) FROM servers WHERE status IN ('starting', 'running', 'stopping')"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count active server rows"
        return
    fi
    if ! recovery=$(_doctor_psql "
SELECT
    (SELECT count(*) FROM server_launch_operations WHERE state = 'uncertain')
    + (SELECT count(*) FROM volume_backups WHERE status = 'recovery_required')
    + (SELECT count(*) FROM volume_restores WHERE status = 'recovery_required')"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count unresolved recovery rows"
        return
    fi
    if ! backup_active=$(_doctor_psql "SELECT count(*) FROM volume_backups WHERE status IN ('pending', 'in_progress', 'recovery_required')"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count active volume backups"
        return
    fi
    if ! restore_active=$(_doctor_psql "SELECT count(*) FROM volume_restores WHERE status IN ('pending', 'in_progress', 'recovery_required')"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count active volume restores"
        return
    fi
    if ! volume_guards=$(_doctor_psql "SELECT count(*) FROM volume_operations WHERE state IN ('reserved', 'running', 'recovery_required')"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count active volume operation guards"
        return
    fi

    if ! batch_exists=$(_doctor_psql "SELECT to_regclass('public.batch_jobs') IS NOT NULL"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not inspect optional batch-job state"
        return
    fi
    if [ "$batch_exists" = "t" ]; then
        if ! batch_active=$(_doctor_psql "SELECT count(*) FROM batch_jobs WHERE state IN ('queued', 'starting', 'running', 'cancelling', 'recovery_required')"); then
            _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
            _doctor_fail "Live-work guard could not count active batch jobs"
            return
        fi
    fi

    local prefix server_count launch_count job_count recovery_count
    prefix="${DOCTOR_CONTAINER_PREFIX:-nukelab}"
    if ! server_count=$(_doctor_pre_container_count "${prefix}-server-"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count active server containers"
        return
    fi
    if ! launch_count=$(_doctor_pre_container_count "${prefix}-launch-"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count reserved launch containers"
        return
    fi
    if ! job_count=$(_doctor_pre_container_count "${prefix}-job-"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count active batch-job containers"
        return
    fi
    if ! recovery_count=$(_doctor_pre_container_count "${prefix}-recovery-"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not count active volume recovery containers"
        return
    fi
    local container_count=$((server_count + launch_count + job_count + recovery_count))

    queued="${queued:-0}"
    launches="${launches:-0}"
    active_servers="${active_servers:-0}"
    recovery="${recovery:-0}"
    batch_active="${batch_active:-0}"
    backup_active="${backup_active:-0}"
    restore_active="${restore_active:-0}"
    volume_guards="${volume_guards:-0}"
    if [ "$container_count" -gt 0 ] || [ "$active_servers" -gt 0 ] || [ "$queued" -gt 0 ] || [ "$launches" -gt 0 ] || [ "$batch_active" -gt 0 ] || [ "$recovery" -gt 0 ] || [ "$backup_active" -gt 0 ] || [ "$restore_active" -gt 0 ] || [ "$volume_guards" -gt 0 ]; then
        _DOCTOR_PRE_LIVE_WORK_STATE="busy"
        _doctor_fail "Live-work guard found work that must be drained before cutover: containers=${container_count} server_rows=${active_servers} queued_launches=${queued} active_launches=${launches} batch_jobs=${batch_active} recovery_rows=${recovery} volume_backups=${backup_active} volume_restores=${restore_active} volume_guards=${volume_guards}"
        return
    fi

    _DOCTOR_PRE_LIVE_WORK_STATE="pass"
    _doctor_pass "Live-work guard is clear: containers=0 server_rows=0 queued_launches=0 active_launches=0 batch_jobs=0 recovery_rows=0 volume_backups=0 volume_restores=0 volume_guards=0"
}

# ─── Effective proxy configuration ─────────────────────────────────────────

# Print the rendered bind mounts for one service as type|source|target.
_doctor_pre_service_mounts() {
    local service="$1"
    _doctor_pre_service_block "$service" | awk '
        function flush() {
            if (type != "" && source != "" && target != "") {
                print type "|" source "|" target
            }
            type = ""
            source = ""
            target = ""
        }
        /^    volumes:[[:space:]]*$/ { in_volumes = 1; next }
        in_volumes && /^    [A-Za-z0-9_.-]+:/ { flush(); exit }
        in_volumes && /^      - / {
            flush()
            line = $0
            sub(/^      - /, "", line)
            if (line ~ /^type:/) {
                sub(/^type:[[:space:]]*/, "", line)
                type = line
            } else if (line != "") {
                count = split(line, parts, ":")
                if (count >= 2 && parts[1] != "" && parts[2] != "") {
                    type = "bind"
                    source = parts[1]
                    target = parts[2]
                }
            }
            next
        }
        in_volumes && /^        / {
            line = $0
            sub(/^        /, "", line)
            key = line
            sub(/:.*/, "", key)
            value = line
            sub(/^[^:]*:[[:space:]]*/, "", value)
            sub(/[[:space:]]+$/, "", value)
            if (key == "type") {
                type = value
            } else if (key == "source") {
                source = value
            } else if (key == "target") {
                target = value
            }
        }
        END { flush() }
    '
}

# Resolve a container path to the host source of its bind mount. Supports an
# exact file bind and a parent-directory bind (a file under that directory).
_doctor_pre_resolve_mount() {
    local service="$1" container_path="$2"
    local mounts kind source target best_source="" best_target=""
    mounts=$(_doctor_pre_service_mounts "$service") || return 1
    [ -n "$mounts" ] || return 1
    while IFS='|' read -r kind source target; do
        [ "$kind" = "bind" ] || continue
        [ -n "$source" ] && [ -n "$target" ] || continue
        if [ "$target" = "$container_path" ]; then
            printf '%s\n' "$source"
            return 0
        fi
        case "$container_path" in
            "$target"/*)
                if [ ${#target} -gt ${#best_target} ]; then
                    best_source="$source"
                    best_target="$target"
                fi
                ;;
        esac
    done <<< "$mounts"
    if [ -n "$best_target" ]; then
        printf '%s/%s\n' "${best_source%/}" "${container_path#"$best_target"/}"
        return 0
    fi
    return 1
}

# Print the command tokens rendered for one service.
_doctor_pre_service_command() {
    local service="$1"
    _doctor_pre_service_block "$service" | awk '
        function emit(line) {
            sub(/^[[:space:]]*-[[:space:]]*/, "", line)
            sub(/^[[:space:]]+/, "", line)
            sub(/[[:space:]]+$/, "", line)
            if (line != "") print line
        }
        /^    command:/ {
            if (in_command) exit
            in_command = 1
            line = $0
            sub(/^    command:[[:space:]]*/, "", line)
            if (line != "") emit(line)
            next
        }
        in_command && /^    [A-Za-z0-9_.-]+:/ { exit }
        in_command { emit($0) }
    '
}

_doctor_pre_traefik_config_path() {
    local service="$1" line token
    local -a tokens=() parts=()
    while IFS= read -r line; do
        [ -n "$line" ] || continue
        read -r -a parts <<< "$line"
        tokens+=("${parts[@]}")
    done < <(_doctor_pre_service_command "$service")
    local i
    for ((i = 0; i < ${#tokens[@]}; i++)); do
        token="${tokens[$i]}"
        token="${token%\"}"
        token="${token#\"}"
        case "$token" in
            --configFile=* | --configfile=*)
                token="${token#*=}"
                token="${token%\"}"
                token="${token#\"}"
                [ -n "$token" ] && printf '%s\n' "$token" && return 0
                ;;
            --configFile | --configfile)
                token="${tokens[$((i + 1))]:-}"
                token="${token%\"}"
                token="${token#\"}"
                [ -n "$token" ] && printf '%s\n' "$token" && return 0
                ;;
        esac
    done
    return 1
}

# Read providers.file.directory or providers.file.filename from the static
# Traefik configuration. Handles block and inline YAML maps.
_doctor_pre_file_provider_path() {
    local static_file="$1" key="$2"
    awk -v want="$key" '
        function trim(value) {
            sub(/^[[:space:]]+/, "", value)
            sub(/[[:space:]]+$/, "", value)
            if (value ~ /^".*"$/ || value ~ /^\x27.*\x27$/) {
                value = substr(value, 2, length(value) - 2)
            }
            return value
        }
        function inline_value(line, wanted,    value, parts, count, i, pair, key_name) {
            value = line
            sub(/^[^{]*\{/, "", value)
            sub(/\}.*$/, "", value)
            count = split(value, parts, ",")
            for (i = 1; i <= count; i++) {
                pair = parts[i]
                key_name = pair
                sub(/:.*/, "", key_name)
                key_name = trim(key_name)
                if (key_name == wanted) {
                    return trim(substr(pair, index(pair, ":") + 1))
                }
            }
            return ""
        }
        /^[[:space:]]*#/ { next }
        /^[[:space:]]*$/ { next }
        {
            match($0, /^[[:space:]]*/)
            indent = RLENGTH
            line = $0
            sub(/^[[:space:]]*/, "", line)
            if (line ~ /^providers:[[:space:]]*$/) {
                in_providers = 1
                providers_indent = indent
                in_file = 0
                next
            }
            if (in_providers && indent <= providers_indent) {
                in_providers = 0
                in_file = 0
            }
            if (!in_providers) next
            if (line ~ /^file:[[:space:]]*\{/) {
                value = inline_value(line, want)
                if (value != "") {
                    print value
                    exit
                }
                next
            }
            if (line ~ /^file:[[:space:]]*$/) {
                in_file = 1
                file_indent = indent
                next
            }
            if (in_file) {
                if (indent <= file_indent) {
                    in_file = 0
                    next
                }
                if (line ~ "^" want ":[[:space:]]*") {
                    value = line
                    sub("^" want ":[[:space:]]*", "", value)
                    print trim(value)
                    exit
                }
            }
        }
    ' "$static_file"
}

# Probe one host-resolved configuration input with the exact selected local
# proxy image. The probe has no network, no published ports, no daemon socket,
# no live certificate storage and read-only configuration mounts.
_doctor_pre_probe_proxy() {
    local image_id="$1" static_container="$2" static_host="$3"
    local dynamic_container="${4:-}" dynamic_host="${5:-}"
    local log rc=0
    local -a cmd=("$CONTAINER_ENGINE" run --rm --network none --read-only --tmpfs /tmp --tmpfs /letsencrypt --pull=never)

    cmd+=(-v "${static_host}:${static_container}:ro")
    if [ -n "$dynamic_container" ]; then
        cmd+=(-v "${dynamic_host}:${dynamic_container}:ro")
    fi
    cmd+=(
        "$image_id" traefik
        "--configFile=${static_container}"
        --providers.docker=false
        --entrypoints.web.address=:18080
        --entrypoints.websecure.address=:18443
        --certificatesresolvers.letsencrypt.acme.storage=/tmp/acme.json
        --log.level=ERROR
    )

    if ! log=$(mktemp 2> /dev/null); then
        return 1
    fi
    _doctor_timeout 20 "${cmd[@]}" < /dev/null > "$log" 2>&1 || rc=$?
    local output=""
    if [ -r "$log" ]; then
        output=$(< "$log")
    fi
    rm -f "$log"

    # 124 means the proxy started with the rendered configuration and was
    # stopped by the bounded timeout. A static parse rejection exits nonzero.
    # The file provider logs these markers when the dynamic configuration
    # cannot be collected or parsed while the process keeps running.
    if [ "$rc" -eq 0 ] || [ "$rc" -eq 124 ]; then
        case "$output" in
            *"collecting file configs:"* | *"Error while building configuration"* | *"error while parsing configuration"*) return 1 ;;
        esac
        return 0
    fi
    return 1
}

_doctor_pre_check_proxy() {
    local container running_image="" selected_image="" image_id=""
    local static_container="/etc/traefik/traefik.yml"
    local static_host="" dynamic_kind="" dynamic_container="" dynamic_host=""
    local command_path="" value=""

    container="$(_doctor_container_name traefik)"
    if _doctor_container_running "$container"; then
        if running_image=$(_doctor_pre_timeout 10 "$CONTAINER_ENGINE" inspect "$container" \
            --format '{{.Config.Image}}' 2> /dev/null < /dev/null) && [ -n "$running_image" ]; then
            _doctor_info "Running proxy image: ${running_image}"
        else
            _doctor_warn "Running proxy image could not be read from ${container}"
        fi
    else
        _doctor_warn "Proxy container is not running; the running proxy image was not reported"
    fi

    selected_image=$(_doctor_pre_service_image traefik) || selected_image=""
    if [ -z "$selected_image" ]; then
        _DOCTOR_PRE_PROXY_STATE="fail"
        _doctor_fail "Effective proxy image reference is unavailable for service: traefik"
        return
    fi
    _doctor_info "Candidate proxy image: ${selected_image}"

    if ! image_id=$(_doctor_pre_inspect_image "$selected_image"); then
        _DOCTOR_PRE_PROXY_STATE="fail"
        _doctor_fail "Candidate proxy image is missing locally for service: traefik; pull the selected proxy image before downtime"
        return
    fi

    command_path=$(_doctor_pre_traefik_config_path traefik) || command_path=""
    if [ -n "$command_path" ]; then
        static_container="$command_path"
    fi

    if ! static_host=$(_doctor_pre_resolve_mount traefik "$static_container"); then
        _DOCTOR_PRE_PROXY_STATE="fail"
        _doctor_fail "Effective proxy static configuration mount could not be resolved for service: traefik"
        return
    fi
    case "$static_host" in
        /*) ;;
        *) static_host="${DIR:-.}/${static_host}" ;;
    esac
    if [ ! -f "$static_host" ] || [ ! -r "$static_host" ]; then
        _DOCTOR_PRE_PROXY_STATE="fail"
        _doctor_fail "Effective proxy static configuration is missing or unreadable for service: traefik"
        return
    fi

    if value=$(_doctor_pre_file_provider_path "$static_host" filename) && [ -n "$value" ]; then
        dynamic_kind="filename"
        dynamic_container="$value"
    elif value=$(_doctor_pre_file_provider_path "$static_host" directory) && [ -n "$value" ]; then
        dynamic_kind="directory"
        dynamic_container="$value"
    fi

    if [ -n "$dynamic_container" ]; then
        if ! dynamic_host=$(_doctor_pre_resolve_mount traefik "$dynamic_container"); then
            _DOCTOR_PRE_PROXY_STATE="fail"
            _doctor_fail "Effective proxy dynamic configuration mount could not be resolved for service: traefik"
            return
        fi
        case "$dynamic_host" in
            /*) ;;
            *) dynamic_host="${DIR:-.}/${dynamic_host}" ;;
        esac
        if [ "$dynamic_kind" = "directory" ]; then
            if [ ! -d "$dynamic_host" ] || [ ! -r "$dynamic_host" ] || [ ! -x "$dynamic_host" ]; then
                _DOCTOR_PRE_PROXY_STATE="fail"
                _doctor_fail "Effective proxy dynamic configuration directory is missing or unreadable for service: traefik"
                return
            fi
        elif [ ! -f "$dynamic_host" ] || [ ! -r "$dynamic_host" ]; then
            _DOCTOR_PRE_PROXY_STATE="fail"
            _doctor_fail "Effective proxy dynamic configuration file is missing or unreadable for service: traefik"
            return
        fi
    fi

    if ! command -v timeout > /dev/null 2>&1; then
        _DOCTOR_PRE_PROXY_STATE="fail"
        _doctor_fail "Effective Traefik configuration is required to be validated, but timeout is unavailable for a bounded probe"
        return
    fi

    if _doctor_pre_probe_proxy "$image_id" "$static_container" "$static_host" \
        "$dynamic_container" "$dynamic_host"; then
        _DOCTOR_PRE_PROXY_STATE="pass"
        _doctor_pass "Effective Traefik configuration is accepted by the selected local proxy image"
    else
        _DOCTOR_PRE_PROXY_STATE="fail"
        _doctor_fail "Effective Traefik configuration is rejected by the selected local proxy image for service: traefik; review the site overlay and static/dynamic configuration before cutover"
    fi
}

_doctor_pre_upgrade() {
    step "Pre-upgrade deployment preflight"
    _DOCTOR_PRE_BACKEND_IMAGE_ID=""
    _DOCTOR_PRE_CANDIDATE_HEAD=""
    _DOCTOR_PRE_EXPECTED_VERSION=""
    _doctor_info "Read-only mode: no migrations, writes, restarts, pulls, or stack changes"
    _doctor_info "API endpoint: ${DOCTOR_API_BASE_URL:-http://127.0.0.1:8080}  container prefix: ${DOCTOR_CONTAINER_PREFIX:-nukelab}"

    # Load the schema view used by the schema, maintenance and live-work checks.
    _doctor_load_schema

    _doctor_pre_progress "Container engine and Compose version"
    _doctor_pre_check_engine
    _doctor_pre_progress "Effective Compose configuration rendering"
    _doctor_pre_check_config
    _doctor_pre_progress "Candidate release identity and local images"
    _doctor_pre_check_images
    _doctor_pre_progress "Rendered per-service production settings"
    _doctor_pre_check_settings
    _doctor_pre_progress "Current schema compatibility and candidate head"
    _doctor_pre_check_schema
    _doctor_pre_progress "Current maintenance state"
    _doctor_pre_check_maintenance
    _doctor_pre_progress "Live-work drain guard"
    _doctor_pre_check_live_work
    _doctor_pre_progress "Effective proxy configuration"
    _doctor_pre_check_proxy

    echo ""
    _doctor_info "Pre-upgrade probe summary: engine=${_DOCTOR_PRE_ENGINE_STATE} compose=${_DOCTOR_PRE_CONFIG_STATE} images=${_DOCTOR_PRE_IMAGES_STATE} settings=${_DOCTOR_PRE_SETTINGS_STATE} schema=${_DOCTOR_PRE_SCHEMA_STATE} maintenance=${_DOCTOR_PRE_MAINTENANCE_STATE} live_work=${_DOCTOR_PRE_LIVE_WORK_STATE} proxy=${_DOCTOR_PRE_PROXY_STATE}"
    if [ -n "$_DOCTOR_PRE_EXPECTED_VERSION" ]; then
        _doctor_info "Requested release version: ${_DOCTOR_PRE_EXPECTED_VERSION}"
    fi
    if [ -n "$_DOCTOR_PRE_CANDIDATE_HEAD" ]; then
        _doctor_info "Candidate Alembic head: ${_DOCTOR_PRE_CANDIDATE_HEAD}"
    fi

    if [ "$_DOCTOR_FAIL" -gt 0 ]; then
        die "Pre-upgrade preflight failed: ${_DOCTOR_FAIL} required check(s) failed, ${_DOCTOR_WARN} warning(s); fix the failures above before downtime"
    fi
    if [ "$_DOCTOR_WARN" -gt 0 ]; then
        warn "Pre-upgrade preflight passed with ${_DOCTOR_WARN} warning(s); review above"
    else
        ok "Pre-upgrade preflight passed"
    fi
}
