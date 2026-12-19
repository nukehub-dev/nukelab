"""Add is_starter flags to server plans and environment templates.

Revision ID: 9f4c2a7b8e31
Revises: c3f9a8d2e517
"""

import sqlalchemy as sa

from alembic import op

revision = "9f4c2a7b8e31"
down_revision = "d4e8f1a2b603"
branch_labels = None
depends_on = None

_COLUMNS = (
    ("server_plans", "is_starter"),
    ("environment_templates", "is_starter"),
)


def _existing_columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    for table, column_name in _COLUMNS:
        if column_name not in _existing_columns(table):
            op.add_column(
                table,
                sa.Column(
                    column_name,
                    sa.Boolean(),
                    nullable=False,
                    server_default=sa.false(),
                ),
            )

    # Benign starter backfill matching the historical slug defaults: the
    # seeded Small plan and the earliest active public environment. Admins
    # can move the marker in the catalog admin pages.
    op.execute("UPDATE server_plans SET is_starter = true WHERE slug = 'small'")
    op.execute(
        """
        UPDATE environment_templates SET is_starter = true
        WHERE id = (
            SELECT id FROM environment_templates
            WHERE is_active AND is_public
            ORDER BY created_at ASC NULLS LAST, name ASC
            LIMIT 1
        )
        """
    )


def downgrade() -> None:
    for table, column_name in reversed(_COLUMNS):
        if column_name in _existing_columns(table):
            op.drop_column(table, column_name)
