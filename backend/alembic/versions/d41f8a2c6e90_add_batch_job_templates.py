"""Add saved batch job templates.

Revision ID: d41f8a2c6e90
Revises: a91d4c7e2f63
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "d41f8a2c6e90"
down_revision = "a91d4c7e2f63"
branch_labels = None
depends_on = None


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if "batch_job_templates" not in _existing_tables():
        op.create_table(
            "batch_job_templates",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("name", sa.String(length=120), nullable=False),
            sa.Column("revision_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("plan_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("volume_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("argv", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
            sa.Column("max_runtime_seconds", sa.Integer(), nullable=False),
            sa.Column(
                "outputs",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default="[]",
            ),
            sa.Column(
                "input_volumes",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default="[]",
            ),
            sa.Column("retry_policy", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
            sa.Column("secret_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(
                ["revision_id"], ["environment_revisions.id"], ondelete="RESTRICT"
            ),
            sa.ForeignKeyConstraint(["plan_id"], ["server_plans.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["volume_id"], ["volumes.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["secret_id"], ["workload_secrets.id"], ondelete="SET NULL"),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("owner_id", "name", name="uq_batch_job_templates_owner_name"),
        )
        op.create_index(
            "ix_batch_job_templates_owner_history",
            "batch_job_templates",
            ["owner_id", "created_at", "id"],
            unique=False,
        )


def downgrade() -> None:
    if "batch_job_templates" in _existing_tables():
        op.drop_index("ix_batch_job_templates_owner_history", table_name="batch_job_templates")
        op.drop_table("batch_job_templates")
