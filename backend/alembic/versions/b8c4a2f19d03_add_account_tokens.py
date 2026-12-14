"""Add hashed single-use account tokens and widen the OAuth provider column.

Revision ID: b8c4a2f19d03
Revises: d42cf30ea917
"""

import sqlalchemy as sa

from alembic import op

revision = "b8c4a2f19d03"
down_revision = "d42cf30ea917"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "account_tokens",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("purpose", sa.String(length=50), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("email", sa.String(length=255), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("used_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        op.f("ix_account_tokens_token_hash"), "account_tokens", ["token_hash"], unique=True
    )
    op.create_index(op.f("ix_account_tokens_user_id"), "account_tokens", ["user_id"])
    op.create_index(op.f("ix_account_tokens_purpose"), "account_tokens", ["purpose"])
    # Real issuer URLs exceed the original 50-character placeholder column.
    op.alter_column("users", "oauth_provider", type_=sa.String(length=255), nullable=True)


def downgrade() -> None:
    op.alter_column("users", "oauth_provider", type_=sa.String(length=50), nullable=True)
    op.drop_index(op.f("ix_account_tokens_purpose"), table_name="account_tokens")
    op.drop_index(op.f("ix_account_tokens_user_id"), table_name="account_tokens")
    op.drop_index(op.f("ix_account_tokens_token_hash"), table_name="account_tokens")
    op.drop_table("account_tokens")
