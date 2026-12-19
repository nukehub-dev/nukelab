# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import os
import uuid
from typing import Any, Literal
from urllib.parse import urlparse, urlunparse

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings

from app.version import __version__


class Settings(BaseSettings):
    app_name: str = "NukeLab"
    app_env: str = "development"
    app_debug: bool = True
    app_url: str = "http://localhost:8000"
    public_url: str = "http://localhost:8080"
    frontend_url: str = ""  # Defaults to public_url if not set
    app_timezone: str = "UTC"

    # Platform version. Defaults to the checked-in fallback in app/version.py;
    # CI image builds inject APP_VERSION (from scripts/ci-version.sh) so
    # containers report the exact image tag (e.g. 2.1.0, main, pr-42).
    app_version: str = __version__

    maintenance_mode: bool = False
    maintenance_message: str = "System under maintenance"

    # Legacy shared secret: now used only by app.core.token_encryption for
    # encrypting OAuth refresh tokens. User access tokens are signed with
    # asymmetric EdDSA keys (see user_auth_* below).
    jwt_secret: str = "change-me"
    jwt_expire_minutes: int = 15
    jwt_refresh_expire_days: int = 7

    session_secret: str = "change-me"
    session_max_age: int = 86400
    session_secure: bool = False
    session_httponly: bool = True
    session_samesite: str = "lax"

    csrf_protection_enabled: bool = True

    cors_origins: str = "http://localhost:3000,http://localhost:5173,http://localhost:8000"
    cors_allow_credentials: bool = True
    cors_max_age: int = 600  # seconds to cache preflight responses

    # Request size limits (bytes)
    max_request_body_size: int = 10 * 1024 * 1024  # 10 MB default
    max_upload_size: int = 100 * 1024 * 1024  # 100 MB for file uploads

    # -------------------------------------------------------------------------
    # Rate Limiting — Two-Layer Architecture
    #   Layer 1 (Traefik): DDoS protection only — very high per-IP thresholds
    #   Layer 2 (FastAPI + Redis): Per-user throttling by JWT identity
    # -------------------------------------------------------------------------
    rate_limit_enabled: bool = True

    # Request metrics middleware writes every request to the DB for observability.
    # Disable during load tests to avoid DB write pressure skewing results.
    request_metrics_enabled: bool = True

    # Where to store request metrics: "db", "prometheus", or "both".
    # "prometheus" removes DB write pressure; "both" keeps backward compatibility.
    request_metrics_store: str = "both"

    # Prometheus metrics export (used by /api/metrics endpoint)
    prometheus_enabled: bool = False
    prometheus_multiproc_dir: str | None = None

    # Per-user tier limits (requests per minute, per user ID from JWT)
    rate_limit_guest_rpm: int = 30
    rate_limit_user_rpm: int = 120
    rate_limit_support_rpm: int = 300
    rate_limit_moderator_rpm: int = 300
    rate_limit_admin_rpm: int = 600
    rate_limit_super_admin_rpm: int = 3000

    # Auth endpoint limits (IP-based via slowapi — for unauthenticated routes)
    rate_limit_auth_login_rpm: int = 10
    rate_limit_auth_register_rpm: int = 5
    rate_limit_auth_refresh_rpm: int = 10

    # Strict endpoint limits (per-user, half of general tier)
    rate_limit_strict_multiplier: float = 0.5

    # WebSocket rate limits
    rate_limit_websocket_cpm: int = 30  # Connections per minute
    rate_limit_websocket_msg_rpm: int = 120  # Messages per minute per connection

    # Redis window configuration (seconds)
    rate_limit_window_seconds: int = 60
    rate_limit_bucket_ttl_multiplier: int = 2

    auth_mode: str = "local"  # local | oauth | both
    local_auth_bcrypt_rounds: int = 12

    dev_mode: bool = True
    dev_admin_user: str = "admin"
    dev_admin_password: str = "admin123"

    oauth_provider_name: str = ""
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    oauth_discovery_url: str = ""
    oauth_authorize_url: str = ""
    oauth_token_url: str = ""
    oauth_userdata_url: str = ""
    oauth_logout_url: str = ""
    oauth_profile_url: str = ""
    oauth_callback_url: str = ""
    oauth_scope: str = "openid profile email"
    oauth_username_claim: str = "preferred_username"
    oauth_email_claim: str = "email"
    oauth_name_claim: str = "name"
    oauth_picture_claim: str = "picture"
    oauth_pkce_enabled: bool = True
    # Expected ID-token issuer / JWKS endpoint when discovery is unavailable.
    # Discovered values from the OIDC discovery document take precedence.
    oauth_issuer: str = ""
    oauth_jwks_url: str = ""

    password_reset_token_ttl_hours: int = 1
    email_verification_token_ttl_hours: int = 24

    # TOTP two-factor authentication. Voluntary by default. When true,
    # password logins for users holding ADMIN_ACCESS who have not confirmed
    # TOTP enrollment receive a setup-required pending challenge instead of
    # a session; enrollment+confirmation through that pending token issues
    # the session, so existing admins are never hard-locked out (they can
    # always re-login with their password and enroll). Login-path only.
    auth_require_2fa_for_admins: bool = False
    auth_2fa_pending_token_minutes: int = Field(default=5, gt=0)

    # Database connection components
    database_user: str = "nukelab"
    database_password: str = "nukelab123"
    database_name: str = "nukelab"
    database_host: str = "postgres"
    database_port: int = 5432
    database_url: str = ""  # Optional override; derived from components if empty

    pgbouncer_enabled: bool = False
    database_pgbouncer_url: str = ""  # Optional override; default derived from database_url
    database_pool_size: int = 10
    database_pool_max_overflow: int = 10
    database_pool_timeout: int = 30
    database_pool_recycle: int = 3600  # Recycle connections after 1 hour (seconds)
    database_pool_pre_ping: bool = True  # Validate connections before checkout
    database_query_timeout_seconds: int = 30  # asyncpg command_timeout (seconds)
    database_echo: bool = False

    # When false, skip SQLAlchemy Base.metadata.create_all() on startup.
    # Recommended for production: run Alembic migrations (./nukelabctl db-migrate)
    # instead of relying on auto-create.
    auto_create_tables: bool = True

    # Schema-compatibility guard. "auto" refuses to start in production when
    # the DB Alembic revision is newer than the revisions known to this image,
    # and warns in other environments. "enforce" always refuses. "off" disables
    # the guard (still logs at debug level during startup).
    db_schema_guard: str = "auto"

    # Observability — Query Performance Monitoring
    observability_slow_query_threshold_ms: int = 100
    observability_pg_stat_statements_enabled: bool = True

    redis_url: str = "redis://redis:6379/0"
    redis_password: str = ""
    redis_db: int = 0

    docker_socket: str = "/var/run/docker.sock"
    docker_network: str = "nukelab-network"
    docker_registry: str = ""
    docker_pull_policy: str = "if-not-present"
    volume_storage_path: str = ""

    # Registry verification (digest trust). The code default is "off" so an
    # existing deployment without the key keeps pre-registry launch behavior;
    # .env.example selects "prefer" for new installations. "require" fails
    # closed when an approved reference cannot be verified.
    registry_verification_policy: Literal["off", "prefer", "require"] = "off"
    registry_pull_policy: Literal["on_demand", "preload_only"] = "on_demand"
    # Optional comma-separated registry host allowlist. Empty permits public
    # HTTPS registries that pass the SSRF checks; private/loopback hosts need
    # an explicit entry, including a separate token-service host when present.
    registry_allowed_hosts: str = ""
    # Optional Docker config.json-compatible credentials file for verification.
    # Empty means anonymous resolution. Runtime image pulls use the container
    # runtime's own credentials, not this file.
    registry_credentials_file: str = ""

    # Volume file browser transfers. Uploads stream to a temporary file in
    # the destination folder and are renamed into place, so a failed upload
    # never leaves a partial file visible. Folder downloads are built as a
    # bounded tar.gz snapshot before the response streams. The request-size
    # middleware allows the upload route (only) up to the upload cap.
    volume_file_upload_max_bytes: int = Field(default=100 * 1024 * 1024, gt=0)
    volume_folder_download_max_entries: int = Field(default=10000, gt=0)
    volume_folder_download_max_bytes: int = Field(default=512 * 1024 * 1024, gt=0)

    volume_backup_storage_path: str = ""
    volume_backup_host_path: str = ""
    volume_backup_helper_image: str = "nukelab-volume-helper:latest"
    volume_backup_retention_days: int = Field(default=30, gt=0)
    volume_backup_max_per_volume: int = Field(default=20, gt=0)
    volume_backup_max_owner_bytes: int = Field(default=100 * 1024**3, gt=0)
    volume_backup_max_total_bytes: int = Field(default=1024**4, gt=0)
    volume_backup_max_logical_bytes: int = Field(default=64 * 1024**3, gt=0)
    volume_backup_max_members: int = Field(default=100000, gt=0)
    volume_backup_timeout_seconds: int = Field(default=1800, gt=0)

    # Container runtime driver ("docker" covers Docker and Podman via the
    # Docker-compatible API; "kubernetes" is reserved for a future k3s driver).
    container_runtime: str = "docker"

    # NVIDIA GPU support. Requires an NVIDIA driver, nvidia-container-toolkit,
    # and (for Podman) a CDI spec on the host.
    gpu_enabled: bool = False
    gpu_cdi_device: str = "nvidia.com/gpu=all"
    # Optional exclusive GPU device pool: comma-separated CDI device names
    # (e.g. "nvidia.com/gpu=0,nvidia.com/gpu=1"). When set, each unit of a
    # plan's gpu_limit exclusively reserves one device per server. When empty,
    # gpu_cdi_device is used as-is for every GPU server (shared legacy mode).
    gpu_devices: str = ""

    # Allocatable budgets, independent of instantaneous host telemetry.
    resource_pool_cpu: float = Field(default=34.0, gt=0, allow_inf_nan=False)
    resource_pool_memory_mib: int = Field(default=68 * 1024, gt=0)
    resource_pool_disk_mib: int = Field(default=2000 * 1024, gt=0)
    server_launch_timeout_seconds: int = Field(default=1800, gt=0)
    queue_dispatch_batch_size: int = Field(default=20, ge=1, le=100)
    queue_tick_seconds: int = Field(default=30, gt=0)
    queue_timeout_seconds: int = Field(default=3600, gt=0)
    queue_max_pending_per_owner: int = Field(default=5, gt=0)
    queue_max_pending_total: int = Field(default=500, gt=0)
    # Optional aging promotion for long-waiting queue entries, computed at
    # scan/read time from requested_at (no persisted priority change). Disabled
    # by default so dispatch ordering stays exactly FIFO within stored priority.
    queue_aging_enabled: bool = False
    queue_aging_interval_minutes: int = Field(default=60, gt=0)
    queue_aging_bonus_per_interval: int = Field(default=1, ge=0)
    queue_aging_max_bonus: int = Field(default=5, ge=0)

    # Single-run batch jobs. Submission is disabled by default until an operator
    # enables a pilot cohort; zero-cost plans always work.
    batch_jobs_submission_enabled: bool = False
    # Gate for nonzero-cost plans. Paid submissions create one spendable-credit
    # hold for the maximum runtime and settle actual usage with a refund.
    batch_jobs_allow_paid_plans: bool = False
    # Optional operator-approved pilot cohort. Empty means the permission grant
    # (jobs:write_own) defines eligibility. Nonempty lists are validated at startup.
    batch_jobs_allowed_user_ids: str = ""
    batch_jobs_max_active_per_owner: int = Field(default=1, gt=0)
    batch_jobs_max_queued_per_owner: int = Field(default=3, gt=0)
    batch_jobs_default_runtime_seconds: int = Field(default=1800, gt=0)
    batch_jobs_max_runtime_seconds: int = Field(default=7200, gt=0)
    batch_jobs_queue_ttl_seconds: int = Field(default=86400, gt=0)
    batch_jobs_max_argv_items: int = Field(default=64, gt=0)
    batch_jobs_max_input_bytes: int = Field(default=16384, gt=0)
    batch_jobs_log_tail_bytes: int = Field(default=262144, gt=0)
    batch_jobs_log_retention_seconds: int = Field(default=604800, gt=0)
    batch_jobs_log_purge_interval_seconds: int = Field(default=3600, gt=0)
    batch_jobs_log_purge_batch_size: int = Field(default=100, ge=1, le=1000)
    # Publish-time storage enforcement gate. The default keeps the existing
    # dev/test pilot behavior: resource limits are advertised as configured,
    # while capabilities truthfully report whether the kernel enforces them.
    # Set true only when the volume storage path is on XFS mounted with
    # prjquota/pquota and xfs_quota is usable; submission, capabilities and
    # admission then fail closed with `storage_limits_unenforced` otherwise.
    batch_jobs_require_storage_enforcement: bool = False
    # Scoped workload secrets pilot (off by default). Requires explicit
    # workload-secret encryption keys; never derived from other secrets.
    batch_jobs_secrets_enabled: bool = False
    # Comma-separated ``key_id:base64-32-byte-key`` pairs. The first entry is
    # the current encryption key; remaining entries form the decrypt keyring.
    workload_secret_encryption_keys: str = ""

    # Batch admission/runtime controls. The fleet cap counts active reservations
    # across owners; zero means unlimited. Interval and batch bounds keep
    # dispatch/monitor/recovery scans bounded and heartbeats observable.
    batch_jobs_max_active_fleet: int = Field(default=5, ge=0)
    batch_jobs_heartbeat_stale_seconds: int = Field(default=90, gt=0)
    batch_jobs_stop_timeout_seconds: int = Field(default=30, gt=0)
    batch_jobs_monitor_batch_size: int = Field(default=20, ge=1, le=200)
    batch_jobs_dispatch_batch_size: int = Field(default=10, ge=1, le=100)
    batch_jobs_dispatch_interval_seconds: int = Field(default=5, gt=0)
    batch_jobs_monitor_interval_seconds: int = Field(default=10, gt=0)
    batch_jobs_recovery_interval_seconds: int = Field(default=30, gt=0)
    batch_jobs_recovery_batch_size: int = Field(default=50, ge=1, le=500)
    batch_jobs_pids_limit: int = Field(default=256, ge=1, le=8192)
    batch_jobs_tmpfs_bytes: int = Field(default=67108864, ge=1, le=1024**3)
    # Retry chains and parameter sweeps. A retry policy may request at most
    # batch_jobs_retry_max_attempts total attempts (the first attempt plus
    # respawns); backoff delays are capped exponentials bounded by
    # batch_jobs_retry_max_backoff_seconds. The worst-case authorized credits
    # for one root chain (per-attempt hold times attempts) must fit under
    # batch_jobs_retry_max_total_credits_per_root at submission. Sweeps are
    # bounded by batch_jobs_sweep_max_children and still count every child
    # against the per-owner queued/active caps.
    batch_jobs_retry_max_attempts: int = Field(default=5, ge=1, le=5)
    batch_jobs_retry_default_backoff_seconds: int = Field(default=60, ge=0, le=86400)
    batch_jobs_retry_max_backoff_seconds: int = Field(default=3600, ge=0, le=86400)
    batch_jobs_retry_max_total_credits_per_root: int = Field(default=100000, gt=0)
    batch_jobs_retry_spawn_interval_seconds: int = Field(default=30, gt=0)
    batch_jobs_retry_spawn_batch_size: int = Field(default=50, ge=1, le=500)
    batch_jobs_sweep_max_children: int = Field(default=20, ge=1, le=100)

    # Worker/executor liveness. A heartbeat older than the stale threshold is
    # only an observation; it never proves termination or authorizes takeover.
    worker_heartbeat_interval_seconds: int = Field(default=5, gt=0)
    worker_heartbeat_stale_seconds: int = Field(default=20, gt=0)

    # Operation heartbeat refreshes only while the fenced operation row stays
    # active. A stale operation heartbeat is an inspection trigger and never
    # proves termination or authorizes a reservation release.
    operation_heartbeat_interval_seconds: int = Field(default=10, gt=0)
    operation_heartbeat_stale_seconds: int = Field(default=90, gt=0)

    # Crash-recovery scan cadence and bounds. The scanner inspects; it does not
    # release reservations from age or heartbeat absence alone.
    recovery_scan_interval_seconds: int = Field(default=30, gt=0)
    recovery_initial_delay_seconds: int = Field(default=60, gt=0)
    recovery_prepared_grace_seconds: int = Field(default=60, gt=0)
    recovery_scan_batch_size: int = Field(default=200, gt=0)
    recovery_stall_warning_seconds: int = Field(default=300, gt=0)
    recovery_legacy_drain_confirmed: bool = False

    @property
    def batch_jobs_allowed_user_id_set(self) -> set[uuid.UUID]:
        return self._parse_batch_job_cohort(self.batch_jobs_allowed_user_ids)

    @staticmethod
    def _parse_batch_job_cohort(value: str) -> set[uuid.UUID]:
        if not value.strip():
            return set()
        return {uuid.UUID(entry.strip()) for entry in value.split(",")}

    @property
    def gpu_device_list(self) -> list[str]:
        """Parse gpu_devices into a list of CDI device names."""
        return [d.strip() for d in self.gpu_devices.split(",") if d.strip()]

    # Container runtime hardening (defaults to enabled unless dev_mode is True)
    container_hardening_enabled: bool | None = None
    # Serve /docs, /redoc, and /openapi.json. Default: enabled everywhere
    # except production (see set_api_docs_defaults). compose.yml passes an
    # empty string when the operator leaves it unset — normalized to None by
    # the field validator below so the env-aware default applies.
    api_docs_enabled: bool | None = None
    container_user: str = "nukelab"
    container_uid: int = 65532
    container_gid: int = 65532
    container_drop_all_capabilities: bool = True
    container_readonly_rootfs: bool = True
    container_no_new_privileges: bool = True
    container_readonly_tmpfs_paths: list[str] = [
        "/tmp",  # nosec: B108  # intentional container tmpfs mount, not host temp
        "/home",  # writable home for explicit non-home volume layouts
        "/var/tmp",  # nosec: B108
        "/var/run",  # nosec: B108
        "/var/log/nginx",  # nosec: B108
        "/var/cache/nginx",  # nosec: B108
    ]

    log_level: str = "INFO"
    log_format: str = "json"
    log_file: str = "logs/nukelab.log"
    log_max_bytes: int = 10485760
    log_backup_count: int = 5

    credits_enabled: bool = True
    credits_initial_balance: int = 100
    credits_daily_allowance: int = 10
    credits_max_balance: int = 5000
    credits_rollover: bool = False
    credits_daily_allowance_login_window_hours: int = 48

    upload_dir: str = "/data/uploads"
    max_avatar_size_mb: int = 2

    server_idle_timeout: int = 3600
    server_max_runtime: int = 86400
    server_auto_stop_on_depletion: bool = True
    server_warn_before_stop: int = 600
    server_auto_restart_enabled: bool = True
    server_auto_restart_max_attempts: int = 3
    server_auto_restart_window: int = 300  # seconds

    # Container readiness: how long to wait for a spawned/started container's
    # /health endpoint (and the Traefik route) before marking the server as running.
    container_readiness_timeout: int = 60  # seconds
    container_readiness_interval: float = 1.0  # seconds between probes

    # Internal URL the backend uses to verify that Traefik has picked up a new
    # server route before reporting status=running. Should point to Traefik's
    # load-balancer port inside the container network (e.g. http://traefik:80).
    # Leave empty to skip the Traefik readiness probe.
    traefik_internal_url: str = "http://traefik:80"

    registration_enabled: bool = True
    max_servers_per_user: int = 10

    security_headers_enabled: bool = True

    # Error Tracking
    sentry_dsn: str = ""
    sentry_release: str = ""

    # Sentry-compatible security endpoint for CSP reports (GlitchTip, Sentry, etc.)
    sentry_security_endpoint: str = ""

    # OpenTelemetry Distributed Tracing
    otel_traces_enabled: bool = False
    otel_exporter_otlp_endpoint: str = "http://otel-collector:4317"
    otel_exporter_otlp_protocol: str = "grpc"  # grpc | http
    otel_service_name: str = "nukelab-backend"
    otel_service_version: str = ""  # Defaults to app_version; override via OTEL_SERVICE_VERSION
    otel_log_correlation: bool = True
    otel_sampler_ratio: float = 1.0

    # Volume Quota Enforcement
    volume_quota_check_interval_minutes: int = 5  # How often to check running server volumes

    # XFS Project Quotas — kernel-enforced real-time volume limits (optional)
    xfs_quota_enabled: bool = False
    xfs_project_id_start: int = 10000  # Starting project ID to avoid system conflicts
    xfs_projects_file: str = "/data/xfs/projects.nukelab"

    # SMTP Email Configuration
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_tls: bool = True
    smtp_verify_certs: bool = True
    smtp_from: str = "noreply@nukelab.local"
    smtp_from_name: str = "NukeLab"

    # Web Push (VAPID) Configuration
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    # Must be a mailto: or https:// URL identifying the sender.
    vapid_subject: str = ""

    # Server Auth - Asymmetric key signing for container access tokens
    server_auth_enabled: bool = True
    server_auth_token_ttl: int = 300  # 5 minutes
    server_auth_key_algorithm: str = "RS256"
    server_auth_secrets_dir: str = "/run/secrets"
    server_auth_private_key_path: str = ""
    server_auth_public_key_path: str = ""
    server_auth_key_rotation_days: int = 30
    server_auth_max_tokens_per_minute: int = 10
    server_auth_audit_log: bool = True

    # User Auth - Asymmetric key signing for API access tokens
    user_auth_key_algorithm: str = "EdDSA"  # Ed25519 via cryptography
    user_auth_secrets_dir: str = "/run/user-secrets"
    user_auth_private_key_path: str = ""
    user_auth_public_key_path: str = ""
    user_auth_issuer: str = "NukeLab"
    user_auth_audience: str = "nukelab-api"
    user_auth_leeway_seconds: int = 5
    user_auth_denylist_fail_closed: bool = True
    user_auth_key_rotation_grace_seconds: int | None = None

    @field_validator("app_version", mode="before")
    @classmethod
    def _empty_app_version_to_fallback(cls, value: Any) -> Any:
        """Treat an empty APP_VERSION env value as "use the static fallback"."""
        if value == "" or value is None:
            return __version__
        return value

    @field_validator("user_auth_key_rotation_grace_seconds", mode="before")
    @classmethod
    def _empty_rotation_grace_to_none(cls, value: Any) -> Any:
        """Treat an empty env value as "use the default"."""
        if value == "" or value is None:
            return None
        return value

    @field_validator("api_docs_enabled", mode="before")
    @classmethod
    def _empty_api_docs_to_none(cls, value: Any) -> Any:
        """Treat an empty env value as "use the env-aware default"."""
        if value == "" or value is None:
            return None
        return value

    @field_validator("db_schema_guard", mode="before")
    @classmethod
    def _validate_db_schema_guard(cls, value: Any) -> Any:
        """Reject unsupported schema-guard modes."""
        allowed = {"off", "auto", "enforce"}
        if value not in allowed:
            raise ValueError(f"DB_SCHEMA_GUARD must be one of {sorted(allowed)}, got {value!r}")
        return value

    @field_validator("workload_secret_encryption_keys")
    @classmethod
    def _validate_workload_secret_keys(cls, value: str) -> str:
        # Imported lazily: the crypto module reads settings, so a module-level
        # import here would be circular. Empty means "not configured"; the
        # secrets feature then reports unavailable instead of failing boot.
        from app.core.workload_secret_encryption import parse_keyring

        if not (value or "").strip():
            return ""
        try:
            parse_keyring(value)
        except ValueError:
            raise ValueError(
                "WORKLOAD_SECRET_ENCRYPTION_KEYS must contain comma-separated "
                "key_id:base64 pairs with 32-byte keys"
            ) from None
        return value or ""

    @field_validator("batch_jobs_allowed_user_ids")
    @classmethod
    def _validate_batch_job_cohort(cls, value: str) -> str:
        try:
            cls._parse_batch_job_cohort(value)
        except ValueError:
            raise ValueError(
                "BATCH_JOBS_ALLOWED_USER_IDS must contain comma-separated UUIDs"
            ) from None
        return value

    @model_validator(mode="after")
    def set_key_paths(self) -> "Settings":
        """Derive key paths from secrets_dir if not explicitly set."""
        if not self.server_auth_private_key_path:
            self.server_auth_private_key_path = os.path.join(
                self.server_auth_secrets_dir, "server-auth-private.pem"
            )
        if not self.server_auth_public_key_path:
            self.server_auth_public_key_path = os.path.join(
                self.server_auth_secrets_dir, "server-auth-public.pem"
            )
        if not self.user_auth_private_key_path:
            self.user_auth_private_key_path = os.path.join(
                self.user_auth_secrets_dir, "user-auth-private.pem"
            )
        if not self.user_auth_public_key_path:
            self.user_auth_public_key_path = os.path.join(
                self.user_auth_secrets_dir, "user-auth-public.pem"
            )
        return self

    @model_validator(mode="after")
    def set_otel_service_version(self) -> "Settings":
        """Default the OTEL service version to the resolved app version."""
        if not self.otel_service_version:
            self.otel_service_version = self.app_version
        return self

    @model_validator(mode="after")
    def set_user_auth_rotation_grace(self) -> "Settings":
        """Default key rotation grace period to 2× access-token lifetime."""
        if self.user_auth_key_rotation_grace_seconds is None:
            self.user_auth_key_rotation_grace_seconds = self.jwt_expire_minutes * 2 * 60
        return self

    @model_validator(mode="after")
    def validate_worker_heartbeat_thresholds(self) -> "Settings":
        """Require a stale threshold strictly greater than the heartbeat interval."""
        if self.worker_heartbeat_stale_seconds <= self.worker_heartbeat_interval_seconds:
            raise ValueError(
                "WORKER_HEARTBEAT_STALE_SECONDS must be greater than "
                "WORKER_HEARTBEAT_INTERVAL_SECONDS."
            )
        return self

    @model_validator(mode="after")
    def validate_operation_heartbeat_thresholds(self) -> "Settings":
        """Require a stale threshold strictly greater than the heartbeat interval."""
        if self.operation_heartbeat_stale_seconds <= self.operation_heartbeat_interval_seconds:
            raise ValueError(
                "OPERATION_HEARTBEAT_STALE_SECONDS must be greater than "
                "OPERATION_HEARTBEAT_INTERVAL_SECONDS."
            )
        return self

    @model_validator(mode="after")
    def validate_user_auth_keys_in_production(self) -> "Settings":
        """Refuse to start in production with missing or weakly-protected keys."""
        if self.app_env == "production":
            private_path = self.user_auth_private_key_path
            public_path = self.user_auth_public_key_path

            if not private_path or not os.path.exists(private_path):
                raise ValueError(f"USER_AUTH_PRIVATE_KEY_PATH does not exist: {private_path}")
            if not public_path or not os.path.exists(public_path):
                raise ValueError(f"USER_AUTH_PUBLIC_KEY_PATH does not exist: {public_path}")

            private_mode = os.stat(private_path).st_mode
            if private_mode & 0o077:
                raise ValueError(
                    f"USER_AUTH_PRIVATE_KEY_PATH permissions are too permissive: "
                    f"{oct(private_mode & 0o777)}. Group/other must have no access."
                )
        return self

    @model_validator(mode="after")
    def reject_default_secrets_in_production(self) -> "Settings":
        """Refuse to start in production with default/dev secrets."""
        if self.app_env == "production":
            weak_secrets = {
                "change-me",
                "dev-jwt-secret-change-in-production-min-32-chars",
                "dev-session-secret-change-in-production",
                "dev-jwt-secret",
            }
            if self.jwt_secret in weak_secrets:
                raise ValueError(
                    "JWT_SECRET is using a default/dev value. "
                    "Set a strong random secret before running in production."
                )
            if self.session_secret in weak_secrets:
                raise ValueError(
                    "SESSION_SECRET is using a default/dev value. "
                    "Set a strong random secret before running in production."
                )
        return self

    @model_validator(mode="after")
    def set_container_hardening_defaults(self) -> "Settings":
        """Default container hardening to enabled except in dev_mode."""
        if self.container_hardening_enabled is None:
            self.container_hardening_enabled = not self.dev_mode
        return self

    @model_validator(mode="after")
    def set_api_docs_defaults(self) -> "Settings":
        """Default API docs to disabled in production, enabled elsewhere.

        The OpenAPI schema is a full recon map of every route, parameter, and
        permission — useful in dev, an unnecessary gift in production.
        """
        if self.api_docs_enabled is None:
            self.api_docs_enabled = self.app_env != "production"
        return self

    @model_validator(mode="after")
    def set_database_url(self) -> "Settings":
        """Derive DATABASE_URL from components when no override is provided."""
        if not self.database_url:
            self.database_url = (
                f"postgresql+asyncpg://{self.database_user}:{self.database_password}"
                f"@{self.database_host}:{self.database_port}/{self.database_name}"
            )
        return self

    @model_validator(mode="after")
    def set_pgbouncer_url(self) -> "Settings":
        """Derive a default PgBouncer URL when pooling is enabled explicitly."""
        if self.pgbouncer_enabled and not self.database_pgbouncer_url:
            parsed = urlparse(self.database_url)
            if parsed.username is not None and parsed.password is not None:
                netloc = f"{parsed.username}:{parsed.password}@pgbouncer:6432"
                self.database_pgbouncer_url = urlunparse(
                    (parsed.scheme, netloc, parsed.path, "", parsed.query, "")
                )
        return self

    @model_validator(mode="after")
    def validate_cors_in_production(self) -> "Settings":
        """Refuse wildcard or empty CORS origins in production."""
        if self.app_env == "production":
            origins = [o.strip() for o in self.cors_origins.split(",") if o.strip()]
            if not origins or "*" in origins:
                raise ValueError(
                    "CORS_ORIGINS must contain explicit origins in production. "
                    "Wildcards (*) are not allowed."
                )
            # Validate each origin looks like a valid URL (scheme + netloc)
            for origin in origins:
                if not origin.startswith(("http://", "https://")):
                    raise ValueError(f"CORS origin '{origin}' must be a valid HTTP/HTTPS URL.")
        return self

    class Config:
        env_file_encoding = "utf-8"
        case_sensitive = False


settings = Settings()
