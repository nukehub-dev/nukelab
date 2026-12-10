#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Read-only pre-upgrade verification helpers for `nukelabctl doctor`.
# Sourced by scripts/manage.d/doctor.sh after its output and preflight helpers.
#
# This mode never writes SQL, migrates, restarts, pulls, or changes the running
# stack. Candidate Alembic probes run in a temporary networkless container.
# Secret values, payloads, mounts and owner identifiers are never printed.

_DOCTOR_PRE_TOTAL_CHECKS=8
_DOCTOR_PRE_CHECK_INDEX=0
_DOCTOR_PRE_RENDERED_CONFIG=""
_DOCTOR_PRE_BACKEND_IMAGE_REF=""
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

_doctor_pre_ref_is_pinned() {
    local ref="$1" last
    case "$ref" in
        *"@sha256:"*) return 0 ;;
    esac
    last="${ref##*/}"
    [[ "$last" == *:* ]] || return 1
    [ "${last##*:}" != "latest" ]
}

_doctor_pre_inspect_image() {
    local ref="$1" image_id
    image_id=$(_doctor_pre_timeout 15 "$CONTAINER_ENGINE" image inspect "$ref" \
        --format '{{.Id}}' 2> /dev/null < /dev/null) || return 1
    [ -n "$image_id" ] || return 1
    printf '%s\n' "$image_id"
}

