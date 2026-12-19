"""Add admin system webhook endpoints.

Revision ID: e7b4c9a2d301
Revises: c3f9a8d2e517
"""

import sqlalchemy as sa

from alembic import op

revision = "e7b4c9a2d301"
down_revision = "c3f9a8d2e517"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Guarded for databases previously created by SQLAlchemy `create_all`
    # (dev/test), where the table already exists from the model.
    inspector = sa.inspect(op.get_bind())
    if "system_webhook_endpoints" in inspector.get_table_names():
        return
    op.create_table(
        "system_webhook_endpoints",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("url", sa.String(length=2048), nullable=False),
        sa.Column("secret_ciphertext", sa.Text(), nullable=False),
        sa.Column("notify_jobs", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("notify_servers", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("notify_recovery", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("notify_alerts", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("last_delivery_at", sa.DateTime(), nullable=True),
        sa.Column("last_delivery_status", sa.String(length=32), nullable=True),
        sa.Column("last_delivery_error", sa.String(length=500), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )


def downgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    if "system_webhook_endpoints" in inspector.get_table_names():
        op.drop_table("system_webhook_endpoints")
