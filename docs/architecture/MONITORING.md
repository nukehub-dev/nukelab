# NukeLab Monitoring & Observability

NukeLab ships with an optional Prometheus + Grafana observability stack. It is
designed to replace high-volume DB request-metrics writes with a scrapable
metrics pipeline, making load tests and production monitoring cheaper and
faster.

---

## Quick Start

1. Copy and edit your environment file:

   ```bash
   cp .env.example .env
   ```

2. Enable monitoring in `.env`:

   ```env
   PROMETHEUS_ENABLED=true
   GRAFANA_ENABLED=true
   REQUEST_METRICS_STORE=prometheus   # or "both" to keep DB metrics too
   ```

3. Start the stack. `nukelabctl` auto-detects the monitoring overlay:

   ```bash
   ./nukelabctl start
   ```

   Or explicitly:

   ```bash
   ./nukelabctl start --overlay compose.monitoring.yml
   ```

4. Open the UIs:

   | Service     | URL                                  | Access |
   |-------------|--------------------------------------|--------|
   | Prometheus  | <http://localhost:8080/prometheus>    | Admin ForwardAuth |
   | Grafana     | <http://localhost:8080/grafana>       | Admin ForwardAuth; Grafana's own login form is disabled |
   | Alertmanager| <http://localhost:8080/alertmanager>  | Admin ForwardAuth (when enabled) |

---

## Architecture

```
+-------------+  scrape  +-------------+  query  +---------+
|  FastAPI    |--------->|  Prometheus |<--------| Grafana |
| /api/metrics|   15s    |   :9090     |         |  :3001  |
+-------------+          +-------------+         +---------+
        ^                        ^
        | scrape                 | scrape
        v                        v
+-------------+          +-------------+
| postgres-   |          | redis-      |
| exporter    |          | exporter    |
+-------------+          +-------------+
        ^
        | scrape
        v
+-------------+
| node-       |
| exporter    |
+-------------+
```

`node-exporter` is included for host-level metrics such as filesystem usage,
which underpins storage alerts and the admin dashboard storage summary.

When `PGBOUNCER_ENABLED=true`, `nukelabctl` also adds the PgBouncer exporter
overlay (`compose.monitoring-pgbouncer.yml`).

---

## Backend Metrics

The backend exposes application-level metrics at `/api/metrics` when
`PROMETHEUS_ENABLED=true`.

| Metric | Type | Labels | Description |
|--------|------|--------|-------------|
| `nukelab_http_requests_total` | Counter | `method`, `path`, `status_code` | Total HTTP requests |
| `nukelab_http_request_duration_seconds` | Histogram | `method`, `path` | Request latency distribution |
| `nukelab_active_websocket_connections` | Gauge | — | Current WebSocket connections |
| `nukelab_redis_cache_hits_total` | Counter | — | Redis cache hits |
| `nukelab_redis_cache_misses_total` | Counter | — | Redis cache misses |
| `nukelab_users_total` | Gauge | — | Registered users |
| `nukelab_servers_total` | Gauge | `status` | Servers by status |
| `nukelab_nuke_balance_total` | Gauge | — | Total NUKE balance across users |
| `nukelab_container_status_lookup_failures_total` | Counter | — | Runtime status lookups that could not determine container state |

Business gauges (`users_total`, `servers_total`, `nuke_balance_total`) are
refreshed every 60 seconds by the Celery Beat task
`update-prometheus-business-metrics`.

### Recovery and operations metrics

The same scrape publishes bounded recovery gauges. Label sets are fixed to
worker state, operation kind, registry policy, and scan result; user, server,
operation, image, and executor identifiers are never labels.

