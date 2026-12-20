#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Read-only storage visibility report. Never pulls, prunes, starts/stops
# containers, or writes state; see scripts/lib.sh storage inventory helpers.

STORAGE_JSON=false

parse_storage_args() {
    while [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; do
        case "${EXTRA_ARGS[0]}" in
            --json)
                STORAGE_JSON=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --help | -h)
                help_storage
                exit 0
                ;;
            --*)
                die "Unknown option for storage: ${EXTRA_ARGS[0]}"
                ;;
            *)
                die "Unexpected argument for storage: ${EXTRA_ARGS[0]} (storage takes no target)"
                ;;
        esac
    done
}

help_storage() {
    cat <<- EOF
${BOLD}Usage:${RESET} ./nukelabctl storage [options]

Show a read-only storage report for the host, Docker data-root, image classes,
build cache, and NukeLab volumes. Protected resources (running service images,
current/rollback release images, environment templates, approved revision
images, database-backed user volumes, shared compose volumes, and toolchain
caches) are classified explicitly. Docker's "reclaimable" value is reported
as advisory only and is never treated as permission to delete anything.

The report also lists NukeLab-labeled containers/volumes whose server, job, or
volume IDs have no database record. Orphan reporting never deletes resources;
use './nukelabctl clean --scope orphans' only after explicit confirmation.

${BOLD}Options:${RESET}
  --json      Emit a machine-readable JSON document
  --help, -h  Show this help

${BOLD}Environment:${RESET}
  NUKELAB_STORAGE_DORMANT_DAYS  Dormant threshold in days (default 30)
  NUKELAB_STORAGE_TOP_VOLUMES   Largest volumes shown (default 10)

${BOLD}Examples:${RESET}
  ./nukelabctl storage
  ./nukelabctl storage --json
EOF
}

_storage_dormant_days() {
    local days="${NUKELAB_STORAGE_DORMANT_DAYS:-30}"
    [[ "$days" =~ ^[0-9]+$ ]] || days=30
    printf '%s\n' "$days"
}

_storage_top_volume_limit() {
    local limit="${NUKELAB_STORAGE_TOP_VOLUMES:-10}"
    [[ "$limit" =~ ^[1-9][0-9]*$ ]] || limit=10
    printf '%s\n' "$limit"
}

# Print "age_seconds|dormant|age_human" for a last-mounted epoch (0 = never).
_storage_volume_age() {
    local epoch="${1:-0}" now="$_STORAGE_NOW_EPOCH" days age
    days=$(_storage_dormant_days)
    if ! [[ "$epoch" =~ ^[0-9]+$ ]] || [ "$epoch" -le 0 ]; then
        printf '|true|never\n'
        return 0
    fi
    age=$((now - epoch))
    [ "$age" -lt 0 ] && age=0
    local dormant=false
    if [ "$age" -gt $((days * 86400)) ]; then
        dormant=true
    fi
    printf '%s|%s|%s\n' "$age" "$dormant" "$(_storage_human_age "$age")"
}

# ─── Text report ────────────────────────────────────────────────────────────

_storage_print_text_filesystems() {
    printf 'Host filesystems\n'
    local rec path exists total used avail cap mnt
    for rec in "${_STORAGE_HOST_PATHS[@]}"; do
        IFS='|' read -r path exists total used avail cap mnt <<< "$rec"
        if [ "$exists" != "1" ]; then
            printf '  %s: not present\n' "$path"
            continue
        fi
        if [ "$total" = "0" ]; then
            printf '  %s: usage unavailable\n' "$path"
            continue
        fi
        printf '  %s: %s used / %s total, %s free (%s used), mountpoint %s\n' \
            "$path" "$(_storage_human_bytes "$used")" "$(_storage_human_bytes "$total")" \
            "$(_storage_human_bytes "$avail")" "${cap:-unknown}" "${mnt:-$path}"
    done
}

