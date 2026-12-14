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
    # Guarded for databases previously created by SQLAlchemy `create_all`
    # (dev/test), where account_tokens already exists with the model schema.
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "account_tokens" not in inspector.get_table_names():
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
    existing_indexes = {idx["name"] for idx in inspector.get_indexes("account_tokens")}
    if "ix_account_tokens_token_hash" not in existing_indexes:
        op.create_index(
            op.f("ix_account_tokens_token_hash"), "account_tokens", ["token_hash"], unique=True
        )
    if "ix_account_tokens_user_id" not in existing_indexes:
        op.create_index(op.f("ix_account_tokens_user_id"), "account_tokens", ["user_id"])
    if "ix_account_tokens_purpose" not in existing_indexes:
        op.create_index(op.f("ix_account_tokens_purpose"), "account_tokens", ["purpose"])
    # Real issuer URLs exceed the original 50-character placeholder column.
    op.alter_column("users", "oauth_provider", type_=sa.String(length=255), nullable=True)


def downgrade() -> None:
    op.alter_column("users", "oauth_provider", type_=sa.String(length=50), nullable=True)
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "account_tokens" in inspector.get_table_names():
        existing_indexes = {idx["name"] for idx in inspector.get_indexes("account_tokens")}
        for name in ("ix_account_tokens_purpose", "ix_account_tokens_user_id", "ix_account_tokens_token_hash"):
            if name in existing_indexes:
                op.drop_index(op.f(name), table_name="account_tokens")
        op.drop_table("account_tokens")
