-- Sanitized upgrade-rehearsal fixture.
--
-- This file is applied through the running PostgreSQL service with
--   psql -v fixture_volume=<name>
-- and must stay valid at the v2.4.0 baseline revision 0af8d939f206 and at the
-- current Alembic head. Columns introduced after the baseline are inserted
-- only when their tables exist, so the same fixture supports both the
-- baseline-upgrade and fresh-install rehearsal paths.
--
-- All identifiers are fixed and sanitized. No real user, token, secret,
-- mount, or environment value is stored here.

\set ON_ERROR_STOP on

BEGIN;

INSERT INTO users (
    id, username, email, password_hash, role,
    is_active, is_verified, profile_visibility, nuke_balance, daily_allowance,
    credit_requests_blocked, created_at, updated_at
) VALUES
    (
        '11111111-1111-4111-8111-111111111111',
        'rehearsal-user',
        'rehearsal-user@example.invalid',
        '!',
        'user',
        true,
        true,
        'private',
        5000,
        100,
        false,
        (now() AT TIME ZONE 'UTC'),
        (now() AT TIME ZONE 'UTC')
    ),
    (
        '22222222-2222-4222-8222-222222222222',
        'rehearsal-admin',
        'rehearsal-admin@example.invalid',
        '!',
        'admin',
        true,
        true,
        'private',
        10000,
        1000,
        false,
        (now() AT TIME ZONE 'UTC'),
        (now() AT TIME ZONE 'UTC')
    )
ON CONFLICT DO NOTHING;

INSERT INTO server_plans (
    id, name, slug, description, category,
    cpu_limit, memory_limit, disk_limit, gpu_limit, max_servers_per_user,
    cost_per_hour, cooldown_seconds, allow_scheduling, allow_snapshots,
    is_public, visible_to_roles, is_active, priority, created_at, updated_at
) VALUES (
    '33333333-3333-4333-8333-333333333333',
    'Rehearsal CPU',
    'rehearsal-cpu',
    'Sanitized fixture plan for the upgrade rehearsal',
    'cpu',
    2.0,
    '4g',
    '20g',
    0,
    4,
    1,
    0,
    true,
    false,
    true,
    '["user", "admin"]'::json,
    true,
    0,
    (now() AT TIME ZONE 'UTC'),
    (now() AT TIME ZONE 'UTC')
)
ON CONFLICT DO NOTHING;

INSERT INTO environment_templates (
    id, name, slug, description, image, dockerfile,
    packages, environment_variables, volumes, ports,
    icon, color, category, is_active, is_public, created_at, updated_at
) VALUES (
    '44444444-4444-4444-8444-444444444444',
    'Rehearsal Environment',
    'rehearsal-environment',
    'Sanitized fixture environment; no workload is launched from it',
    'nukelab-e2e-runtime:a',
    NULL,
    '[]'::json,
    '{}'::json,
    '[]'::json,
    '[]'::json,
    '🧪',
    '#3B82F6',
    'base',
    true,
    true,
    (now() AT TIME ZONE 'UTC'),
    (now() AT TIME ZONE 'UTC')
)
ON CONFLICT DO NOTHING;

INSERT INTO volumes (
    id, name, display_name, owner_id, visibility,
    size_bytes, max_size_bytes, status, last_mounted_at,
    description, labels, created_at, updated_at
) VALUES (
    '55555555-5555-4555-8555-555555555555',
    :'fixture_volume',
    'Rehearsal private volume',
    '11111111-1111-4111-8111-111111111111',
    'private',
    4096,
    1073741824,
    'active',
    NULL,
    'Sanitized private-volume fixture',
    '{"rehearsal": true}'::jsonb,
    (now() AT TIME ZONE 'UTC'),
    (now() AT TIME ZONE 'UTC')
)
ON CONFLICT DO NOTHING;

