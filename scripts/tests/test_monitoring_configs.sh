#!/bin/bash
# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

# Hermetic validation of shipped monitoring configuration: Grafana dashboard
# JSON parses and follows provisioning conventions, Prometheus alert rules
# reference scrape jobs and recovery/batch metrics that actually exist, the
# backup freshness gauge/alert pair agrees, and the scheduled backup units
# are present. Reads repository files only; no container engine, network, or
# operator environment is required.

set -euo pipefail

TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$TEST_DIR/../.." && pwd)"
WORK_DIR="$(mktemp -d "${TMPDIR:-/tmp}/nukelab-monitoring-configs-test.XXXXXX")"

cleanup() {
    rm -rf "$WORK_DIR"
}
trap cleanup EXIT

python3 - "$REPO_ROOT" << 'PYEOF'
import json
import pathlib
import re
import sys

root = pathlib.Path(sys.argv[1])
failures = []


def check(condition, message):
    if condition:
        print(f"PASS: {message}")
    else:
        failures.append(message)
        print(f"FAIL: {message}", file=sys.stderr)


# --- Grafana dashboards parse and keep the provisioning conventions. ---
dashboards_dir = root / "monitoring/grafana/provisioning/dashboards"
dashboard_files = sorted(dashboards_dir.glob("*.json"))
check(bool(dashboard_files), "at least one Grafana dashboard JSON is shipped")
uids = set()
for path in dashboard_files:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        check(False, f"{path.name} parses as JSON ({type(exc).__name__})")
        continue
    check(True, f"{path.name} parses as JSON")
    check(bool(data.get("uid")), f"{path.name} has a dashboard uid")
    check(data.get("uid") not in uids, f"{path.name} uid is unique")
    uids.add(data.get("uid"))
    check(bool(data.get("title")), f"{path.name} has a title")
    panels = data.get("panels") or []
    check(bool(panels), f"{path.name} has panels")
    for panel in panels:
        check(panel.get("datasource", {}).get("uid") == "${datasource}",
              f"{path.name} panel {panel.get('id')} uses the datasource variable")
        for target in panel.get("targets") or []:
            check(bool(target.get("expr")),
                  f"{path.name} panel {panel.get('id')} target has an expr")

jobs_recovery = dashboards_dir / "nukelab-jobs-recovery.json"
check(jobs_recovery.is_file(), "nukelab-jobs-recovery.json is shipped")
if jobs_recovery.is_file():
    data = json.loads(jobs_recovery.read_text())
    check(data.get("uid") == "nukelab-jobs-recovery", "jobs-recovery uid matches filename")
    exprs = " ".join(
        target.get("expr", "")
        for panel in data.get("panels") or []
        for target in panel.get("targets") or []
    )
    for metric in (
        "nukelab_batch_jobs_queued",
        "nukelab_batch_jobs_active",
        "nukelab_batch_jobs_recovery_required",
        "nukelab_batch_jobs_cleanup_pending",
        "nukelab_operations_recovery_required",
        "nukelab_operations_stalled",
        "nukelab_worker_heartbeats",
        "nukelab_recovery_scan_last_success_timestamp_seconds",
        "celery_queue_length",
        "nukelab_backup_last_success",
    ):
        check(metric in exprs, f"jobs-recovery dashboard queries {metric}")

# --- Dashboard provider: read-only UI, NukeLab folder. ---
provider = (dashboards_dir / "dashboards.yml").read_text()
check(re.search(r"^    editable: false$", provider, re.M) is not None,
      "dashboard provider sets editable: false")
check(re.search(r"^    folder: 'NukeLab'$", provider, re.M) is not None,
      "dashboard provider sets the NukeLab folder")

# --- Prometheus scrape jobs vs alert job matchers. ---
prom_tpl = (root / "monitoring/prometheus/prometheus.yml.tpl").read_text()
jobs = set(re.findall(r"job_name:\s*'([^']+)'", prom_tpl))
# generate-prometheus-config.sh adds this job when PgBouncer is enabled.
generator = (root / "scripts/generate-prometheus-config.sh").read_text()
if "pgbouncer-exporter" in generator:
    jobs.add("pgbouncer-exporter")
check("nukelab-backend" in jobs, "prometheus.yml.tpl defines the nukelab-backend job")
check("celery-exporter" in jobs, "prometheus.yml.tpl defines the celery-exporter job")

rules_tpl = (root / "monitoring/prometheus/rules/nukelab.yml.tpl").read_text()
check('up{job=~".+"} == 0' in rules_tpl, "TargetDown covers all scrape jobs")
for job in sorted(set(re.findall(r'job="([^"]+)"', rules_tpl))):
    check(job in jobs, f"alert rules reference existing scrape job {job}")
check(rules_tpl.count("alert: NukeLabTargetDown") == 1, "exactly one NukeLabTargetDown rule")