_doctor_pre_run_candidate() {
    local ref="$1"
    shift
    _doctor_pre_timeout 30 "$CONTAINER_ENGINE" run --rm --network none "$ref" alembic "$@" 2> /dev/null < /dev/null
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
    local service ref image_id
    local failed=false warned=false
    local -A ids=() refs=()

    for service in "${services[@]}"; do
        if ! ref=$(_doctor_pre_service_image "$service") || [ -z "$ref" ]; then
            _DOCTOR_PRE_IMAGES_STATE="fail"
            _doctor_fail "Effective image reference is unavailable for service: ${service}"
            failed=true
            continue
        fi
        refs["$service"]="$ref"

        if ! _doctor_pre_ref_is_pinned "$ref"; then
            warned=true
            _doctor_warn "Candidate image is not pinned for ${service}: ${ref} (latest or untagged); pin a release tag before cutover"
        fi

        image_id=""
        if image_id=$(_doctor_pre_inspect_image "$ref"); then
            ids["$service"]="$image_id"
        elif _doctor_pre_ref_is_pinned "$ref"; then
            failed=true
            _doctor_fail "Pinned candidate image is missing locally: ${service} (${ref}); pull or build the candidate before downtime"
        else
            warned=true
            _doctor_warn "Unpinned candidate image is not available locally: ${service} (${ref})"
        fi
    done

    local backend_id="${ids[backend]:-}"
    local worker_id="${ids["celery-worker"]:-}"
    local beat_id="${ids["celery-beat"]:-}"
    if [ -n "$backend_id" ] && [ -n "$worker_id" ] && [ -n "$beat_id" ]; then
        if [ "$backend_id" = "$worker_id" ] && [ "$backend_id" = "$beat_id" ]; then
            _doctor_pass "Candidate backend, Celery worker and Beat resolve to one image ID: ${backend_id}"
        else
            failed=true
            _doctor_fail "Candidate backend service images differ: backend=${refs[backend]:-unavailable} celery-worker=${refs["celery-worker"]:-unavailable} celery-beat=${refs["celery-beat"]:-unavailable}; pin one backend image for all three"
        fi
    fi

    _DOCTOR_PRE_BACKEND_IMAGE_REF="${refs[backend]:-}"
    _DOCTOR_PRE_BACKEND_IMAGE_ID="$backend_id"

    if $failed; then
        _DOCTOR_PRE_IMAGES_STATE="fail"
    elif $warned; then
        _DOCTOR_PRE_IMAGES_STATE="warn"
    else
        _DOCTOR_PRE_IMAGES_STATE="pass"
        _doctor_pass "Pinned candidate images are present locally for backend, frontend, celery-worker and celery-beat"
    fi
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

    local backend_ref="$_DOCTOR_PRE_BACKEND_IMAGE_REF"
    if [ -z "$backend_ref" ]; then
        _DOCTOR_PRE_SCHEMA_STATE="unavailable"
        _doctor_fail "Candidate backend image is unavailable; the Alembic head cannot be read"
        return
    fi

    local heads_out
    if ! heads_out=$(_doctor_pre_run_candidate "$backend_ref" heads); then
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

    if _doctor_pre_run_candidate "$backend_ref" show "$current" > /dev/null 2>&1; then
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

_doctor_pre_check_live_work() {
    if [ "$_DOCTOR_DB_STATE" != "reachable" ]; then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not verify a drained stack: $(_doctor_db_unavailable_label)"
        return
    fi

    local queued launches recovery batch_active=0 batch_exists active_servers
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

    if ! batch_exists=$(_doctor_psql "SELECT to_regclass('public.batch_jobs') IS NOT NULL"); then
        _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
        _doctor_fail "Live-work guard could not inspect optional batch-job state"
        return
    fi
    if [ "$batch_exists" = "t" ]; then
        if ! batch_active=$(_doctor_psql "SELECT count(*) FROM batch_jobs WHERE state IN ('queued', 'starting', 'running', 'cancelling')"); then
            _DOCTOR_PRE_LIVE_WORK_STATE="unavailable"
            _doctor_fail "Live-work guard could not count active batch jobs"
            return
        fi
    fi

    local prefix server_count launch_count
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
    local container_count=$((server_count + launch_count))

    queued="${queued:-0}"
    launches="${launches:-0}"
    active_servers="${active_servers:-0}"
    recovery="${recovery:-0}"
    batch_active="${batch_active:-0}"
    if [ "$container_count" -gt 0 ] || [ "$active_servers" -gt 0 ] || [ "$queued" -gt 0 ] || [ "$launches" -gt 0 ] || [ "$batch_active" -gt 0 ] || [ "$recovery" -gt 0 ]; then
        _DOCTOR_PRE_LIVE_WORK_STATE="busy"
        _doctor_fail "Live-work guard found work that must be drained before cutover: containers=${container_count} server_rows=${active_servers} queued_launches=${queued} active_launches=${launches} batch_jobs=${batch_active} recovery_rows=${recovery}"
        return
    fi

    _DOCTOR_PRE_LIVE_WORK_STATE="pass"
    _doctor_pass "Live-work guard is clear: containers=0 server_rows=0 queued_launches=0 active_launches=0 batch_jobs=0 recovery_rows=0"
}

_doctor_pre_check_proxy() {
    local container running_image="" selected_image="" ref="" config_file="${DIR:-.}/infrastructure/traefik/traefik.yml"
    local config_dir="${DIR:-.}/infrastructure/traefik"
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
    if [ -n "$selected_image" ]; then
        _doctor_info "Candidate proxy image: ${selected_image}"
    fi

    if [ ! -f "$config_file" ]; then
        _DOCTOR_PRE_PROXY_STATE="warn"
        _doctor_warn "Static Traefik configuration not found at infrastructure/traefik/traefik.yml; proxy validation skipped"
        return
    fi

    # Validate the candidate proxy image from the effective Compose config, not
    # only the currently running proxy, so a version change is caught before
    # downtime. Fall back to the running image only when the config is silent.
    ref="$selected_image"
    if [ -z "$ref" ]; then
        ref="$running_image"
    fi
    if [ -z "$ref" ]; then
        _DOCTOR_PRE_PROXY_STATE="warn"
        _doctor_warn "Proxy image is not selected in the effective Compose configuration; static configuration validation skipped"
        return
    fi
    if ! _doctor_pre_inspect_image "$ref" > /dev/null 2>&1; then
        _DOCTOR_PRE_PROXY_STATE="warn"
        _doctor_warn "Proxy image is not available locally: ${ref}; static configuration validation skipped"
        return
    fi
    if ! command -v timeout > /dev/null 2>&1; then
        _DOCTOR_PRE_PROXY_STATE="warn"
        _doctor_warn "timeout not found; bounded proxy config validation skipped"
        return
    fi

    local log rc=0
    if ! log=$(mktemp 2> /dev/null); then
        _DOCTOR_PRE_PROXY_STATE="warn"
        _doctor_warn "Proxy config validation skipped: unable to create a temporary log"
        return
    fi

    _doctor_timeout 20 "$CONTAINER_ENGINE" run --rm --network none \
        -v "${config_dir}:/etc/traefik:ro" \
        "$ref" traefik --configFile=/etc/traefik/traefik.yml \
        --providers.docker=false \
        --entryPoints.web.address=:18080 \
        --entryPoints.websecure.address=:18443 \
        --certificatesResolvers.letsencrypt.acme.storage=/tmp/acme.json \
        --log.level=ERROR < /dev/null > "$log" 2>&1 || rc=$?
    rm -f "$log"

    # 124 means the proxy started with the static configuration and was stopped
    # by the bounded timeout, which is the expected success path.
    if [ "$rc" -eq 0 ] || [ "$rc" -eq 124 ]; then
        _DOCTOR_PRE_PROXY_STATE="pass"
        _doctor_pass "Static Traefik configuration is accepted by the candidate proxy image: ${ref}"
    else
        _DOCTOR_PRE_PROXY_STATE="fail"
        _doctor_fail "Static Traefik configuration is rejected by the candidate proxy image: ${ref}; review infrastructure/traefik before cutover"
    fi
}

_doctor_pre_upgrade() {
    step "Pre-upgrade deployment preflight"
    _doctor_info "Read-only mode: no migrations, writes, restarts, pulls, or stack changes"
    _doctor_info "API endpoint: ${DOCTOR_API_BASE_URL:-http://127.0.0.1:8080}  container prefix: ${DOCTOR_CONTAINER_PREFIX:-nukelab}"
    if [ -n "${DOCTOR_EXPECTED_VERSION:-}" ]; then
        _doctor_info "Expected release version: ${DOCTOR_EXPECTED_VERSION}"
    fi

    # Load the schema view used by the schema, maintenance and live-work checks.
    _doctor_load_schema

    _doctor_pre_progress "Container engine and Compose version"
    _doctor_pre_check_engine
    _doctor_pre_progress "Effective Compose configuration rendering"
    _doctor_pre_check_config
    _doctor_pre_progress "Pinned candidate images"
    _doctor_pre_check_images
    _doctor_pre_progress "Rendered per-service production settings"
    _doctor_pre_check_settings
    _doctor_pre_progress "Current schema compatibility and candidate head"
    _doctor_pre_check_schema
    _doctor_pre_progress "Current maintenance state"
    _doctor_pre_check_maintenance
    _doctor_pre_progress "Live-work drain guard"
    _doctor_pre_check_live_work
    _doctor_pre_progress "Proxy image and static configuration"
    _doctor_pre_check_proxy

    echo ""
    _doctor_info "Pre-upgrade probe summary: engine=${_DOCTOR_PRE_ENGINE_STATE} compose=${_DOCTOR_PRE_CONFIG_STATE} images=${_DOCTOR_PRE_IMAGES_STATE} settings=${_DOCTOR_PRE_SETTINGS_STATE} schema=${_DOCTOR_PRE_SCHEMA_STATE} maintenance=${_DOCTOR_PRE_MAINTENANCE_STATE} live_work=${_DOCTOR_PRE_LIVE_WORK_STATE} proxy=${_DOCTOR_PRE_PROXY_STATE}"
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
