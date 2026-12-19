#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Default value for backup options. An empty retention disables pruning; an
# operator-exported BACKUP_RETENTION_DAYS is preserved.
BACKUP_RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-}"

# Usage: _backup_verify_dump <backup_file>
# Verify a plain-SQL pg_dump: non-empty, pg_dump header marker in the first
# lines, and a sha256 sidecar ("<hash>  <basename>") that passes `sha256sum -c`.
# Returns non-zero when any check fails. The sidecar is stored next to the dump
# with the basename only, so the check stays portable across directories.
_backup_verify_dump() {
    local backup_file="$1"
    local backup_dir
    local backup_base
    backup_dir="$(dirname "$backup_file")"
    backup_base="$(basename "$backup_file")"

    if [ ! -s "$backup_file" ]; then
        return 1
    fi
    # pg_dump plain-SQL output starts with a "-- PostgreSQL database dump"
    # header comment. _pg_dump_backup already guarantees a non-empty file;
    # this marker catches truncated or non-SQL output.
    if ! head -n 20 "$backup_file" | grep -q -- "-- PostgreSQL database dump"; then
        return 1
    fi
    if ! command -v sha256sum > /dev/null 2>&1; then
        return 1
    fi
    if ! (cd "$backup_dir" && sha256sum "$backup_base" > "${backup_base}.sha256"); then
        return 1
    fi
    if ! (cd "$backup_dir" && sha256sum -c "${backup_base}.sha256" > /dev/null); then
        return 1
    fi
    return 0
}

# Usage: _backup_record_success <backup_dir>
# Record the last-success epoch for alerting. Always writes the epoch to
# <backup_dir>/.last-backup-success. When NUKELAB_BACKUP_STATUS_DIR is set,
# also writes the Prometheus textfile
# <status-dir>/nukelab_backup_last_success.prom exposing the
# nukelab_backup_last_success gauge (node-exporter textfile collector
# convention). Writes are atomic via a same-directory temp file + rename.
_backup_record_success() {
    local backup_dir="$1"
    local epoch
    local tmp_file
    epoch="$(date +%s)"

    tmp_file="$backup_dir/.last-backup-success.tmp.$$"
    if ! printf '%s\n' "$epoch" > "$tmp_file"; then
        rm -f "$tmp_file"
        return 1
    fi
    if ! mv "$tmp_file" "$backup_dir/.last-backup-success"; then
        rm -f "$tmp_file"
        return 1
    fi

    if [ -n "${NUKELAB_BACKUP_STATUS_DIR:-}" ]; then
        mkdir -p "$NUKELAB_BACKUP_STATUS_DIR" || return 1
        tmp_file="$NUKELAB_BACKUP_STATUS_DIR/.nukelab_backup_last_success.tmp.$$"
        {
            echo "# HELP nukelab_backup_last_success Unix timestamp of the last successful NukeLab database backup"
            echo "# TYPE nukelab_backup_last_success gauge"
            echo "nukelab_backup_last_success $epoch"
        } > "$tmp_file" || {
            rm -f "$tmp_file"
            return 1
        }
        mv "$tmp_file" "$NUKELAB_BACKUP_STATUS_DIR/nukelab_backup_last_success.prom" || {
            rm -f "$tmp_file"
            return 1
        }
    fi
    return 0
}

