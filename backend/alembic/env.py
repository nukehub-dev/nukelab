# SPDX-FileCopyrightText: 2023-2026 NukeHub Developers
# SPDX-License-Identifier: BSD-2-Clause

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# this is the Alembic Config object, which provides
# access to the values within the .ini file in use.
config = context.config

# Use the same database URL the application uses. This respects the component
# env vars (DATABASE_USER, DATABASE_PASSWORD, ...) as well as DATABASE_URL.
from app.config import settings

config.set_main_option("sqlalchemy.url", settings.database_url)

# Interpret the config file for Python logging.
# This line sets up loggers basically.
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# add your model's MetaData object here
# for 'autogenerate' support
from app.models.environment_revision import EnvironmentRevision
from app.models.batch_job import BatchJob, BatchJobGroup, BatchJobLog
from app.models.server_launch_record import ServerLaunchRecord
from app.models.server_launch_intent import ServerLaunchIntent
from app.models.server_launch_operation import ServerLaunchOperation
from app.models.volume_operation import VolumeOperation
from app.db.base import Base
from app.models.user import User
from app.models.server import Server
from app.models.notification import Notification
from app.models.push_subscription import PushSubscription
from app.models.api_token import ApiToken
from app.models.credit_transaction import CreditTransaction
from app.models.activity_log import ActivityLog
from app.models.environment_template import EnvironmentTemplate
from app.models.server_plan import ServerPlan
from app.models.resource_quota import ResourceQuota
from app.models.server_queue import ServerQueue
from app.models.alert_rule import AlertRule
from app.models.alert_history import AlertHistory
from app.models.health_check import HealthCheck
from app.models.server_metric import ServerMetric
from app.models.system_metric import SystemMetric
from app.models.volume import Volume
from app.models.volume_backup import VolumeBackup
from app.models.volume_restore import VolumeRestore
from app.models.worker_heartbeat import WorkerHeartbeat
from app.models.shared_workspace import SharedWorkspace, WorkspaceMember
from app.models.workspace_volume import WorkspaceVolume
from app.models.workspace_invitation import WorkspaceInvitation
from app.models.server_access_token import ServerAccessToken
from app.models.refresh_token import RefreshToken
from app.models.plan_access import UserPlanAccess, WorkspacePlanAccess
from app.models.system_setting import SystemSetting
from app.models.daily_server_metric import DailyServerMetric
from app.models.job_schedule import JobSchedule
from app.models.login_event import LoginEvent
from app.models.schedule_run_history import ScheduleRunHistory
from app.models.server_schedule import ServerSchedule

target_metadata = Base.metadata

# other values from the config, defined by the needs of env.py,
# can be acquired:
# my_important_option = config.get_main_option("my_important_option")
# ... etc.


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    This configures the context with just a URL
    and not an Engine, though an Engine is acceptable
    here as well.  By skipping the Engine creation
    we don't even need a DBAPI to be available.

    Calls to context.execute() here emit the given string to the
    script output.

    """
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """In this scenario we need to create an Engine
    and associate a connection with the context.

    """

    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""

    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
