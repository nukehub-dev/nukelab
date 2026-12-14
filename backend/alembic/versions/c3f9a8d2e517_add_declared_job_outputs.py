"""Add frozen declared job outputs and terminal output evidence.

Revision ID: c3f9a8d2e517
Revises: b8c4a2f19d03
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c3f9a8d2e517"
down_revision = "c7e5a9b2d814"
branch_labels = None
depends_on = None

_TABLE = "batch_jobs"
_COLUMNS = (
    sa.Column(
        "declared_outputs",
        postgresql.JSONB(astext_type=sa.Text()),
        nullable=False,
        server_default=sa.text("'[]'::jsonb"),
    ),
    sa.Column("output_evidence", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
)


def _existing_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    # Additive only: existing rows backfill to an empty declaration list and
    # no evidence, matching jobs submitted before declared outputs existed.
    existing = _existing_columns()
    for column in _COLUMNS:
        if column.name not in existing:
            op.add_column(_TABLE, column)


def downgrade() -> None:
    existing = _existing_columns()
    for column in reversed(_COLUMNS):
        if column.name in existing:
            op.drop_column(_TABLE, column.name)
