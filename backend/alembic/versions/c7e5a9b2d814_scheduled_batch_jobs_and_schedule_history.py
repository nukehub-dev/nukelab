"""Scheduled batch submission, recurring job schedules, and schedule run history.

Revision ID: c7e5a9b2d814
Revises: b8c4a2f19d03
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c7e5a9b2d814"
down_revision = "b8c4a2f19d03"
branch_labels = None
depends_on = None


def _inspector():
    return sa.inspect(op.get_bind())


def _add_column_if_missing(table, column):
    existing = {c["name"] for c in _inspector().get_columns(table)}
    if column.name not in existing:
        op.add_column(table, column)


def _create_index_if_missing(name, table, columns, **kw):
    existing = {idx["name"] for idx in _inspector().get_indexes(table)}
    if name not in existing:
        op.create_index(name, table, columns, **kw)


def upgrade() -> None:
    # Dormant scheduled batch jobs: queued rows whose activation (and queue
    # deadline) only start at scheduled_for. Naive UTC, like every other
    # timestamp column in this schema.
    # Guards: databases previously created by SQLAlchemy `create_all`
    # (dev/test) already carry these objects from the models.
    _add_column_if_missing(
        "batch_jobs", sa.Column("scheduled_for", sa.DateTime(), nullable=True)
    )
    _add_column_if_missing(
        "batch_jobs", sa.Column("activated_at", sa.DateTime(), nullable=True)
    )
    _create_index_if_missing(
        "ix_batch_jobs_scheduled_due",
        "batch_jobs",
        ["scheduled_for", "id"],
        postgresql_where=sa.text("state = 'queued' AND scheduled_for IS NOT NULL"),
    )

    # Schedule-engine outcome fields on server schedules.
    _add_column_if_missing(
        "server_schedules",
        sa.Column("missed_count", sa.Integer(), nullable=False, server_default="0"),
    )
    _add_column_if_missing(
        "server_schedules",
        sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
    )
    _add_column_if_missing(
        "server_schedules", sa.Column("last_error", sa.String(length=500), nullable=True)
    )
    _add_column_if_missing(
        "server_schedules", sa.Column("last_outcome", sa.String(length=20), nullable=True)
    )

    if "job_schedules" not in _inspector().get_table_names():
        op.create_table(
            "job_schedules",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("user_id", sa.UUID(), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("cron_expression", sa.String(length=100), nullable=False),
            sa.Column("timezone", sa.String(length=50), nullable=True),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default="true"),
            sa.Column("revision_id", sa.UUID(), nullable=False),
            sa.Column("plan_id", sa.UUID(), nullable=True),
            sa.Column("volume_id", sa.UUID(), nullable=True),
            sa.Column("argv", postgresql.JSONB(), nullable=False),
            sa.Column("max_runtime_seconds", sa.Integer(), nullable=False),
            sa.Column("last_run_at", sa.DateTime(), nullable=True),
            sa.Column("next_run_at", sa.DateTime(), nullable=True),
            sa.Column("missed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("consecutive_failures", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("last_error", sa.String(length=500), nullable=True),
            sa.Column("last_outcome", sa.String(length=20), nullable=True),
            sa.Column("run_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["plan_id"], ["server_plans.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(
                ["revision_id"], ["environment_revisions.id"], ondelete="RESTRICT"
            ),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["volume_id"], ["volumes.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
        )
    _create_index_if_missing(
        "ix_job_schedules_user_next_run", "job_schedules", ["user_id", "next_run_at", "id"]
    )
    _create_index_if_missing("ix_job_schedules_due", "job_schedules", ["next_run_at", "id"])

    if "schedule_run_history" not in _inspector().get_table_names():
        op.create_table(
            "schedule_run_history",
            sa.Column("id", sa.UUID(), nullable=False),
            sa.Column("schedule_kind", sa.String(length=20), nullable=False),
            sa.Column("schedule_id", sa.UUID(), nullable=False),
            sa.Column("server_schedule_id", sa.UUID(), nullable=True),
            sa.Column("job_schedule_id", sa.UUID(), nullable=True),
            sa.Column("user_id", sa.UUID(), nullable=False),
            sa.Column("outcome", sa.String(length=20), nullable=False),
            sa.Column("reason_code", sa.String(length=64), nullable=True),
            sa.Column("detail", sa.String(length=500), nullable=True),
            sa.Column("occurrence_at", sa.DateTime(), nullable=False),
            sa.Column("evaluated_at", sa.DateTime(), nullable=False),
            sa.Column("missed_count", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("result_id", sa.UUID(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(
                ["job_schedule_id"], ["job_schedules.id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(
                ["server_schedule_id"], ["server_schedules.id"], ondelete="CASCADE"
            ),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
    _create_index_if_missing(
        "ix_schedule_run_history_schedule",
        "schedule_run_history",
        ["schedule_kind", "schedule_id", "evaluated_at", "id"],
    )
    _create_index_if_missing(
        "ix_schedule_run_history_user",
        "schedule_run_history",
        ["user_id", "evaluated_at", "id"],
    )


def downgrade() -> None:
    inspector = _inspector()
    tables = inspector.get_table_names()
    if "schedule_run_history" in tables:
        op.drop_table("schedule_run_history")
    if "job_schedules" in tables:
        op.drop_table("job_schedules")
    cols = {c["name"] for c in inspector.get_columns("server_schedules")}
    for name in ("last_outcome", "last_error", "consecutive_failures", "missed_count"):
        if name in cols:
            op.drop_column("server_schedules", name)
    indexes = {idx["name"] for idx in inspector.get_indexes("batch_jobs")}
    if "ix_batch_jobs_scheduled_due" in indexes:
        op.drop_index("ix_batch_jobs_scheduled_due", table_name="batch_jobs")
    job_cols = {c["name"] for c in inspector.get_columns("batch_jobs")}
    for name in ("activated_at", "scheduled_for"):
        if name in job_cols:
            op.drop_column("batch_jobs", name)
