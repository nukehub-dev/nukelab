"""GPU batch jobs: generalize gpu_allocations to jobs and journal reserved GPUs.

Revision ID: 0a10151b165f
Revises: 23fd1dfbcab5
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0a10151b165f"
down_revision = "23fd1dfbcab5"
branch_labels = None
depends_on = None

_CHECK_NAME = "ck_gpu_allocations_exactly_one_owner"


def _existing_columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _existing_checks(table: str) -> set[str]:
    return {c["name"] for c in sa.inspect(op.get_bind()).get_check_constraints(table)}


def _server_id_nullable() -> bool:
    for column in sa.inspect(op.get_bind()).get_columns("gpu_allocations"):
        if column["name"] == "server_id":
            return column["nullable"]
    return True


def upgrade() -> None:
    # Batch jobs journal their reserved GPU count/devices at admission, before
    # any runtime create checkpoint. Existing rows reserved no GPU.
    existing = _existing_columns("batch_jobs")
    if "reserved_gpu" not in existing:
        op.add_column(
            "batch_jobs",
            sa.Column("reserved_gpu", sa.Integer(), nullable=True, server_default="0"),
        )
    if "reserved_gpu_devices" not in existing:
        op.add_column(
            "batch_jobs",
            sa.Column(
                "reserved_gpu_devices",
                postgresql.JSONB(astext_type=sa.Text()),
                nullable=True,
                server_default="[]",
            ),
        )
    op.execute("UPDATE batch_jobs SET reserved_gpu = 0 WHERE reserved_gpu IS NULL")
    op.execute(
        "UPDATE batch_jobs SET reserved_gpu_devices = '[]'::jsonb "
        "WHERE reserved_gpu_devices IS NULL"
    )

    # Generalize the exclusive device pool: exactly one owner per row, either
    # a server (existing rows, server_id had no FK) or a batch job.
    existing = _existing_columns("gpu_allocations")
    if "job_id" not in existing:
        op.add_column(
            "gpu_allocations",
            sa.Column(
                "job_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey("batch_jobs.id", ondelete="SET NULL"),
                nullable=True,
            ),
        )
        op.create_index(
            op.f("ix_gpu_allocations_job_id"), "gpu_allocations", ["job_id"], unique=False
        )
    if not _server_id_nullable():
        op.alter_column("gpu_allocations", "server_id", existing_type=sa.UUID(), nullable=True)
    if _CHECK_NAME not in _existing_checks("gpu_allocations"):
        op.create_check_constraint(
            _CHECK_NAME,
            "gpu_allocations",
            "(server_id IS NOT NULL) <> (job_id IS NOT NULL)",
        )


def downgrade() -> None:
    if _CHECK_NAME in _existing_checks("gpu_allocations"):
        op.drop_constraint(_CHECK_NAME, "gpu_allocations", type_="check")
    # Job-owned reservations cannot be represented in the old schema; the
    # downgrade discards them before restoring the NOT NULL server owner.
    if "job_id" in _existing_columns("gpu_allocations"):
        op.execute("DELETE FROM gpu_allocations WHERE job_id IS NOT NULL")
        op.alter_column("gpu_allocations", "server_id", existing_type=sa.UUID(), nullable=False)
        op.drop_index(op.f("ix_gpu_allocations_job_id"), table_name="gpu_allocations")
        op.drop_column("gpu_allocations", "job_id")
    existing = _existing_columns("batch_jobs")
    if "reserved_gpu_devices" in existing:
        op.drop_column("batch_jobs", "reserved_gpu_devices")
    if "reserved_gpu" in existing:
        op.drop_column("batch_jobs", "reserved_gpu")
