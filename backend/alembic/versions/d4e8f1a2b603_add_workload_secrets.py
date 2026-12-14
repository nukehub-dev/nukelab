"""Add scoped workload secrets, versions, and per-job secret pins.

Revision ID: d4e8f1a2b603
Revises: c3f9a8d2e517
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "d4e8f1a2b603"
down_revision = "e7b4c9a2d301"
branch_labels = None
depends_on = None

_TABLES = ("workload_secrets", "workload_secret_versions", "batch_job_secret_uses")


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _existing_tables()
    if "workload_secrets" not in existing:
        op.create_table(
            "workload_secrets",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column(
                "owner_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column(
                "environment_template_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("environment_templates.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column(
                "status", sa.String(length=20), nullable=False, server_default="active"
            ),
            sa.Column("current_version", sa.Integer(), nullable=False, server_default="1"),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_workload_secrets_owner_status",
            "workload_secrets",
            ["owner_id", "status", "created_at"],
        )
    if "workload_secret_versions" not in existing:
        op.create_table(
            "workload_secret_versions",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column(
                "secret_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("workload_secrets.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("version", sa.Integer(), nullable=False),
            sa.Column("ciphertext", sa.Text(), nullable=False),
            sa.Column("key_id", sa.String(length=64), nullable=False),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "secret_id", "version", name="uq_workload_secret_versions_secret_version"
            ),
        )
    if "batch_job_secret_uses" not in existing:
        op.create_table(
            "batch_job_secret_uses",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column(
                "job_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("batch_jobs.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "secret_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("workload_secrets.id", ondelete="RESTRICT"),
                nullable=False,
            ),
            sa.Column("secret_version", sa.Integer(), nullable=False),
            sa.Column(
                "state", sa.String(length=20), nullable=False, server_default="authorized"
            ),
            sa.Column("staged_at", sa.DateTime(), nullable=True),
            sa.Column("cleaned_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("job_id", name="uq_batch_job_secret_uses_job"),
        )


def downgrade() -> None:
    existing = _existing_tables()
    for table in reversed(_TABLES):
        if table in existing:
            op.drop_table(table)