_storage_print_text_images() {
    local class id ref count line
    for class in running rollback current_release environment_template approved_revision old_tag dangling other; do
        printf '    %s:\n' "$class"
        count=0
        for id in "${_STORAGE_IMAGE_IDS[@]}"; do
            [ "${_STORAGE_IMAGE_CLASS[$id]:-}" = "$class" ] || continue
            count=$((count + 1))
            local refs=""
            while IFS= read -r line || [[ -n "$line" ]]; do
                [ -n "$line" ] || continue
                ref="${line%%|*}"
                if [ -n "$refs" ]; then
                    refs+=", $ref"
                else
                    refs="$ref"
                fi
            done <<< "${_STORAGE_IMAGE_REFS[$id]:-}"
            [ -n "$refs" ] || refs="<dangling>"
            local protection="${_STORAGE_IMAGE_PROTECTED[$id]:-}"
            if [ -n "$protection" ]; then
                printf '      %s (id=%s) [protected: %s]\n' "$refs" "$id" "$protection"
            else
                printf '      %s (id=%s)\n' "$refs" "$id"
            fi
        done
        if [ "$count" -eq 0 ]; then
            printf '      (none)\n'
        fi
    done
}

_storage_print_text_docker() {
    printf '\nDocker engine (%s)\n' "$CONTAINER_ENGINE"
    if [ "$_STORAGE_ENGINE_AVAILABLE" != true ]; then
        printf '  Engine is unavailable; Docker storage details could not be read.\n'
        return 0
    fi
    printf '  Data root: %s\n' "${_STORAGE_DATA_ROOT:-unknown}"
    printf '  System usage (the reclaimable column is advisory only, not permission):\n'
    if [ "$_STORAGE_SYSTEM_DF_AVAILABLE" = true ]; then
        local rec type total active size reclaim
        for rec in "${_STORAGE_SYSTEM_DF[@]}"; do
            IFS='|' read -r type total active size reclaim <<< "$rec"
            printf '    %s: total=%s active=%s size=%s reclaimable=%s\n' \
                "$type" "${total:-?}" "${active:-?}" "${size:-?}" "${reclaim:-?}"
        done
    else
        printf '    unavailable\n'
    fi
    if [ "$_STORAGE_IMAGES_AVAILABLE" = true ]; then
        printf '  Images (classified; protected entries are never removal targets):\n'
        _storage_print_text_images
    else
        printf '  Images: unavailable\n'
    fi
    if [ "$_STORAGE_DB_AVAILABLE" = true ]; then
        printf '  Volume metadata database: available\n'
    else
        printf '  Volume metadata database: unavailable (approved-revision/template protection unverified)\n'
    fi
    if _storage_protection_metadata_complete; then
        printf '  Protection metadata (templates/revisions): complete\n'
    else
        printf '  Protection metadata (templates/revisions): incomplete; old tags and dangling images fail closed\n'
    fi
}

_storage_print_text_volumes() {
    printf '\nNukeLab volumes\n'
    if [ "$_STORAGE_DB_AVAILABLE" != true ]; then
        printf '  Database metadata unavailable; user-volume totals cannot be verified read-only.\n'
    else
        local count=0 recorded=0 quota=0 unlimited=0 vname size quota_value status last_epoch age_info
        local age_seconds dormant age_human
        for vname in "${_STORAGE_DB_VOLUME_ORDER[@]}"; do
            count=$((count + 1))
            size="${_STORAGE_DB_VOLUME_SIZE[$vname]:-0}"
            [[ "$size" =~ ^[0-9]+$ ]] || size=0
            recorded=$((recorded + size))
            quota_value="${_STORAGE_DB_VOLUME_QUOTA[$vname]:-}"
            if [ -n "$quota_value" ] && [[ "$quota_value" =~ ^[0-9]+$ ]]; then
                quota=$((quota + quota_value))
            else
                unlimited=$((unlimited + 1))
            fi
        done
        printf '  Totals: %d DB-backed volumes, recorded %s, quota %s (%d without quota)\n' \
            "$count" "$(_storage_human_bytes "$recorded")" "$(_storage_human_bytes "$quota")" "$unlimited"
        printf '  Largest volumes (recorded usage vs quota, last-mounted age; report-only):\n'
        local limit shown=0
        limit=$(_storage_top_volume_limit)
        for vname in "${_STORAGE_DB_VOLUME_ORDER[@]}"; do
            [ "$shown" -lt "$limit" ] || break
            shown=$((shown + 1))
            size="${_STORAGE_DB_VOLUME_SIZE[$vname]:-0}"
            [[ "$size" =~ ^[0-9]+$ ]] || size=0
            quota_value="${_STORAGE_DB_VOLUME_QUOTA[$vname]:-}"
            if [ -n "$quota_value" ] && [[ "$quota_value" =~ ^[0-9]+$ ]]; then
                quota_text=$(_storage_human_bytes "$quota_value")
            else
                quota_text="unlimited"
            fi
            status="${_STORAGE_DB_VOLUME_STATUS[$vname]:-unknown}"
            last_epoch="${_STORAGE_DB_VOLUME_LAST_MOUNTED[$vname]:-0}"
            age_info=$(_storage_volume_age "$last_epoch")
            IFS='|' read -r age_seconds dormant age_human <<< "$age_info"
            if [ "$age_human" = "never" ]; then
                age_text="never"
            else
                age_text="${age_human} ago"
            fi
            if [ "$dormant" = true ]; then
                printf '    %s: recorded=%s quota=%s status=%s last_mounted=%s [dormant]\n' \
                    "$vname" "$(_storage_human_bytes "$size")" "$quota_text" "$status" "$age_text"
            else
                printf '    %s: recorded=%s quota=%s status=%s last_mounted=%s\n' \
                    "$vname" "$(_storage_human_bytes "$size")" "$quota_text" "$status" "$age_text"
            fi
        done
        if [ "$count" -eq 0 ]; then
            printf '    (none)\n'
        fi
    fi

    if [ "$_STORAGE_VOLUMES_AVAILABLE" = true ]; then
        local class count
        printf '  Engine volume classes:\n'
        for class in db_user_volume shared_compose_volume toolchain_cache recovery_referenced_volume orphan_volume nukelab_managed_volume external_volume; do
            count=0
            local vname
            for vname in "${_STORAGE_VOLUME_NAMES[@]}"; do
                [ "${_STORAGE_VOLUME_CLASS[$vname]:-}" = "$class" ] && count=$((count + 1))
            done
            printf '    %s=%d\n' "$class" "$count"
        done
    fi
}

