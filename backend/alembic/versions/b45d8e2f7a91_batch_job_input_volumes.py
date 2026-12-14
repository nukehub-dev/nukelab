"""Add frozen read-only input volume mounts to batch jobs.

Revision ID: b45d8e2f7a91
Revises: 23fd1dfbcab5
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "b45d8e2f7a91"
down_revision = "23fd1dfbcab5"
branch_labels = None
depends_on = None

_TABLE_COLUMNS = (
    ("batch_jobs", "input_volumes"),
    ("batch_job_groups", "input_volumes"),
    ("job_schedules", "input_volumes"),
)


def _existing_columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    # Additive only: every job/group/schedule gains an empty frozen input
    # list, preserving the single-/work contract for existing rows.
    for table, column_name in _TABLE_COLUMNS:
        if column_name not in _existing_columns(table):
            op.add_column(
                table,
                sa.Column(
                    column_name,
                    postgresql.JSONB(astext_type=sa.Text()),
                    nullable=False,
                    server_default="[]",
                ),
            )


def downgrade() -> None:
    for table, column_name in reversed(_TABLE_COLUMNS):
        if column_name in _existing_columns(table):
            op.drop_column(table, column_name)