# Usage: _backup_prune_old <backup_dir> <retention_days>
# Delete routine (nukelab_backup_*.sql) and pre-migration
# (pre-migrate-*.dump) backups older than <retention_days>. The newest backup
# by mtime is never deleted, and backups within retention (including
# pre-migration snapshots) are kept. A dump's .sha256 sidecar is removed with
# it. Only file names are logged.
_backup_prune_old() {
    local backup_dir="$1"
    local retention_days="$2"
    local now
    local cutoff
    local candidates=()
    local candidate
    local mtime
    local newest=""
    local newest_mtime=-1

    [[ "$retention_days" =~ ^[0-9]+$ ]] || return 1
    [ -d "$backup_dir" ] || return 0

    now="$(date +%s)"
    cutoff=$((now - retention_days * 86400))

    shopt -s nullglob
    candidates=("$backup_dir"/nukelab_backup_*.sql "$backup_dir"/pre-migrate-*.dump)
    shopt -u nullglob
    [ ${#candidates[@]} -gt 0 ] || return 0

    for candidate in "${candidates[@]}"; do
        mtime="$(stat -c %Y "$candidate" 2> /dev/null || echo 0)"
        if [ "$mtime" -gt "$newest_mtime" ]; then
            newest_mtime="$mtime"
            newest="$candidate"
        fi
    done

    for candidate in "${candidates[@]}"; do
        [ "$candidate" = "$newest" ] && continue
        mtime="$(stat -c %Y "$candidate" 2> /dev/null || echo 0)"
        [ "$mtime" -lt "$cutoff" ] || continue
        rm -f "$candidate" "$candidate.sha256"
        info "Pruning expired backup: $(basename "$candidate")"
    done
    return 0
}

cmd_backup() {
    local backup_dir="$DIR/backups"
    local timestamp
    timestamp="$(date +%Y%m%d_%H%M%S)"
    local backup_file="$backup_dir/nukelab_backup_$timestamp.sql"
    local retention_days="${BACKUP_RETENTION_DAYS:-}"

    if [ -n "$retention_days" ] && [[ ! "$retention_days" =~ ^[0-9]+$ ]]; then
        die "Invalid --retention-days value: $retention_days (expected a non-negative integer)"
    fi

    if ! _container_running nukelab-postgres; then
        die "Postgres container is not running. Start the backend first:\n  ./nukelabctl start backend"
    fi

    step "Creating backup..."

    if ! _pg_dump_backup "$backup_file"; then
        die "Backup failed: pg_dump exited with a non-zero status or produced an empty backup (partial file removed)"
    fi

    if ! _backup_verify_dump "$backup_file"; then
        die "Backup verification failed for $(basename "$backup_file"): expected a non-empty plain-SQL pg_dump with a PostgreSQL dump header and a valid sha256 sidecar. The dump was kept for inspection; no success timestamp was recorded."
    fi

    if ! _backup_record_success "$backup_dir"; then
        warn "Could not record the backup success timestamp under $backup_dir"
    fi

    if [ -n "$retention_days" ]; then
        if ! _backup_prune_old "$backup_dir" "$retention_days"; then
            warn "Retention pruning failed; expired backups were not removed"
        fi
    fi

    ok "Backup created: ${CYAN}$backup_file${RESET}"
}

parse_backup_args() {
    while [[ ${#EXTRA_ARGS[@]} -gt 0 ]]; do
        case "${EXTRA_ARGS[0]}" in
            --retention-days)
                if [[ ${#EXTRA_ARGS[@]} -lt 2 ]]; then
                    die "Option --retention-days requires a number of days"
                fi
                BACKUP_RETENTION_DAYS="${EXTRA_ARGS[1]}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:2}")
                ;;
            --retention-days=*)
                BACKUP_RETENTION_DAYS="${EXTRA_ARGS[0]#--retention-days=}"
                EXTRA_ARGS=("${EXTRA_ARGS[@]:1}")
                ;;
            --help | -h)
                help_backup
                exit 0
                ;;
            --*)
                die "Unknown option for backup: ${EXTRA_ARGS[0]}"
                ;;
            *)
                die "Unexpected argument for backup: ${EXTRA_ARGS[0]}"
                ;;
        esac
    done

    if [ -n "$BACKUP_RETENTION_DAYS" ] && [[ ! "$BACKUP_RETENTION_DAYS" =~ ^[0-9]+$ ]]; then
        die "Invalid --retention-days value: $BACKUP_RETENTION_DAYS (expected a non-negative integer)"
    fi
}

help_backup() {
    cat <<- EOF
${BOLD}Usage:${RESET} ./nukelabctl backup [options]

Create a database backup in backups/, verify it (plain-SQL pg_dump header
check plus a sha256 sidecar that passes \`sha256sum -c\`), and record the
success epoch in backups/.last-backup-success. When
NUKELAB_BACKUP_STATUS_DIR is set, also write the Prometheus textfile gauge
nukelab_backup_last_success there.

${BOLD}Options:${RESET}
  --retention-days <N>  After a verified backup, delete routine and
                        pre-migration backups older than N days. The newest
                        backup is never deleted. Default: no pruning.

${BOLD}Examples:${RESET}
  ./nukelabctl backup
  ./nukelabctl backup --retention-days 30
EOF
}