_storage_print_text_orphans() {
    printf '\nOrphan report (report-only; cleanup requires explicit clean --scope orphans)\n'
    if [ "$_STORAGE_DB_AVAILABLE" != true ] || [ "$_STORAGE_ORPHAN_DB_AVAILABLE" != true ]; then
        printf '  Database metadata: unavailable; orphan detection requires a reachable database.\n'
        return 0
    fi
    printf '  Database metadata: available\n'
    local cid count=0 name state server_id job_id launch_id
    for cid in "${_STORAGE_CONTAINER_IDS[@]}"; do
        [ "${_STORAGE_CONTAINER_CLASS[$cid]:-}" = "orphan_container" ] || continue
        count=$((count + 1))
        name="${_STORAGE_CONTAINER_NAME[$cid]:-unknown}"
        state="${_STORAGE_CONTAINER_RUNNING[$cid]:-false}"
        if [ "$state" = "true" ]; then
            state="running"
        else
            state="stopped"
        fi
        server_id="${_STORAGE_CONTAINER_SERVER_ID[$cid]:-}"
        job_id="${_STORAGE_CONTAINER_JOB_ID[$cid]:-}"
        launch_id="${_STORAGE_CONTAINER_LAUNCH_ID[$cid]:-}"
        printf '  orphan container: %s (id=%s, state=%s, server_id=%s, job_id=%s, launch_id=%s)\n' \
            "$name" "$cid" "$state" "${server_id:-none}" "${job_id:-none}" "${launch_id:-none}"
    done
    if [ "$count" -eq 0 ]; then
        printf '  orphan containers: none\n'
    fi

    local vname vid in_use vcount=0
    for vname in "${_STORAGE_VOLUME_NAMES[@]}"; do
        [ "${_STORAGE_VOLUME_CLASS[$vname]:-}" = "orphan_volume" ] || continue
        vcount=$((vcount + 1))
        vid="${_STORAGE_VOLUME_LABEL_ID[$vname]:-unknown}"
        if [ -n "${_STORAGE_VOLUME_USERS[$vname]:-}" ]; then
            in_use="yes"
        else
            in_use="no"
        fi
        printf '  orphan volume: %s (volume_id=%s, in_use=%s)\n' "$vname" "$vid" "$in_use"
    done
    if [ "$vcount" -eq 0 ]; then
        printf '  orphan volumes: none\n'
    fi
}

_storage_print_text() {
    printf 'NukeLab storage report (read-only)\n\n'
    _storage_print_text_filesystems
    _storage_print_text_docker
    _storage_print_text_volumes
    _storage_print_text_orphans
}

