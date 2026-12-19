"""Record shared-source context on volume backups.

Revision ID: a91d4c7e2f63
Revises: 7c9e2a4b6d81
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a91d4c7e2f63"
down_revision = "7c9e2a4b6d81"
branch_labels = None
depends_on = None


def _existing_columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    # Additive only. Shared-but-offline backups record the source visibility
    # and workspace at capture time; existing rows keep NULL context.
    existing = _existing_columns("volume_backups")
    if "source_visibility" not in existing:
        op.add_column(
            "volume_backups", sa.Column("source_visibility", sa.String(length=20), nullable=True)
        )
    if "source_workspace_id" not in existing:
        op.add_column(
            "volume_backups",
            sa.Column(
                "source_workspace_id",
                postgresql.UUID(as_uuid=True),
                nullable=True,
            ),
        )
        op.create_foreign_key(
            "fk_volume_backups_source_workspace_id",
            "volume_backups",
            "shared_workspaces",
            ["source_workspace_id"],
            ["id"],
            ondelete="SET NULL",
        )
        op.create_index(
            "ix_volume_backups_source_workspace_id",
            "volume_backups",
            ["source_workspace_id"],
            unique=False,
        )


def downgrade() -> None:
    existing = _existing_columns("volume_backups")
    if "source_workspace_id" in existing:
        op.drop_index("ix_volume_backups_source_workspace_id", table_name="volume_backups")
        op.drop_constraint(
            "fk_volume_backups_source_workspace_id", "volume_backups", type_="foreignkey"
        )
        op.drop_column("volume_backups", "source_workspace_id")
    if "source_visibility" in existing:
        op.drop_column("volume_backups", "source_visibility")
