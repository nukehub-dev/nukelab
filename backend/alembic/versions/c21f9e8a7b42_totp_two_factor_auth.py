"""Add TOTP two-factor authentication storage.

Revision ID: c21f9e8a7b42
Revises: a91d4c7e2f63
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "c21f9e8a7b42"
down_revision = "d41f8a2c6e90"
branch_labels = None
depends_on = None


def _existing_columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _existing_tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    # Additive only: existing users simply have TOTP off (all columns null).
    existing = _existing_columns("users")
    if "totp_secret_encrypted" not in existing:
        op.add_column("users", sa.Column("totp_secret_encrypted", sa.Text(), nullable=True))
    if "totp_enabled_at" not in existing:
        op.add_column("users", sa.Column("totp_enabled_at", sa.DateTime(), nullable=True))
    if "totp_last_step" not in existing:
        op.add_column("users", sa.Column("totp_last_step", sa.BigInteger(), nullable=True))
    if "totp_last_used_at" not in existing:
        op.add_column("users", sa.Column("totp_last_used_at", sa.DateTime(), nullable=True))

    if "user_recovery_codes" not in _existing_tables():
        op.create_table(
            "user_recovery_codes",
            sa.Column("id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("code_hash", sa.String(length=64), nullable=False),
            sa.Column("used_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), nullable=True),
            sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
            sa.PrimaryKeyConstraint("id"),
        )
        op.create_index(
            "ix_user_recovery_codes_user_id", "user_recovery_codes", ["user_id"], unique=False
        )
        op.create_index(
            "ix_user_recovery_codes_code_hash", "user_recovery_codes", ["code_hash"], unique=False
        )


def downgrade() -> None:
    if "user_recovery_codes" in _existing_tables():
        op.drop_index("ix_user_recovery_codes_code_hash", table_name="user_recovery_codes")
        op.drop_index("ix_user_recovery_codes_user_id", table_name="user_recovery_codes")
        op.drop_table("user_recovery_codes")
    existing = _existing_columns("users")
    for column in (
        "totp_last_used_at",
        "totp_last_step",
        "totp_enabled_at",
        "totp_secret_encrypted",
    ):
        if column in existing:
            op.drop_column("users", column)
