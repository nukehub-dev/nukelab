"""Add batch job retry lineage and parameter sweep groups.

Revision ID: 23fd1dfbcab5
Revises: c3f9a8d2e517
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "23fd1dfbcab5"
down_revision = "9f4c2a7b8e31"
branch_labels = None
depends_on = None

_JOB_COLUMNS = (
    sa.Column(
        "parent_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("batch_jobs.id", ondelete="SET NULL"),
        nullable=True,
    ),
    sa.Column(
        "root_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("batch_jobs.id", ondelete="SET NULL"),
        nullable=True,
    ),
    sa.Column("attempt_number", sa.Integer(), nullable=False, server_default="1"),
    sa.Column("retry_policy", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column("next_attempt_at", sa.DateTime(), nullable=True),
    sa.Column(
        "retry_spawn_pending",
        sa.Boolean(),
        nullable=False,
        server_default="false",
    ),
    sa.Column(
        "retry_spawned_child_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("batch_jobs.id", ondelete="SET NULL"),
        nullable=True,
    ),
    sa.Column("retry_exhausted_reason", sa.String(64), nullable=True),
    sa.Column(
        "group_id",
        postgresql.UUID(as_uuid=True),
        sa.ForeignKey("batch_job_groups.id", ondelete="SET NULL"),
        nullable=True,
    ),
)

_JOB_INDEXES = (
    ("ix_batch_jobs_root_chain", ["root_id", "attempt_number", "id"], {}),
    ("ix_batch_jobs_group", ["group_id", "created_at", "id"], {}),
    (
        "ix_batch_jobs_retry_spawn_pending",
        ["next_attempt_at", "id"],
        {"postgresql_where": sa.text("retry_spawn_pending = true")},
    ),
)


def _existing_columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _existing_indexes(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    # Additive only. The sweep group table must exist before batch_jobs gains
    # its group_id foreign key; existing jobs backfill to chain roots
    # (attempt 1, root_id = own id) with no retry policy.
    if "batch_job_groups" not in _existing_tables():
        op.create_table(
            "batch_job_groups",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("idempotency_key_hash", sa.String(length=64), nullable=False),
            sa.Column("request_fingerprint", sa.String(length=64), nullable=False),
            sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("plan_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("volume_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("parameters", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column(
                "declared_outputs",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default="[]",
            ),
            sa.Column("retry_policy", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("max_runtime_seconds", sa.Integer(), nullable=False),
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
        op.create_index(
            "uq_batch_job_groups_owner_idempotency",
            "batch_job_groups",
            ["user_id", "idempotency_key_hash"],
            unique=True,
        )
        op.create_index(
            "ix_batch_job_groups_owner_history",
            "batch_job_groups",
            ["user_id", "created_at", "id"],
        )

    existing = _existing_columns("batch_jobs")
    for column in _JOB_COLUMNS:
        if column.name not in existing:
            op.add_column("batch_jobs", column)
    op.execute("UPDATE batch_jobs SET root_id = id WHERE root_id IS NULL")
    existing_indexes = _existing_indexes("batch_jobs")
    for name, columns, kwargs in _JOB_INDEXES:
        if name not in existing_indexes:
            op.create_index(name, "batch_jobs", columns, **kwargs)


def downgrade() -> None:
    existing_indexes = _existing_indexes("batch_jobs")
    for name, _columns, _kwargs in reversed(_JOB_INDEXES):
        if name in existing_indexes:
            op.drop_index(name, table_name="batch_jobs")
    existing = _existing_columns("batch_jobs")
    for column in reversed(_JOB_COLUMNS):
        if column.name in existing:
            op.drop_column("batch_jobs", column.name)
    if "batch_job_groups" in _existing_tables():
        op.drop_index("ix_batch_job_groups_owner_history", table_name="batch_job_groups")
        op.drop_index("uq_batch_job_groups_owner_idempotency", table_name="batch_job_groups")
        op.drop_table("batch_job_groups")
