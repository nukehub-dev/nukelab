#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Default values for clean options.
CLEAN_YES=false
CLEAN_DRY_RUN=false
CLEAN_SCOPES=()
CLEAN_SCOPE_SPECIFIED=false

_CLEAN_PLAN_BUILD_CACHE=false
_CLEAN_PLAN_STOPPED_CONTAINERS=()
_CLEAN_PLAN_DANGLING_IMAGES=()
_CLEAN_PLAN_OLD_TAGS=()
_CLEAN_PLAN_ORPHAN_CONTAINERS=()
_CLEAN_PLAN_ORPHAN_VOLUMES=()

_clean_add_scope() {
    local scope="$1" existing
    for existing in "${CLEAN_SCOPES[@]}"; do
        [ "$existing" = "$scope" ] && return 0
    done
    CLEAN_SCOPES+=("$scope")
}

_clean_parse_scope_value() {
    local raw="$1" scope
    local -a parts=()
    IFS=',' read -ra parts <<< "$raw"
    [ ${#parts[@]} -gt 0 ] || die "Missing value for clean --scope"
    for scope in "${parts[@]}"; do
        case "$scope" in
            stopped-containers | stopped)
                _clean_add_scope "stopped-containers"
                ;;
            build-cache)
                _clean_add_scope "build-cache"
                ;;
            dangling-images | dangling)
                _clean_add_scope "dangling-images"
                ;;
            old-tags)
                _clean_add_scope "old-tags"
                ;;
            orphans | orphan)
                _clean_add_scope "orphans"
                ;;
            all)
                _clean_add_scope "stopped-containers"
                _clean_add_scope "build-cache"
                _clean_add_scope "dangling-images"
                _clean_add_scope "old-tags"
                _clean_add_scope "orphans"
                ;;
            *)
                die "Unknown scope for clean: ${scope}"
                ;;
        esac
    done
}

parse_clean_args() {
    while [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; do
        case "${EXTRA_ARGS[0]}" in
            --yes | -y)
                CLEAN_YES=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --dry-run | --report)
                CLEAN_DRY_RUN=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --scope)
                if [ ${#EXTRA_ARGS[@]} -lt 2 ] || [ -z "${EXTRA_ARGS[1]}" ]; then
                    die "Missing value for clean --scope"
                fi
                _clean_parse_scope_value "${EXTRA_ARGS[1]}"
                CLEAN_SCOPE_SPECIFIED=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --scope=*)
                _clean_parse_scope_value "${EXTRA_ARGS[0]#*=}"
                CLEAN_SCOPE_SPECIFIED=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --help | -h)
                help_clean
                exit 0
                ;;
            --*)
                die "Unknown option for clean: ${EXTRA_ARGS[0]}"
                ;;
            *)
                die "Unexpected argument: ${EXTRA_ARGS[0]} (clean takes no target)"
                ;;
        esac
    done
}

_clean_scope_selected() {
    local wanted="$1" scope
    for scope in "${CLEAN_SCOPES[@]}"; do
        [ "$scope" = "$wanted" ] && return 0
    done
    return 1
}

_clean_build_cache_reclaimable() {
    local rec type _total _active _size reclaim
    for rec in "${_STORAGE_SYSTEM_DF[@]}"; do
        IFS='|' read -r type _total _active _size reclaim <<< "$rec"
        if [ "${type,,}" = "build cache" ]; then
            printf '%s\n' "${reclaim:-unknown}"
            return 0
        fi
    done
    printf 'unknown\n'
}