expected_alerts = [
    "NukeLabHighErrorRate",
    "NukeLabHighLatency",
    "NukeLabTargetDown",
    "NukeLabContainerStatusLookupFailures",
    "NukeLabPostgresConnectionsHigh",
    "NukeLabRedisMemoryHigh",
    "NukeLabRedisMaxMemoryNotSet",
    "NukeLabFilesystemSpaceLow",
    "NukeLabPostgresDatabaseGrowth",
    "NukeLabCeleryQueueBacklog",
    "NukeLabRecoveryNoFreshWorkers",
    "NukeLabRecoveryWorkerHeartbeatsStale",
    "NukeLabRecoveryScanStale",
    "NukeLabOperationsRecoveryRequired",
    "NukeLabOperationsStalled",
    "NukeLabRegistryVerificationGaps",
    "NukeLabBatchJobsRecoveryRequired",
    "NukeLabBatchJobsCleanupPending",
    "NukeLabBackupStale",
]
for alert in expected_alerts:
    check(f"alert: {alert}" in rules_tpl, f"alert rule {alert} is defined")
check(rules_tpl.count("alert: NukeLabBatchJobsRecoveryRequired") == 1,
      "batch recovery alert is not duplicated")
check("nukelab_batch_jobs_recovery_required) > 0" in rules_tpl,
      "batch recovery alert queries the recovery_required gauge")
check("nukelab_batch_jobs_cleanup_pending) > 0" in rules_tpl,
      "batch cleanup alert queries the cleanup_pending gauge")
check("sum(celery_queue_length) > 100" in rules_tpl,
      "celery backlog alert queries celery_queue_length")
check("time() - nukelab_backup_last_success > 90000" in rules_tpl,
      "backup stale alert queries the backup gauge")

# --- Gauges referenced by rules exist in the backend collector. ---
collector = (root / "backend/app/services/recovery_metrics.py").read_text()
for metric in (
    "nukelab_batch_jobs_queued",
    "nukelab_batch_jobs_active",
    "nukelab_batch_jobs_recovery_required",
    "nukelab_batch_jobs_cleanup_pending",
    "nukelab_operations_recovery_required",
    "nukelab_operations_stalled",
    "nukelab_worker_heartbeats",
    "nukelab_recovery_scan_last_success_timestamp_seconds",
):
    check(f'"{metric}"' in collector, f"recovery_metrics.py publishes {metric}")

# --- Backup gauge producer (backup.sh) and scheduled units agree. ---
backup_sh = (root / "scripts/manage.d/backup.sh").read_text()
check("nukelab_backup_last_success $epoch" in backup_sh,
      "backup.sh emits the nukelab_backup_last_success textfile gauge")
check(".last-backup-success" in backup_sh, "backup.sh writes the success epoch file")
check("sha256sum -c" in backup_sh, "backup.sh self-checks the sha256 sidecar")
check("--retention-days" in backup_sh, "backup.sh supports --retention-days")

service = root / "scripts/systemd/nukelab-backup.service"
timer = root / "scripts/systemd/nukelab-backup.timer"
cron = root / "scripts/systemd/nukelab-backup.cron"
check(service.is_file(), "nukelab-backup.service is shipped")
check(timer.is_file(), "nukelab-backup.timer is shipped")
check(cron.is_file(), "nukelab-backup.cron is shipped")
if service.is_file():
    text = service.read_text()
    check("WorkingDirectory=/opt/nukelab" in text, "service sets the WorkingDirectory placeholder")
    check("./nukelabctl backup" in text or "nukelabctl backup --retention-days" in text,
          "service runs nukelabctl backup")
if timer.is_file():
    text = timer.read_text()
    check("OnCalendar=daily" in text, "timer runs daily")
    check("RandomizedDelaySec=" in text, "timer randomizes its delay")
    check("Unit=nukelab-backup.service" in text, "timer triggers the backup service")
if cron.is_file():
    check("nukelabctl backup" in cron.read_text(), "cron variant runs nukelabctl backup")

# --- Alertmanager critical route has an env-driven webhook. ---
alertmanager_tpl = (root / "monitoring/alertmanager/alertmanager.yml.tpl").read_text()
critical_block = alertmanager_tpl.split("- name: 'critical'", 1)
check(len(critical_block) == 2, "alertmanager defines a critical receiver")
if len(critical_block) == 2:
    check("webhook_configs:" in critical_block[1].split("- name: 'warning'", 1)[0],
          "critical receiver has webhook_configs alongside email")
check("${ALERTMANAGER_WEBHOOK_URL}" in alertmanager_tpl,
      "critical webhook URL comes from ALERTMANAGER_WEBHOOK_URL")

if failures:
    print(f"{len(failures)} monitoring config check(s) failed.", file=sys.stderr)
    sys.exit(1)
print("All monitoring config checks passed.")
PYEOF
