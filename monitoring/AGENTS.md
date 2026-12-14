# Monitoring

## Purpose

Observability stack configuration: Prometheus metrics, Grafana dashboards, Alertmanager routing, Jaeger tracing, and OpenTelemetry collector.

## Ownership

All files under `monitoring/`.

## Local Contracts

- Prometheus/Alertmanager configs and alert rules are authored as `*.yml.tpl` templates and rendered by scripts in `scripts/`.
  - Configs render to `*.generated.yml`.
  - Alert rules render to `prometheus/rules/nukelab.generated.yml`.
- `NODE_EXPORTER_ROOTFS_PATH` (default `/host`) must stay in sync between `.env`, `compose.monitoring.yml`, and `prometheus/rules/nukelab.yml.tpl`. The Grafana dashboard uses a `node_exporter_rootfs_path` constant variable for the same purpose.
- OTEL collector config lives in `otel/otel-collector.yml`.
- Jaeger config lives in `jaeger/jaeger.yml`.
- The `nukelab-recovery` rule group alerts on worker-heartbeat freshness, recovery-scan staleness, recovery-required/stalled operations, registry-verification gaps, and batch jobs in recovery/cleanup-pending (`nukelab_batch_jobs_*` gauges). The backend `/api/metrics` scrape republishes recovery gauges from durable rows plus the `recovery_scan_state` system setting; the Celery reconciler persists scan freshness so the alert works across processes.
- `NukeLabTargetDown` uses `up{job=~".+"} == 0` to cover every scrape job in `prometheus.yml.tpl` (backend, postgres/redis/node/celery exporters, and PgBouncer when enabled); do not add per-job duplicate target-down rules.
- `NukeLabCeleryQueueBacklog` sums `celery_queue_length` from the celery-exporter job. `NukeLabBackupStale` reads the host-written `nukelab_backup_last_success` textfile gauge (emitted only when `NUKELAB_BACKUP_STATUS_DIR` targets a node-exporter textfile directory); without that scrape the rule has no series and does not fire.
- Grafana dashboards are provisioned read-only (`editable: false`) in the `NukeLab` folder; edit the JSON files under `grafana/provisioning/dashboards/` in git. Shipped alerts are Prometheus rules in `prometheus/rules/nukelab.yml.tpl`, never Grafana-side UI rules. The Alertmanager critical receiver posts to both email and the env-driven `ALERTMANAGER_WEBHOOK_URL` webhook.

## Work Guidance

- Edit `*.yml.tpl` files, then regenerate generated configs and rules; do not hand-edit `*.generated.yml` or `prometheus/rules/nukelab.yml`.
- Add or update alert rules in `prometheus/rules/nukelab.yml.tpl`; guard expressions against division-by-zero and missing labels.
- Keep OTEL collector config aligned with backend tracing instrumentation in `backend/app/core/tracing.py`.
- Dashboard provisioning and datasource config are owned by Grafana files in `grafana/`.

## Verification

```bash
./nukelabctl lint shell   # validates generation scripts
# Regenerate configs and review generated output:
./scripts/generate-prometheus-config.sh
./scripts/generate-alertmanager-config.sh
# Hermetic dashboard/rule/unit validation:
./scripts/tests/run.sh test_monitoring_configs
```

## Child NAD Index

- None
