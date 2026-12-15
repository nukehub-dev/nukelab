#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Default: rebuild without the layer cache to always pick up changes from
# base images. --cache lets users reuse layers when iterating.
UPDATE_BUILD_ARGS=(--no-cache)
UPDATE_FORCE_BUILD=false
_UPDATE_RENDERED_CONFIG=""

_update_timeout() {
    local seconds="$1"
    shift
    if command -v timeout > /dev/null 2>&1; then
        timeout "$seconds" "$@"
    else
        "$@"
    fi
}

_update_render_config() {
    if [ -n "$_UPDATE_RENDERED_CONFIG" ]; then
        return 0
    fi
    local rendered
    # shellcheck disable=SC2086
    if ! rendered=$(_update_timeout 30 $COMPOSE "${COMPOSE_ARGS[@]}" config 2> /dev/null < /dev/null); then
        return 1
    fi
    [ -n "$rendered" ] || return 1
    _UPDATE_RENDERED_CONFIG="$rendered"
}

_update_service_image() {
    local service="$1" block
    _update_render_config || return 1
    block=$(awk -v svc="$service" '
        index($0, "  " svc ":") == 1 { found = 1; next }
        found && /^  [A-Za-z0-9_.-]+:/ { exit }
        found { print }
    ' <<< "$_UPDATE_RENDERED_CONFIG")
    [ -n "$block" ] || return 1
    awk '
        /^    image:[[:space:]]*/ {
            sub(/^    image:[[:space:]]*/, "")
            print
            exit
        }
    ' <<< "$block"
}

_update_ref_is_pinned() {
    local ref="$1" last
    case "$ref" in
        *"@sha256:"*) return 0 ;;
    esac
    last="${ref##*/}"
    [[ "$last" == *:* ]] || return 1
    [ "${last##*:}" != "latest" ]
}

# Fail before downtime when the candidate pull/build did not produce the
# pinned images or the effective configuration no longer renders. Read-only:
# local image inspection and `compose config`, with no `compose run` flags.
_update_verify_candidate() {
    # shellcheck disable=SC2086
    if ! _update_timeout 30 $COMPOSE "${COMPOSE_ARGS[@]}" config --quiet > /dev/null 2>&1 < /dev/null; then
        die "Candidate configuration does not render with the active env and overlays; run ./nukelabctl check-env and review COMPOSE_OVERLAYS/COMPOSE_FILE before restarting."
    fi

    local -a services=(backend frontend celery-worker celery-beat)
    local -a missing=()
    local service ref
    for service in "${services[@]}"; do
        if ! ref=$(_update_service_image "$service") || [ -z "$ref" ]; then
            die "Could not read the effective image reference for ${service}; the candidate update is incomplete. Review the Compose configuration before restarting."
        fi
        _update_ref_is_pinned "$ref" || continue
        if ! _update_timeout 15 "$CONTAINER_ENGINE" image inspect "$ref" \
            --format '{{.Id}}' > /dev/null 2>&1 < /dev/null; then
            missing+=("${service} (${ref})")
        fi
    done

    if [ ${#missing[@]} -gt 0 ]; then
        die "Pinned candidate image(s) are missing locally: ${missing[*]}. Pull or build the candidate images before downtime (./nukelabctl update), then re-run it."
    fi

    ok "Pinned candidate images are present locally and the effective configuration renders"
}

parse_update_args() {
    while [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; do
        case "${EXTRA_ARGS[0]}" in
            --cache)
                UPDATE_BUILD_ARGS=()
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --build)
                UPDATE_FORCE_BUILD=true
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --help | -h)
                help_update
                exit 0
                ;;
            --*)
                die "Unknown option for update: ${EXTRA_ARGS[0]}"
                ;;
            *)
                die "Unexpected argument: ${EXTRA_ARGS[0]}"
                ;;
        esac
    done
}

cmd_update() {
    step "Updating NukeLab..."

    if [ "${NUKELAB_PULL_DEPLOY:-false}" = "true" ]; then
        step "Pull-based update: pulling pinned registry images..."
        _run_quiet_unless_verbose $COMPOSE "${COMPOSE_ARGS[@]}" pull backend frontend
        # Pinning the app images must not freeze the infra base images.
        # Intentional word-split of the space-separated service list.
        # shellcheck disable=SC2086,SC2046
        _run_quiet_unless_verbose $COMPOSE "${COMPOSE_ARGS[@]}" pull $(_pullable_infra_services)
        if $UPDATE_FORCE_BUILD; then
            log "Force source rebuild requested (--build)..."
            _run_quiet_unless_verbose $COMPOSE "${COMPOSE_ARGS[@]}" build "${UPDATE_BUILD_ARGS[@]}"
        fi
    else
        # Source-build path: refresh base images for the pullable infra
        # services only. The app services carry ghcr.io image: references for
        # pull-based deploys; pulling them here would fail without registry
        # auth, so they are excluded via _pullable_infra_services.
        log "Pulling latest base images..."
        # Intentional word-split of the space-separated service list.
        # shellcheck disable=SC2086,SC2046
        _run_quiet_unless_verbose $COMPOSE "${COMPOSE_ARGS[@]}" pull $(_pullable_infra_services)

        log "Rebuilding containers..."
        _run_quiet_unless_verbose $COMPOSE "${COMPOSE_ARGS[@]}" build "${UPDATE_BUILD_ARGS[@]}"
    fi

    _update_verify_candidate
    _pull_volume_helper_image

    ok "Update complete! Run './nukelabctl restart' to apply changes."
}

help_update() {
    cat <<- EOF
${BOLD}Usage:${RESET} ./nukelabctl update [--cache] [--build]

Pull latest base images and rebuild all containers.

In pull-based deploy mode (NUKELAB_VERSION or NUKELAB_IMAGE_TAG is pinned),
this pulls the pinned ghcr.io images and skips the source build. Use --build
in pull mode to force a source rebuild anyway.

${BOLD}Options:${RESET}
  --cache    Reuse Docker/Podman layer cache instead of forcing --no-cache.
             Faster on repeat runs; may miss changes from updated base images.
  --build    Force a source rebuild even in pull-based deploy mode.

${BOLD}Examples:${RESET}
  ./nukelabctl update
  ./nukelabctl update --cache
  ./nukelabctl update --build
EOF
}
