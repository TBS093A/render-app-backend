"""Pipelines: jobs run one after another (render -> video), each step fed by the previous result.

- pipelines table (status uses the job_status enum: the same lifecycle as a job),
- jobs.pipeline_id / jobs.pipeline_step link a job to its pipeline step.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

JOB_STATUS = postgresql.ENUM(name="job_status", create_type=False)


def upgrade() -> None:
    op.create_table(
        "pipelines",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(length=200), nullable=True),
        sa.Column("steps", sa.JSON(), nullable=False),
        sa.Column("current_step", sa.Integer(), nullable=False),
        sa.Column("status", JOB_STATUS, nullable=False),
        sa.Column("priority", sa.Integer(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("result", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.UniqueConstraint("user_id", "idempotency_key", name="uq_pipelines_user_idempotency_key"),
    )
    op.create_index(op.f("ix_pipelines_user_id"), "pipelines", ["user_id"])
    op.create_index(op.f("ix_pipelines_status"), "pipelines", ["status"])

    op.add_column("jobs", sa.Column("pipeline_id", sa.String(length=36), nullable=True))
    op.add_column("jobs", sa.Column("pipeline_step", sa.Integer(), nullable=True))
    op.create_foreign_key(
        "jobs_pipeline_id_fkey", "jobs", "pipelines", ["pipeline_id"], ["id"], ondelete="SET NULL"
    )
    op.create_index(op.f("ix_jobs_pipeline_id"), "jobs", ["pipeline_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_jobs_pipeline_id"), table_name="jobs")
    op.drop_constraint("jobs_pipeline_id_fkey", "jobs", type_="foreignkey")
    op.drop_column("jobs", "pipeline_step")
    op.drop_column("jobs", "pipeline_id")
    op.drop_index(op.f("ix_pipelines_status"), table_name="pipelines")
    op.drop_index(op.f("ix_pipelines_user_id"), table_name="pipelines")
    op.drop_table("pipelines")