_clean_print_plan() {
    local heading="$1"
    printf '%s\n' "$heading"
    printf 'Scopes: %s\n' "${CLEAN_SCOPES[*]}"

    if _clean_scope_selected "stopped-containers"; then
        printf '[stopped-containers]\n'
        if [ ${#_CLEAN_PLAN_STOPPED_CONTAINERS[@]} -eq 0 ]; then
            printf '  none\n'
        else
            local cid
            for cid in "${_CLEAN_PLAN_STOPPED_CONTAINERS[@]}"; do
                printf '  remove container %s (id=%s)\n' "${_STORAGE_CONTAINER_NAME[$cid]:-unknown}" "$cid"
            done
        fi
    fi

    if _clean_scope_selected "build-cache"; then
        printf '[build-cache]\n'
        printf '  prune engine-wide builder cache'
        if [ "$_STORAGE_SYSTEM_DF_AVAILABLE" = true ]; then
            printf ' (reported reclaimable: %s; advisory only)' "$(_clean_build_cache_reclaimable)"
        fi
        printf '\n'
    fi

    if _clean_scope_selected "dangling-images"; then
        printf '[dangling-images]\n'
        if [ ${#_CLEAN_PLAN_DANGLING_IMAGES[@]} -eq 0 ]; then
            printf '  none\n'
        else
            local id
            for id in "${_CLEAN_PLAN_DANGLING_IMAGES[@]}"; do
                printf '  remove image %s (size=%s)\n' "$id" "${_STORAGE_IMAGE_SIZE[$id]:-?}"
            done
        fi
    fi

    if _clean_scope_selected "old-tags"; then
        printf '[old-tags]\n'
        if [ ${#_CLEAN_PLAN_OLD_TAGS[@]} -eq 0 ]; then
            printf '  none\n'
        else
            local ref
            for ref in "${_CLEAN_PLAN_OLD_TAGS[@]}"; do
                printf '  remove image tag %s\n' "$ref"
            done
        fi
    fi

    if _clean_scope_selected "orphans"; then
        printf '[orphans]\n'
        if [ ${#_CLEAN_PLAN_ORPHAN_CONTAINERS[@]} -eq 0 ] && [ ${#_CLEAN_PLAN_ORPHAN_VOLUMES[@]} -eq 0 ]; then
            printf '  none\n'
        else
            local cid vname
            for cid in "${_CLEAN_PLAN_ORPHAN_CONTAINERS[@]}"; do
                printf '  remove orphan container %s (id=%s, state=stopped)\n' \
                    "${_STORAGE_CONTAINER_NAME[$cid]:-unknown}" "$cid"
            done
            for vname in "${_CLEAN_PLAN_ORPHAN_VOLUMES[@]}"; do
                printf '  remove orphan volume %s (volume_id=%s)\n' \
                    "$vname" "${_STORAGE_VOLUME_LABEL_ID[$vname]:-unknown}"
            done
        fi
    fi

    if _clean_scope_selected "orphans" && [ "${_CLEAN_ORPHAN_SKIPPED:-0}" -gt 0 ]; then
        printf '  report-only/skipped: %s orphan resource(s) still running, in use, or recovery-referenced\n' \
            "$_CLEAN_ORPHAN_SKIPPED"
    fi

    if ! _is_stack_running; then
        printf '[runtime-state]\n'
        if $CLEAN_DRY_RUN; then
            printf '  would clear local runtime state files (no stack running)\n'
        else
            printf '  clear local runtime state files (no stack running)\n'
        fi
    fi
}

cmd_clean() {
    # Match the legacy and current Compose project names for stopped service
    # containers; resources are never pruned engine-wide by project prefix.
    local _projects=()
    local _p
    for _p in "${PROD_PROJECT_NAME:-nukelab}" "${DEV_PROJECT_NAME:-nukelab-dev}" "$(basename "$DIR")"; do
        [[ " ${_projects[*]} " == *" $_p "* ]] && continue
        _projects+=("$_p")
    done

    if [ ${#CLEAN_SCOPES[@]} -eq 0 ]; then
        if $CLEAN_SCOPE_SPECIFIED; then
            die "No valid clean scopes selected"
        fi
        # Safe default: stopped service containers and disposable Docker
        # cache/dangling images only. Volumes, old tags, and orphans are opt-in.
        CLEAN_SCOPES=(stopped-containers build-cache dangling-images)
    fi

    _nukelab_storage_collect
    if [ "$_STORAGE_ENGINE_AVAILABLE" != true ]; then
        die "Container engine '$CONTAINER_ENGINE' is not available"
    fi

    local metadata_complete=true
    if ! _storage_protection_metadata_complete; then
        metadata_complete=false
    fi
    if _clean_scope_selected "old-tags" && [ "$metadata_complete" != true ]; then
        die "Cannot safely clean old tags: database metadata is unavailable, so approved-revision and template image protection cannot be verified."
    fi
    if _clean_scope_selected "orphans" && [ "$_STORAGE_ORPHAN_DB_AVAILABLE" != true ]; then
        die "Cannot safely clean orphans: database metadata or orphan reference checks are unavailable."
    fi
    if _clean_scope_selected "dangling-images" && [ "$metadata_complete" != true ]; then
        if $CLEAN_SCOPE_SPECIFIED; then
            die "Cannot safely clean dangling images: database metadata is unavailable, so approved-revision image protection cannot be verified."
        fi
        warn "Skipping dangling-images: database metadata is unavailable, so approved-revision protection cannot be verified."
    fi

    _CLEAN_PLAN_BUILD_CACHE=false
    _CLEAN_PLAN_STOPPED_CONTAINERS=()
    _CLEAN_PLAN_DANGLING_IMAGES=()
    _CLEAN_PLAN_OLD_TAGS=()
    _CLEAN_PLAN_ORPHAN_CONTAINERS=()
    _CLEAN_PLAN_ORPHAN_VOLUMES=()
    _CLEAN_ORPHAN_SKIPPED=0

    local cid vname id line ref project
    if _clean_scope_selected "stopped-containers"; then
        for cid in "${_STORAGE_CONTAINER_IDS[@]}"; do
            [ "${_STORAGE_CONTAINER_CLASS[$cid]:-}" = "compose_service" ] || continue
            [ "${_STORAGE_CONTAINER_RUNNING[$cid]:-false}" = "false" ] || continue
            project="${_STORAGE_CONTAINER_COMPOSE[$cid]:-}"
            for _p in "${_projects[@]}"; do
                if [ "$project" = "$_p" ]; then
                    _CLEAN_PLAN_STOPPED_CONTAINERS+=("$cid")
                    break
                fi
            done
        done
    fi

    if _clean_scope_selected "build-cache"; then
        _CLEAN_PLAN_BUILD_CACHE=true
    fi

    if _clean_scope_selected "dangling-images" && [ "$metadata_complete" = true ]; then
        for id in "${_STORAGE_IMAGE_IDS[@]}"; do
            [ "${_STORAGE_IMAGE_CLASS[$id]:-}" = "dangling" ] || continue
            [ -z "${_STORAGE_IMAGE_PROTECTED[$id]:-}" ] || continue
            [ -z "${_STORAGE_CONTAINER_IMAGE_IDS[$id]:-}" ] || continue
            _CLEAN_PLAN_DANGLING_IMAGES+=("$id")
        done
    fi

    if _clean_scope_selected "old-tags" && [ "$metadata_complete" = true ]; then
        for id in "${_STORAGE_IMAGE_IDS[@]}"; do
            [ "${_STORAGE_IMAGE_CLASS[$id]:-}" = "old_tag" ] || continue
            [ -z "${_STORAGE_IMAGE_PROTECTED[$id]:-}" ] || continue
            [ -z "${_STORAGE_CONTAINER_IMAGE_IDS[$id]:-}" ] || continue
            while IFS= read -r line || [[ -n "$line" ]]; do
                [ -n "$line" ] || continue
                ref="${line%%|*}"
                _CLEAN_PLAN_OLD_TAGS+=("$ref")
            done <<< "${_STORAGE_IMAGE_REFS[$id]:-}"
        done
    fi

    if _clean_scope_selected "orphans" && [ "$_STORAGE_ORPHAN_DB_AVAILABLE" = true ]; then
        local -A allowed_orphan_containers=()
        for cid in "${_STORAGE_CONTAINER_IDS[@]}"; do
            [ "${_STORAGE_CONTAINER_CLASS[$cid]:-}" = "orphan_container" ] || continue
            if [ -n "${_STORAGE_CONTAINER_PROTECTED[$cid]:-}" ] \
                || [ "${_STORAGE_CONTAINER_RUNNING[$cid]:-false}" = "true" ]; then
                _CLEAN_ORPHAN_SKIPPED=$((_CLEAN_ORPHAN_SKIPPED + 1))
                continue
            fi
            _CLEAN_PLAN_ORPHAN_CONTAINERS+=("$cid")
            allowed_orphan_containers["$cid"]=1
        done
        for vname in "${_STORAGE_VOLUME_NAMES[@]}"; do
            [ "${_STORAGE_VOLUME_CLASS[$vname]:-}" = "orphan_volume" ] || continue
            if [ -n "${_STORAGE_VOLUME_PROTECTED[$vname]:-}" ]; then
                _CLEAN_ORPHAN_SKIPPED=$((_CLEAN_ORPHAN_SKIPPED + 1))
                continue
            fi
            local safe_to_remove=true user_cid
            while IFS= read -r user_cid || [[ -n "$user_cid" ]]; do
                [ -n "$user_cid" ] || continue
                if [ -z "${allowed_orphan_containers[$user_cid]:-}" ]; then
                    safe_to_remove=false
                    break
                fi
            done <<< "${_STORAGE_VOLUME_USERS[$vname]:-}"
            if $safe_to_remove; then
                _CLEAN_PLAN_ORPHAN_VOLUMES+=("$vname")
            else
                _CLEAN_ORPHAN_SKIPPED=$((_CLEAN_ORPHAN_SKIPPED + 1))
            fi
        done
    fi

    if $CLEAN_DRY_RUN; then
        _clean_print_plan "Cleanup plan (dry-run; nothing will be removed)"
        return 0
    fi

    _clean_print_plan "Cleanup plan"
    if ! $CLEAN_YES; then
        warn "This removes only the non-protected resources listed above."
        if [ ! -t 0 ]; then
            die "Clean requires confirmation, but stdin is not a terminal.\nPass --yes to confirm non-interactively."
        fi
        local confirm=""
        read -rp "Type 'yes' to confirm: " confirm || die "Confirmation required (no input); aborting."
        [[ "$confirm" = "yes" ]] || {
            info "Aborted."
            exit 0
        }
    fi

    step "Cleaning up..."

    if [ ${#_CLEAN_PLAN_STOPPED_CONTAINERS[@]} -gt 0 ]; then
        log "Removing stopped service containers..."
        for cid in "${_CLEAN_PLAN_STOPPED_CONTAINERS[@]}"; do
            if ! _nukelab_timeout 60 "$CONTAINER_ENGINE" container rm "$cid" > /dev/null 2>&1 < /dev/null; then
                warn "Could not remove container ${_STORAGE_CONTAINER_NAME[$cid]:-unknown}"
            fi
        done
    fi

    if $_CLEAN_PLAN_BUILD_CACHE; then
        # Builder prune cannot be scoped by label; it is explicitly selected
        # and reported as engine-wide.
        log "Removing build cache..."
        if ! _nukelab_timeout 120 "$CONTAINER_ENGINE" builder prune -f > /dev/null 2>&1 < /dev/null; then
            warn "Could not prune builder cache"
        fi
    fi

    if [ ${#_CLEAN_PLAN_DANGLING_IMAGES[@]} -gt 0 ]; then
        log "Removing dangling images..."
        for id in "${_CLEAN_PLAN_DANGLING_IMAGES[@]}"; do
            if ! _nukelab_timeout 60 "$CONTAINER_ENGINE" image rm "$id" > /dev/null 2>&1 < /dev/null; then
                warn "Could not remove dangling image: $id"
            fi
        done
    fi

    if [ ${#_CLEAN_PLAN_OLD_TAGS[@]} -gt 0 ]; then
        log "Removing old image tags..."
        for ref in "${_CLEAN_PLAN_OLD_TAGS[@]}"; do
            if ! _nukelab_timeout 60 "$CONTAINER_ENGINE" image rm "$ref" > /dev/null 2>&1 < /dev/null; then
                warn "Could not remove old image tag: $ref"
            fi
        done
    fi

    if [ ${#_CLEAN_PLAN_ORPHAN_CONTAINERS[@]} -gt 0 ]; then
        log "Removing orphan containers..."
        for cid in "${_CLEAN_PLAN_ORPHAN_CONTAINERS[@]}"; do
            if ! _nukelab_timeout 60 "$CONTAINER_ENGINE" container rm "$cid" > /dev/null 2>&1 < /dev/null; then
                warn "Could not remove orphan container ${_STORAGE_CONTAINER_NAME[$cid]:-unknown}"
            fi
        done
    fi

    if [ ${#_CLEAN_PLAN_ORPHAN_VOLUMES[@]} -gt 0 ]; then
        log "Removing orphan volumes..."
        for vname in "${_CLEAN_PLAN_ORPHAN_VOLUMES[@]}"; do
            if ! _nukelab_timeout 60 "$CONTAINER_ENGINE" volume rm "$vname" > /dev/null 2>&1 < /dev/null; then
                warn "Could not remove orphan volume: $vname"
            fi
        done
    fi

    # Only clear local runtime state when no stack is running; wiping it under
    # a live stack would orphan the saved compose configuration.
    if _is_stack_running; then
        warn "A stack is still running; keeping local runtime state files."
    else
        log "Removing local runtime state files..."
        clear_state
    fi

    ok "Cleanup complete"
    return 0
}

help_clean() {
    cat <<- EOF
${BOLD}Usage:${RESET} ./nukelabctl clean [options]

Safely remove disposable Docker resources. Protected images and volumes are
never listed for removal or deleted: running service images, current/rollback
release images, environment template and approved-revision images, database
user volumes, shared compose volumes, and toolchain caches. Docker's
"reclaimable" value is advisory only; this command never uses volume prune or
image prune -a.

By default clean considers stopped NukeLab service containers, the engine-wide
builder cache, and NukeLab dangling images that are not protected or referenced
by any container. Use --dry-run to show the exact plan without changing
anything. Other scopes are opt-in with --scope:

  stopped-containers  Stopped containers of this Compose project
  build-cache         Engine-wide builder cache (docker builder prune)
  dangling-images     Unprotected, unused dangling images
  old-tags            Unprotected NukeLab image tags, excluding current,
                      rollback, template, and approved-revision images
  orphans             Stopped NukeLab-labeled containers/volumes with no DB
                      record and no live/recovery reference (requires DB);
                      running or in-use orphans stay report-only

Destructive runs print the plan and require typing 'yes' unless --yes is given.
Dangling-image, old-tag, and orphan cleanup require database metadata to verify
protected resources; they fail closed when the database is unavailable.

${BOLD}Options:${RESET}
  --dry-run, --report    Show the plan and exit without changing anything
  --scope <name>         Select a scope (repeatable, comma-separated, or all)
  --yes, -y              Skip the confirmation prompt (for scripts)
  --help, -h             Show this help

${BOLD}Examples:${RESET}
  ./nukelabctl clean --dry-run
  ./nukelabctl clean
  ./nukelabctl clean --scope build-cache --yes
  ./nukelabctl clean --scope dangling-images,old-tags --dry-run
  ./nukelabctl clean --scope orphans --dry-run
  ./nukelabctl clean --scope orphans --yes
EOF
}
