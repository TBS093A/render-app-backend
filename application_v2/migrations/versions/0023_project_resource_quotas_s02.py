"""Add project_resource_quotas and project_quota_reservations tables (Stage F1: S02).

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    reduction_policy = sa.Enum(
        "ALLOW_EXISTING_BLOCK_NEW",
        "PREEMPT_EXCESS",
        name="limit_reduction_policy",
    )

    op.create_table(
        "project_resource_quotas",
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("max_gpus", sa.Integer(), nullable=False, server_default="8"),
        sa.Column("max_cpu_cores", sa.Float(), nullable=False, server_default="64.0"),
        sa.Column("max_ram_mb", sa.Integer(), nullable=False, server_default="262144"),
        sa.Column("max_concurrent_jobs", sa.Integer(), nullable=False, server_default="16"),
        sa.Column("max_gpu_hours", sa.Float(), nullable=False, server_default="1000.0"),
        sa.Column("used_gpu_hours", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("guaranteed_min_gpus", sa.Integer(), nullable=False, server_default="0"),
        sa.Column(
            "limit_reduction_policy",
            reduction_policy,
            nullable=False,
            server_default="ALLOW_EXISTING_BLOCK_NEW",
        ),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
    )

    op.create_table(
        "project_quota_reservations",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.String(length=64), nullable=False, unique=True),
        sa.Column("gpus", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("cpu_cores", sa.Float(), nullable=False, server_default="0.0"),
        sa.Column("ram_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("is_running", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("released_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_project_quota_reservations_project_id", "project_quota_reservations", ["project_id"])
    op.create_index("ix_project_quota_reservations_active", "project_quota_reservations", ["active"])


def downgrade() -> None:
    op.drop_index("ix_project_quota_reservations_active", table_name="project_quota_reservations")
    op.drop_index("ix_project_quota_reservations_project_id", table_name="project_quota_reservations")
    op.drop_table("project_quota_reservations")
    op.drop_table("project_resource_quotas")
    sa.Enum(name="limit_reduction_policy").drop(op.get_bind(), checkfirst=True)