# ─── JSON report ────────────────────────────────────────────────────────────

_storage_json_string() {
    printf '"%s"' "$(_storage_json_escape "${1:-}")"
}

_storage_json_image_refs() {
    local id="$1" first=true line ref
    while IFS= read -r line || [[ -n "$line" ]]; do
        [ -n "$line" ] || continue
        ref="${line%%|*}"
        if $first; then
            first=false
        else
            printf ','
        fi
        _storage_json_string "$ref"
    done <<< "${_STORAGE_IMAGE_REFS[$id]:-}"
}

_storage_json_image_object() {
    local id="$1" size created protected=false protection
    size="${_STORAGE_IMAGE_SIZE[$id]:-}"
    created="${_STORAGE_IMAGE_CREATED[$id]:-}"
    protection="${_STORAGE_IMAGE_PROTECTED[$id]:-}"
    if [ -n "$protection" ]; then
        protected=true
    fi
    printf '{"id":'
    _storage_json_string "$id"
    printf ',"refs":['
    _storage_json_image_refs "$id"
    printf '],"size":'
    _storage_json_string "$size"
    printf ',"created":'
    _storage_json_string "$created"
    printf ',"protected":%s,"protection":' "$protected"
    _storage_json_string "$protection"
    printf '}'
}

_storage_json_image_class() {
    local class="$1" id first=true
    for id in "${_STORAGE_IMAGE_IDS[@]}"; do
        [ "${_STORAGE_IMAGE_CLASS[$id]:-}" = "$class" ] || continue
        if $first; then
            first=false
        else
            printf ',\n      '
        fi
        _storage_json_image_object "$id"
    done
}

_storage_json_host_paths() {
    local rec path exists total used avail cap mnt first=true
    for rec in "${_STORAGE_HOST_PATHS[@]}"; do
        IFS='|' read -r path exists total used avail cap mnt <<< "$rec"
        if $first; then
            first=false
        else
            printf ',\n'
        fi
        local exists_json=false
        [ "$exists" = "1" ] && exists_json=true
        [[ "$total" =~ ^[0-9]+$ ]] || total=0
        [[ "$used" =~ ^[0-9]+$ ]] || used=0
        [[ "$avail" =~ ^[0-9]+$ ]] || avail=0
        printf '    {"path":'
        _storage_json_string "$path"
        printf ',"exists":%s,"total_bytes":%s,"used_bytes":%s,"available_bytes":%s,"capacity":' \
            "$exists_json" "$total" "$used" "$avail"
        _storage_json_string "$cap"
        printf ',"mountpoint":'
        _storage_json_string "$mnt"
        printf '}'
    done
}

_storage_json_system_df() {
    local rec type total active size reclaim first=true
    for rec in "${_STORAGE_SYSTEM_DF[@]}"; do
        IFS='|' read -r type total active size reclaim <<< "$rec"
        if $first; then
            first=false
        else
            printf ',\n'
        fi
        [[ "$total" =~ ^[0-9]+$ ]] || total=0
        [[ "$active" =~ ^[0-9]+$ ]] || active=0
        printf '    {"type":'
        _storage_json_string "$type"
        printf ',"total":%s,"active":%s,"size":' "$total" "$active"
        _storage_json_string "$size"
        printf ',"reclaimable":'
        _storage_json_string "$reclaim"
        printf '}'
    done
}

_storage_json_build_cache() {
    local rec type total active size reclaim match=false
    for rec in "${_STORAGE_SYSTEM_DF[@]}"; do
        IFS='|' read -r type total active size reclaim <<< "$rec"
        if [ "${type,,}" = "build cache" ]; then
            match=true
            [[ "$total" =~ ^[0-9]+$ ]] || total=0
            [[ "$active" =~ ^[0-9]+$ ]] || active=0
            printf '{"type":'
            _storage_json_string "$type"
            printf ',"total":%s,"active":%s,"size":' "$total" "$active"
            _storage_json_string "$size"
            printf ',"reclaimable":'
            _storage_json_string "$reclaim"
            printf '}'
            break
        fi
    done
    if ! $match; then
        printf 'null'
    fi
}