-- Active server row. The forward path proves the live-work guard rejects it,
-- then drains it before the checkpoint.
INSERT INTO servers (
    id, name, user_id, environment_id, plan_id,
    container_id, image, volume_id, volume_mode, status,
    allocated_cpu, allocated_memory, allocated_disk, allocated_gpu,
    internal_port, health_status, total_cost, started_at, last_activity,
    created_at, updated_at
) VALUES (
    '66666666-6666-4666-8666-666666666666',
    'rehearsal-server',
    '11111111-1111-4111-8111-111111111111',
    '44444444-4444-4444-8444-444444444444',
    '33333333-3333-4333-8333-333333333333',
    'rehearsal-fixture-container',
    'nukelab-e2e-runtime:a',
    '55555555-5555-4555-8555-555555555555',
    'read_write',
    'running',
    2.0,
    '4g',
    '20g',
    0,
    3000,
    'unknown',
    12,
    (now() AT TIME ZONE 'UTC'),
    (now() AT TIME ZONE 'UTC'),
    (now() AT TIME ZONE 'UTC'),
    (now() AT TIME ZONE 'UTC')
)
ON CONFLICT DO NOTHING;

-- Queued launch row. Only baseline columns are used so this works before the
-- launch-intent migrations are applied.
INSERT INTO server_queue (
    id, user_id, environment_id, plan_id, status, priority,
    server_name, requested_cpu, requested_memory, requested_disk,
    requested_at, created_at, updated_at
) VALUES (
    '77777777-7777-4777-8777-777777777777',
    '11111111-1111-4111-8111-111111111111',
    '44444444-4444-4444-8444-444444444444',
    '33333333-3333-4333-8333-333333333333',
    'pending',
    0,
    'rehearsal-queued-server',
    2.0,
    '4g',
    '20g',
    (now() AT TIME ZONE 'UTC'),
    (now() AT TIME ZONE 'UTC'),
    (now() AT TIME ZONE 'UTC')
)
ON CONFLICT DO NOTHING;

-- Approved environment revision and one terminal batch-job row are available
-- only after the post-baseline migrations. The baseline rehearsal skips them.
DO $fixture$
BEGIN
    IF to_regclass('public.environment_revisions') IS NOT NULL
       AND to_regclass('public.batch_jobs') IS NOT NULL THEN
        INSERT INTO environment_revisions (
            id, template_id, fingerprint, template_fingerprint,
            portable_fingerprint, configuration, runtime_identity,
            toolchain_identity, revoked, created_at
        ) VALUES (
            '99999999-9999-4999-8999-999999999999',
            '44444444-4444-4444-8444-444444444444',
            repeat('a', 64),
            repeat('b', 64),
            repeat('c', 64),
            '{"packages": [], "environment_variables": {}, "volumes": [], "ports": []}'::json,
            '{"image": "nukelab-e2e-runtime:a"}'::json,
            NULL,
            false,
            (now() AT TIME ZONE 'UTC')
        )
        ON CONFLICT DO NOTHING;

        INSERT INTO batch_jobs (
            id, user_id, name, idempotency_key_hash, request_fingerprint,
            revision_id, plan_id, volume_id, argv, max_runtime_seconds,
            state, state_changed_at, started_at, finished_at,
            revision_snapshot, plan_snapshot, volume_snapshot,
            reservation_active, cleanup_state, cleanup_attempts, last_cleanup_at,
            fencing_token, exit_code, outcome_code, proof_class, result_recorded_at,
            log_state, log_truncated, log_size_bytes,
            billing_mode, charged_credits, authorized_credits,
            billing_rate_per_hour, billing_state,
            created_at, updated_at
        ) VALUES (
            '88888888-8888-4888-8888-888888888888',
            '11111111-1111-4111-8111-111111111111',
            'rehearsal-batch-job',
            repeat('d', 64),
            repeat('e', 64),
            '99999999-9999-4999-8999-999999999999',
            '33333333-3333-4333-8333-333333333333',
            '55555555-5555-4555-8555-555555555555',
            '["echo", "rehearsal"]'::jsonb,
            60,
            'succeeded',
            (now() AT TIME ZONE 'UTC'),
            (now() AT TIME ZONE 'UTC'),
            (now() AT TIME ZONE 'UTC'),
            '{"template": "rehearsal-environment"}'::jsonb,
            '{"slug": "rehearsal-cpu"}'::jsonb,
            '{"name": "rehearsal-private-volume"}'::jsonb,
            false,
            'done',
            1,
            (now() AT TIME ZONE 'UTC'),
            'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa',
            0,
            'succeeded',
            'runtime_exit',
            (now() AT TIME ZONE 'UTC'),
            'purged',
            false,
            0,
            'zero_cost',
            0,
            0,
            0,
            'none',
            (now() AT TIME ZONE 'UTC'),
            (now() AT TIME ZONE 'UTC')
        )
        ON CONFLICT DO NOTHING;
    END IF;
END
$fixture$;

COMMIT;
