"""Add budget reservation tracking, pinned dataset_refs, attempt readiness, and retry backoff/VRAM override columns.

Revision ID: 0027
Revises: 0026
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "jobs",
        sa.Column("budget_reserved_amount", sa.Numeric(14, 4), nullable=False, server_default="0"),
    )
    op.add_column("jobs", sa.Column("dataset_refs", sa.JSON(), nullable=True))
    op.add_column("task_groups", sa.Column("retry_after_at", sa.DateTime(), nullable=True))
    op.add_column("task_groups", sa.Column("min_gpu_memory_mb_override", sa.Integer(), nullable=True))
    op.add_column("attempts", sa.Column("ready_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("attempts", "ready_at")
    op.drop_column("task_groups", "min_gpu_memory_mb_override")
    op.drop_column("task_groups", "retry_after_at")
    op.drop_column("jobs", "dataset_refs")
    op.drop_column("jobs", "budget_reserved_amount")