_storage_json_volume_object() {
    local vname="$1" size quota_value status last_epoch
    size="${_STORAGE_DB_VOLUME_SIZE[$vname]:-0}"
    [[ "$size" =~ ^[0-9]+$ ]] || size=0
    quota_value="${_STORAGE_DB_VOLUME_QUOTA[$vname]:-}"
    status="${_STORAGE_DB_VOLUME_STATUS[$vname]:-unknown}"
    last_epoch="${_STORAGE_DB_VOLUME_LAST_MOUNTED[$vname]:-0}"
    local age_info age_seconds dormant age_human
    age_info=$(_storage_volume_age "$last_epoch")
    IFS='|' read -r age_seconds dormant age_human <<< "$age_info"
    printf '{"name":'
    _storage_json_string "$vname"
    printf ',"recorded_bytes":%s,"quota_bytes":' "$size"
    if [ -n "$quota_value" ] && [[ "$quota_value" =~ ^[0-9]+$ ]]; then
        printf '%s' "$quota_value"
    else
        printf 'null'
    fi
    printf ',"status":'
    _storage_json_string "$status"
    printf ',"last_mounted_at":'
    if [[ "$last_epoch" =~ ^[0-9]+$ ]] && [ "$last_epoch" -gt 0 ]; then
        printf '%s' "$last_epoch"
    else
        printf 'null'
    fi
    printf ',"last_mounted_age_seconds":'
    if [ -n "$age_seconds" ]; then
        printf '%s' "$age_seconds"
    else
        printf 'null'
    fi
    printf ',"last_mounted_age":'
    _storage_json_string "$age_human"
    printf ',"dormant":%s,"classification":"db_user_volume","protected":true}' "$dormant"
}

_storage_json_largest_volumes() {
    local limit shown=0 vname first=true
    limit=$(_storage_top_volume_limit)
    for vname in "${_STORAGE_DB_VOLUME_ORDER[@]}"; do
        [ "$shown" -lt "$limit" ] || break
        shown=$((shown + 1))
        if $first; then
            first=false
        else
            printf ',\n'
        fi
        printf '    '
        _storage_json_volume_object "$vname"
    done
}

_storage_json_volume_classes() {
    local class count vname first=true
    for class in db_user_volume shared_compose_volume toolchain_cache recovery_referenced_volume orphan_volume nukelab_managed_volume external_volume; do
        count=0
        for vname in "${_STORAGE_VOLUME_NAMES[@]}"; do
            [ "${_STORAGE_VOLUME_CLASS[$vname]:-}" = "$class" ] && count=$((count + 1))
        done
        if $first; then
            first=false
        else
            printf ','
        fi
        printf '"%s":%d' "$class" "$count"
    done
}

_storage_json_orphan_containers() {
    local cid first=true name state server_id job_id launch_id
    for cid in "${_STORAGE_CONTAINER_IDS[@]}"; do
        [ "${_STORAGE_CONTAINER_CLASS[$cid]:-}" = "orphan_container" ] || continue
        if $first; then
            first=false
        else
            printf ',\n'
        fi
        name="${_STORAGE_CONTAINER_NAME[$cid]:-unknown}"
        state="${_STORAGE_CONTAINER_RUNNING[$cid]:-false}"
        if [ "$state" = "true" ]; then
            state="running"
        else
            state="stopped"
        fi
        server_id="${_STORAGE_CONTAINER_SERVER_ID[$cid]:-}"
        job_id="${_STORAGE_CONTAINER_JOB_ID[$cid]:-}"
        launch_id="${_STORAGE_CONTAINER_LAUNCH_ID[$cid]:-}"
        printf '    {"id":'
        _storage_json_string "$cid"
        printf ',"name":'
        _storage_json_string "$name"
        printf ',"state":'
        _storage_json_string "$state"
        printf ',"server_id":'
        _storage_json_string "$server_id"
        printf ',"job_id":'
        _storage_json_string "$job_id"
        printf ',"launch_id":'
        _storage_json_string "$launch_id"
        printf '}'
    done
}

_storage_json_orphan_volumes() {
    local vname first=true vid in_use
    for vname in "${_STORAGE_VOLUME_NAMES[@]}"; do
        [ "${_STORAGE_VOLUME_CLASS[$vname]:-}" = "orphan_volume" ] || continue
        if $first; then
            first=false
        else
            printf ',\n'
        fi
        vid="${_STORAGE_VOLUME_LABEL_ID[$vname]:-}"
        if [ -n "${_STORAGE_VOLUME_USERS[$vname]:-}" ]; then
            in_use=true
        else
            in_use=false
        fi
        printf '    {"name":'
        _storage_json_string "$vname"
        printf ',"volume_id":'
        _storage_json_string "$vid"
        printf ',"in_use":%s}' "$in_use"
    done
}

