"""Record batch volume preparation separately from runtime create.

Revision ID: d42cf30ea917
Revises: a3b8c1d4e5f6
"""

import sqlalchemy as sa

from alembic import op

revision = "d42cf30ea917"
down_revision = "a3b8c1d4e5f6"
branch_labels = None
depends_on = None

_TABLE = "batch_jobs"
_CHECKPOINTS = ("prepare_requested_at", "prepared_at")


def _existing_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(_TABLE)}


def upgrade() -> None:
    # The old create checkpoint covered both preparation and create. Keep it
    # intact because it cannot establish which operation completed.
    existing = _existing_columns()
    for name in _CHECKPOINTS:
        if name not in existing:
            op.add_column(_TABLE, sa.Column(name, sa.DateTime(), nullable=True))


def downgrade() -> None:
    existing = _existing_columns()
    for name in reversed(_CHECKPOINTS):
        if name in existing:
            op.drop_column(_TABLE, name)
