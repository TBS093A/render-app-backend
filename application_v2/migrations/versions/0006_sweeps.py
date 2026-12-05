"""Sweeps: one workload run with many parameter sets, each trial an ordinary job.

- sweeps table (status uses the job_status enum: the same lifecycle as a job),
- jobs.sweep_id / jobs.sweep_trial link a job to its sweep trial.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-06
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

JOB_STATUS = postgresql.ENUM(name="job_status", create_type=False)


def upgrade() -> None:
    op.create_table(
        "sweeps",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=True),
        sa.Column("workload_type", sa.String(), nullable=False),
        sa.Column("trials", sa.JSON(), nullable=False),
        sa.Column("objective", sa.JSON(), nullable=True),
        sa.Column("max_parallel", sa.Integer(), nullable=False),
        sa.Column("submitted", sa.Integer(), nullable=False),
        sa.Column("status", JOB_STATUS, nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_sweeps_user_idempotency_key"),
    )
    op.create_index(op.f("ix_sweeps_user_id"), "sweeps", ["user_id"])
    op.create_index(op.f("ix_sweeps_status"), "sweeps", ["status"])

    op.add_column("jobs", sa.Column("sweep_id", sa.String(length=36), nullable=True))
    op.add_column("jobs", sa.Column("sweep_trial", sa.Integer(), nullable=True))
    op.create_foreign_key("jobs_sweep_id_fkey", "jobs", "sweeps", ["sweep_id"], ["id"], ondelete="SET NULL")
    op.create_index(op.f("ix_jobs_sweep_id"), "jobs", ["sweep_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_jobs_sweep_id"), table_name="jobs")
    op.drop_constraint("jobs_sweep_id_fkey", "jobs", type_="foreignkey")
    op.drop_column("jobs", "sweep_trial")
    op.drop_column("jobs", "sweep_id")
    op.drop_index(op.f("ix_sweeps_status"), table_name="sweeps")
    op.drop_index(op.f("ix_sweeps_user_id"), table_name="sweeps")
    op.drop_table("sweeps")