_storage_emit_json() {
    local engine_available=false images_available=false volumes_available=false
    if [ "$_STORAGE_ENGINE_AVAILABLE" = true ]; then engine_available=true; fi
    if [ "$_STORAGE_IMAGES_AVAILABLE" = true ]; then images_available=true; fi
    if [ "$_STORAGE_VOLUMES_AVAILABLE" = true ]; then volumes_available=true; fi
    local db_available=false orphan_db_available=false
    if [ "$_STORAGE_DB_AVAILABLE" = true ]; then db_available=true; fi
    if [ "$_STORAGE_ORPHAN_DB_AVAILABLE" = true ]; then orphan_db_available=true; fi

    printf '{\n'
    printf '  "schema":"%s",\n' "$_STORAGE_SCHEMA"
    printf '  "host":{"data_root":'
    _storage_json_string "${_STORAGE_DATA_ROOT:-}"
    printf ',"filesystems":[\n'
    _storage_json_host_paths
    printf '\n  ]},\n'

    printf '  "docker":{"engine":'
    _storage_json_string "$CONTAINER_ENGINE"
    printf ',"available":%s,"data_root":' "$engine_available"
    _storage_json_string "${_STORAGE_DATA_ROOT:-}"
    printf ',"images_available":%s,"volumes_available":%s,"system_df_available":%s,\n' \
        "$images_available" "$volumes_available" "$_STORAGE_SYSTEM_DF_AVAILABLE"
    printf '    "system_df":[\n'
    if [ "$_STORAGE_SYSTEM_DF_AVAILABLE" = true ]; then
        _storage_json_system_df
    fi
    printf '\n    ],\n'
    printf '    "build_cache":'
    _storage_json_build_cache
    printf ',\n    "images":{\n'
    local class first=true
    for class in running rollback current_release environment_template approved_revision old_tag dangling other; do
        if $first; then
            first=false
        else
            printf ',\n'
        fi
        printf '      "%s":[' "$class"
        _storage_json_image_class "$class"
        printf ']'
    done
    printf '\n    }\n  },\n'

    local count=0 recorded=0 quota=0 unlimited=0 vname size quota_value
    for vname in "${_STORAGE_DB_VOLUME_ORDER[@]}"; do
        count=$((count + 1))
        size="${_STORAGE_DB_VOLUME_SIZE[$vname]:-0}"
        [[ "$size" =~ ^[0-9]+$ ]] || size=0
        recorded=$((recorded + size))
        quota_value="${_STORAGE_DB_VOLUME_QUOTA[$vname]:-}"
        if [ -n "$quota_value" ] && [[ "$quota_value" =~ ^[0-9]+$ ]]; then
            quota=$((quota + quota_value))
        else
            unlimited=$((unlimited + 1))
        fi
    done
    printf '  "volumes":{"database":'
    if [ "$_STORAGE_DB_AVAILABLE" = true ]; then
        printf '"available"'
    else
        printf '"unavailable"'
    fi
    printf ',"totals":{"count":%d,"recorded_bytes":%d,"quota_bytes":%d,"quota_unlimited_count":%d},\n' \
        "$count" "$recorded" "$quota" "$unlimited"
    printf '    "classes":{'
    _storage_json_volume_classes
    printf '},\n    "largest":[\n'
    if [ "$_STORAGE_DB_AVAILABLE" = true ]; then
        _storage_json_largest_volumes
    fi
    printf '\n    ]},\n'

    printf '  "orphans":{"database":'
    if [ "$db_available" = true ] && [ "$orphan_db_available" = true ]; then
        printf '"available"'
    else
        printf '"unavailable"'
    fi
    printf ',"containers":[\n'
    if [ "$orphan_db_available" = true ]; then
        _storage_json_orphan_containers
    fi
    printf '\n  ],"volumes":[\n'
    if [ "$orphan_db_available" = true ]; then
        _storage_json_orphan_volumes
    fi
    printf '\n  ]}\n'
    printf '}\n'
}

cmd_storage() {
    _nukelab_storage_collect
    if $STORAGE_JSON; then
        _storage_emit_json
    else
        _storage_print_text
    fi
    return 0
}