| Metric group | Examples | Meaning |
|---|---|---|
| Worker freshness | `nukelab_workers_registered`, `nukelab_worker_heartbeats{state}`, `nukelab_worker_heartbeat_age_seconds` | Process-lifetime heartbeat rows and the age of the most recent heartbeat |
| Operation health | `nukelab_operations_active{kind}`, `nukelab_operations_recovery_required{kind}`, `nukelab_operations_stalled{kind}` | Active launch/backup/restore work, proof-blocked work, and stale operation heartbeats |
| Recovery scan | `nukelab_recovery_scan_last_success_timestamp_seconds`, `nukelab_recovery_scan_duration_seconds`, `nukelab_recovery_scan_last_report{result}` | Last error-free scan, its duration, and scanned/finalized/deferred/errors counters |
| Registry verification | `nukelab_registry_verification_policy{policy}`, `nukelab_registry_local_only_revisions`, `nukelab_registry_templates_without_verified_revision` | Active policy and coverage gaps in verified revisions |
| Batch jobs | `nukelab_batch_jobs_queued`, `nukelab_batch_jobs_active`, `nukelab_batch_jobs_recovery_required`, `nukelab_batch_jobs_cleanup_pending` | Queued/active batch jobs, jobs whose runtime outcome needs operator inspection, and terminal jobs still awaiting container cleanup |

The reconciler runs in the Celery process, but `/api/metrics` is served by the
backend. Scan freshness and counters are therefore persisted in the bounded
`recovery_scan_state` system setting, and the backend scrape republishes them so
the gauges are visible across processes.

