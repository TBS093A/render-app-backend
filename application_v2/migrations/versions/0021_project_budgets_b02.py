"""Add project_budgets and budget_alerts tables for project FinOps budgets & deduplicated alerts (Stage E4: B02).

Revision ID: 0021
Revises: 0020
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    policy_enum = sa.Enum(
        "NOTIFY_ONLY",
        "BLOCK_NEW_JOBS",
        "CHECKPOINT_AND_STOP",
        name="budget_exceeded_policy",
    )

    op.create_table(
        "project_budgets",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("soft_limit", sa.Numeric(14, 4), nullable=False),
        sa.Column("hard_limit", sa.Numeric(14, 4), nullable=True),
        sa.Column("alert_thresholds_pct", sa.JSON(), nullable=False),
        sa.Column("exceeded_policy", policy_enum, nullable=False, server_default="BLOCK_NEW_JOBS"),
        sa.Column("reserved_amount", sa.Numeric(14, 4), nullable=False, server_default="0"),
        sa.Column("period_start", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_project_budgets_project_id", "project_budgets", ["project_id"])

    op.create_table(
        "budget_alerts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("budget_id", sa.Integer(), sa.ForeignKey("project_budgets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("period_start", sa.DateTime(), nullable=False),
        sa.Column("threshold_pct", sa.Integer(), nullable=False),
        sa.Column("spent_amount", sa.Numeric(14, 4), nullable=False),
        sa.Column("limit_amount", sa.Numeric(14, 4), nullable=False),
        sa.Column("fired_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("budget_id", "period_start", "threshold_pct", name="uq_budget_alert_dedup"),
    )
    op.create_index("ix_budget_alerts_project_id", "budget_alerts", ["project_id"])


def downgrade() -> None:
    op.drop_table("budget_alerts")
    op.drop_table("project_budgets")
    sa.Enum(name="budget_exceeded_policy").drop(op.get_bind(), checkfirst=True)
