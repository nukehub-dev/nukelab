"""Add server pause accounting and composed server snapshots.

Revision ID: 7c9e2a4b6d81
Revises: 23fd1dfbcab5
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "7c9e2a4b6d81"
down_revision = "b45d8e2f7a91"
branch_labels = None
depends_on = None


def _existing_columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    # Additive only. Pause accounting columns freeze billed runtime while a
    # server is paused (billing stays untouched for running servers).
    existing = _existing_columns("servers")
    if "paused_at" not in existing:
        op.add_column("servers", sa.Column("paused_at", sa.DateTime(), nullable=True))
    if "paused_seconds" not in existing:
        op.add_column(
            "servers",
            sa.Column(
                "paused_seconds",
                sa.Float(),
                nullable=False,
                server_default="0",
            ),
        )

    if "server_snapshots" not in _existing_tables():
        op.create_table(
            "server_snapshots",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("server_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("owner_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("created_by", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("name", sa.String(length=255), nullable=True),
            sa.Column(
                "provenance",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default="{}",
            ),
            sa.Column("plan_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column(
                "volume_backups",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=False,
                server_default="{}",
            ),
            sa.Column(
                "status", sa.String(length=50), nullable=False, server_default="pending"
            ),
            sa.Column("reason_code", sa.String(length=64), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=False),
            sa.Column("completed_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["owner_id"], ["users.id"], ondelete="CASCADE"),
            sa.ForeignKeyConstraint(["plan_id"], ["server_plans.id"], ondelete="SET NULL"),
            sa.ForeignKeyConstraint(["server_id"], ["servers.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_server_snapshots_server_id", "server_snapshots", ["server_id"], unique=False
        )
        op.create_index(
            "ix_server_snapshots_owner_id", "server_snapshots", ["owner_id"], unique=False
        )
        op.create_index(
            "ix_server_snapshots_status", "server_snapshots", ["status"], unique=False
        )


def downgrade() -> None:
    if "server_snapshots" in _existing_tables():
        op.drop_index("ix_server_snapshots_status", table_name="server_snapshots")
        op.drop_index("ix_server_snapshots_owner_id", table_name="server_snapshots")
        op.drop_index("ix_server_snapshots_server_id", table_name="server_snapshots")
        op.drop_table("server_snapshots")
    existing = _existing_columns("servers")
    if "paused_seconds" in existing:
        op.drop_column("servers", "paused_seconds")
    if "paused_at" in existing:
        op.drop_column("servers", "paused_at")