The `nukelab-recovery` alert group covers missing fresh workers, stale worker
heartbeats, stale recovery scans, long-standing recovery-required or stalled
operations, registry-verification gaps, and batch jobs stuck in
`recovery_required` or awaiting cleanup. These alerts are inspection triggers,
not automatic cleanup: follow the recovery investigation flow in
[OPERATIONS.md](../operations/OPERATIONS.md#113-investigating-uncertain-work)
and never release a reservation from an alert alone.

---

## Grafana Dashboards

Three dashboards are provisioned automatically under the **NukeLab** folder.
The dashboard provider is read-only (`editable: false`): change dashboards by
editing the JSON files under `monitoring/grafana/provisioning/dashboards/` in
git, not in the Grafana UI.

- **NukeLab API Performance** (`nukelab-api`)
  RPS, error rate, p50/p95/p99 latency, status-code breakdown, top slowest
  endpoints, WebSocket connections, Redis cache hit ratio.

- **NukeLab Infrastructure** (`nukelab-infrastructure`)
  Backend memory, Postgres connections/transactions/database size, Redis
  memory/clients, volume filesystem usage, business metrics, Celery throughput.

- **NukeLab Jobs & Recovery** (`nukelab-jobs-recovery`)
  Batch job queued/active/recovery-required/cleanup-pending gauges, recovery
  operations by kind, worker heartbeats by state, recovery-scan freshness,
  Celery queue depth, and database-backup freshness.

They appear under *Dashboards → Browse* after Grafana starts.

---

## Admin Health Service Cards

The admin health page (`/admin/health`) enriches the Database and Redis
service cards with the current Postgres database size and Redis used/max
memory. Volume filesystem usage is already shown in the System Resources
section above it. Data comes from `/api/admin/health/monitoring`. For charts,
history, and alerting, use Grafana.

---

## Distributed Tracing (OpenTelemetry + Jaeger)

NukeLab supports end-to-end distributed tracing across FastAPI, Celery,
SQLAlchemy, and Redis via OpenTelemetry. Traces are exported in OTLP format to
an OpenTelemetry Collector, which forwards them to Jaeger for visualization.
Tracing is **disabled by default** to avoid runtime overhead.

### Enable tracing

```env
TRACING_ENABLED=true
OTEL_TRACES_ENABLED=true
```

`nukelabctl` auto-injects `compose.tracing.yml` when `TRACING_ENABLED=true`.

### Architecture

```
+----------+  OTLP/gRPC   +---------------+  OTLP/gRPC   +---------+
| FastAPI  |------------->| OTel Collector|------------->| Jaeger  |
| Celery   |              | :4317 / :4318 |              | :16686  |
+----------+              +---------------+              +---------+
                                                               |
                                                               v
                                                         +---------+
                                                         | Grafana |
                                                         | (Jaeger |
                                                         |  ds)    |
                                                         +---------+
```

### Access the UIs

| Service | URL                     | Notes |
|---------|-------------------------|-------|
| Jaeger  | <http://localhost:8080/jaeger> | Traefik ForwardAuth (admin login) |
| Grafana | <http://localhost:8080/grafana> | Admin ForwardAuth; Jaeger datasource provisioned automatically |

### Trace context propagation

- HTTP requests receive a `traceparent` response header when tracing is active.
- The existing `X-Correlation-ID` header continues to work; when no explicit
  correlation ID is provided, the OTel trace ID is used for log correlation.
- Celery tasks inherit the producer's trace context automatically.

### PII policy

Only `enduser.id` and `enduser.role` are attached to spans, matching the
existing Sentry scrubbing policy. Usernames and emails are never included in
trace attributes.

### Production alternatives

Replace the Jaeger exporter in `monitoring/otel/otel-collector.yml` with any
OTLP-compatible backend (Grafana Tempo, AWS X-Ray, Datadog, Honeycomb, etc.).
No application changes are required.

---

## Controlling Request Metrics Storage

The `REQUEST_METRICS_STORE` setting controls where per-request telemetry goes:

| Value | Behavior |
|-------|----------|
| `db` | Write to the Postgres `request_metrics` table only |
| `prometheus` | Export to `/api/metrics` only; DB table does not grow |
| `both` | Write to both Postgres and Prometheus (default) |

For large load tests, use `prometheus` to avoid the 6M+ row table growth that
skewed earlier benchmarks.

---

## Configuration Reference

| Environment variable | Default | Description |
|----------------------|---------|-------------|
| `PROMETHEUS_ENABLED` | `false` | Enable `/api/metrics` and the Prometheus overlay |
| `PROMETHEUS_RETENTION_TIME` | `15d` | TSDB retention |
| `PROMETHEUS_EXTERNAL_URL` | `http://localhost:8080/prometheus` | Prometheus external URL behind Traefik |
| `GRAFANA_ENABLED` | `false` | Enable the Grafana overlay |
| `GRAFANA_ROOT_URL` | `http://localhost:8080/grafana` | Grafana root URL behind Traefik |
| `ALERTMANAGER_ENABLED` | `false` | Enable the Alertmanager overlay |
| `ALERTMANAGER_EXTERNAL_URL` | `http://localhost:8080/alertmanager` | Alertmanager external URL behind Traefik |
| `REQUEST_METRICS_ENABLED` | `true` | Enable the request metrics middleware |
| `REQUEST_METRICS_STORE` | `both` | `db` \| `prometheus` \| `both` |

---

## Verifying the Stack

1. Check the Prometheus targets page through Traefik:
   <http://localhost:8080/prometheus/targets>
   `nukelab-backend` should be **UP**.

2. Query the metrics endpoint from inside the backend container (external
   `/api/metrics` is protected by admin ForwardAuth):

   ```bash
   ./nukelabctl exec backend curl -s http://localhost:8000/api/metrics \
     | grep nukelab_http_requests_total
   ```

3. Run a load test and watch the dashboards:

   ```bash
   ./scripts/run-load-tests.sh baseline
   ```

---

## Adding Alerts

Shipped alerts are **Prometheus rules**, not Grafana UI rules. Add or change
alerts in `monitoring/prometheus/rules/nukelab.yml.tpl`, then regenerate with
`./scripts/generate-prometheus-config.sh` (or restart via `nukelabctl`, which
regenerates configs automatically). Do not hand-edit the generated
`nukelab.generated.yml`. Grafana is used for dashboards only: its dashboard
provider is read-only (`editable: false`), and no Grafana-side alert rules are
provisioned — Alertmanager receives every alert Prometheus fires.

Two shipped rules illustrate the patterns:

- **High error rate** (`NukeLabHighErrorRate`):
  `sum(rate(nukelab_http_requests_total{status_code=~"5.."}[5m])) /
  sum(rate(nukelab_http_requests_total[5m])) > 0.05` for 2 minutes.

- **High p99 latency** (`NukeLabHighLatency`):
  `histogram_quantile(0.99, sum(rate(...) by (le))) > 1.0` over all
  non-server paths plus every GET — server *write* endpoints
  (create/update/delete/start/stop/restart) are excluded because they
  legitimately take seconds waiting on the container runtime and readiness
  probes. The method-aware filter keeps the busy server-list GET in the SLI.

Guard new expressions against division by zero and missing series (for
example, a `> 0` denominator guard or an explicit label filter), and keep
label sets bounded — never add user, server, operation, or image identifiers
as labels.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---------|--------------|-----|
| `nukelab-backend` target DOWN in Prometheus | `PROMETHEUS_ENABLED=false` or backend not on `nukelab-network` | Enable in `.env` and restart |
| No data in Grafana dashboards | Prometheus not reachable | Check the internal `prometheus:9090` datasource and overlay status |
| `request_metrics` table still growing | `REQUEST_METRICS_STORE=both` or `db` | Set to `prometheus` for load tests |
| Grafana dashboards missing | Provisioning path incorrect | Verify `monitoring/grafana/provisioning` is mounted read-only |

---

## Security

### 1. Protect the `/api/metrics` endpoint

Prometheus scrapes the backend directly over `nukelab-network`; external
`/api/metrics` access is protected by the Traefik `monitoring-auth@file`
middleware (admin ForwardAuth). The application endpoint itself has no bearer
token check. Do not expose the backend container port directly.

### 2. Secure Grafana

- Grafana is behind Traefik and uses ForwardAuth; its own login form and basic
  auth are disabled.
- Put the Traefik entrypoint behind HTTPS in production.
- Disable public sign-ups (`GF_USERS_ALLOW_SIGN_UP=false` is already set).

### 3. Prometheus UI

Prometheus is exposed only through `/prometheus` behind admin ForwardAuth. Do
not publish its container port directly.

---

## Alertmanager (Optional)

Enable Alertmanager for notifications:

```env
ALERTMANAGER_ENABLED=true
```

Then restart:

```bash
./nukelabctl start
```

Alertmanager is available at `http://localhost:8080/alertmanager` behind admin
ForwardAuth.

The generated config (`monitoring/alertmanager/alertmanager.generated.yml`) is
produced from `monitoring/alertmanager/alertmanager.yml.tpl` by `nukelabctl`.
Adjust environment variables (e.g., `ALERTMANAGER_EMAIL_TO`, `SMTP_*`) or edit
the template to change receivers (Slack, PagerDuty, email, Discord, etc.).
The critical route fans out to both email and a webhook POST to
`ALERTMANAGER_WEBHOOK_URL` (set it to your paging/chat bridge); point it at a
real endpoint before relying on webhook delivery.

Included alert rules (19 shipped rules) live in `monitoring/prometheus/rules/nukelab.generated.yml`, generated from `monitoring/prometheus/rules/nukelab.yml.tpl` by `scripts/generate-prometheus-config.sh`. Separately, the application itself emits signed system webhooks for job/server/recovery/alert events to admin-configured endpoints (`/admin/webhooks`) — an application-integration surface, distinct from this Alertmanager paging webhook. Edit the template and run `./scripts/generate-prometheus-config.sh` (or `./nukelabctl start`, which regenerates configs automatically) rather than editing the generated file directly.

| Alert | Trigger |
|-------|---------|
| `NukeLabHighErrorRate` | 5xx rate > 5% for 2 minutes |
| `NukeLabHighLatency` | p99 latency > 1s for 3 minutes (excludes server write endpoints — create/update/delete/start/stop/restart wait on the container runtime; read endpoints stay in the SLI) |
| `NukeLabTargetDown` | any scrape target (`up{job=~".+"} == 0`, covering backend/postgres/redis/node/celery/pgbouncer jobs) down for 1 minute |
| `NukeLabContainerStatusLookupFailures` | container runtime status lookups failing for 2 minutes (servers could appear stopped while still running) |
| `NukeLabPostgresConnectionsHigh` | Postgres connections > 80% of max for 5 minutes |
| `NukeLabRedisMemoryHigh` | Redis memory > 85% of max for 5 minutes |
| `NukeLabRedisMaxMemoryNotSet` | Redis has no `maxmemory` limit configured for 5 minutes |
| `NukeLabFilesystemSpaceLow` | Host filesystem backing Postgres/Redis/volumes > 80% full for 5 minutes |
| `NukeLabPostgresDatabaseGrowth` | Postgres database predicted to exceed 80% of the backing filesystem within 24 hours, sustained for 15 minutes |
| `NukeLabCeleryQueueBacklog` | `sum(celery_queue_length) > 100` for 15 minutes |
| `NukeLabRecoveryNoFreshWorkers` | no fresh worker heartbeats while executors are registered, for 2 minutes |
| `NukeLabRecoveryWorkerHeartbeatsStale` | any stale worker heartbeat for 5 minutes |
| `NukeLabRecoveryScanStale` | no error-free recovery scan within two scan intervals, for 1 minute |
| `NukeLabOperationsRecoveryRequired` | active operations requiring recovery for 15 minutes |
| `NukeLabOperationsStalled` | active operations with a stale operation heartbeat for 10 minutes |
| `NukeLabRegistryVerificationGaps` | local-only/unverified registry coverage gaps under the active policy, for 15 minutes |
| `NukeLabBatchJobsRecoveryRequired` | `nukelab_batch_jobs_recovery_required > 0` for 15 minutes |
| `NukeLabBatchJobsCleanupPending` | `nukelab_batch_jobs_cleanup_pending > 0` for 30 minutes |
| `NukeLabBackupStale` | `time() - nukelab_backup_last_success > 90000` (25h) for 5 minutes; requires the node-exporter textfile collector to scrape the gauge `./nukelabctl backup` writes when `NUKELAB_BACKUP_STATUS_DIR` is set — without it the rule has no series and does not fire |

---

## Path to k3s / Kubernetes

The compose-based stack is intentionally simple for single-host deployments.
When you move to k3s, the same instrumentation works without changes:

1. Keep the `/api/metrics` endpoint and `prometheus-client` metrics in the app.
2. Replace the compose monitoring overlay with **kube-prometheus-stack**
   (Prometheus Operator).
3. Add a `ServiceMonitor` that scrapes the backend service on `/api/metrics`.
4. Re-use the dashboard JSON files by importing them into Grafana or mounting
   them as ConfigMaps. Update the `node_exporter_rootfs_path` dashboard
   constant and the PromQL regex in the `PrometheusRule` CRD to match the
   node-exporter `--path.rootfs` setting in the cluster.
5. Move alert rules from `monitoring/prometheus/rules/nukelab.yml.tpl` into
   PrometheusRule CRDs.

### Reusable assets for k3s

| Compose asset | k3s equivalent |
|---------------|----------------|
| `compose.monitoring.yml` | `kube-prometheus-stack` Helm chart |
| `compose.alertmanager.yml` | Alertmanager managed by the Operator |
| `monitoring/prometheus/prometheus.yml.tpl` | `ServiceMonitor` + `Prometheus` CRD |
| `monitoring/prometheus/rules/nukelab.yml.tpl` | `PrometheusRule` CRD |
| `monitoring/grafana/provisioning/dashboards/*.json` | Grafana dashboard ConfigMap |
| Network policy + admin ForwardAuth | Network policies or `ServiceMonitor` auth (no application scrape token) |

For high-availability and long-term retention, add `remote_write` to
Thanos, Mimir, Cortex, or Grafana Cloud.

---

## Backup & Retention

Prometheus stores TSDB data in the `nukelab-prometheus-data` volume. Grafana
stores dashboards, users, and annotations in `nukelab-grafana-data`.

Back up both volumes regularly:

```bash
podman volume export nukelab-prometheus-data -o prometheus-backup.tar
podman volume export nukelab-grafana-data -o grafana-backup.tar
```

Control retention with:

```env
PROMETHEUS_RETENTION_TIME=30d
```

For longer retention or multi-node storage, use `remote_write` to external
object storage.
