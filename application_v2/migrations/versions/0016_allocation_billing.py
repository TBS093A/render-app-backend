"""Allocation-based billing: RateCard, PriceSnapshot and idempotent AllocationUsage (B01).

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-10
"""

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rate_cards",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("pool_id", sa.Integer(), sa.ForeignKey("compute_pools.id", ondelete="SET NULL"), nullable=True),
        sa.Column("provider_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("gpu_sku", sa.String(length=128), nullable=True),
        sa.Column("user_gpu_hour", sa.Numeric(14, 4), nullable=False),
        sa.Column("user_cpu_hour", sa.Numeric(14, 4), nullable=False, server_default="0"),
        sa.Column("provider_gpu_hour", sa.Numeric(14, 4), nullable=False),
        sa.Column("provider_cpu_hour", sa.Numeric(14, 4), nullable=False, server_default="0"),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("effective_from", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("name", "version", name="uq_rate_cards_name_version"),
    )
    op.create_index("ix_rate_cards_name", "rate_cards", ["name"])
    op.create_index("ix_rate_cards_pool_id", "rate_cards", ["pool_id"])
    op.create_index("ix_rate_cards_provider_user_id", "rate_cards", ["provider_user_id"])
    op.create_index("ix_rate_cards_gpu_sku", "rate_cards", ["gpu_sku"])
    op.create_index("ix_rate_cards_is_active", "rate_cards", ["is_active"])

    op.create_table(
        "price_snapshots",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("attempt_id", sa.Integer(), sa.ForeignKey("attempts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("rate_card_id", sa.Integer(), sa.ForeignKey("rate_cards.id", ondelete="SET NULL"), nullable=True),
        sa.Column("rate_card_version", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("gpu_sku", sa.String(length=128), nullable=True),
        sa.Column("pool_id", sa.Integer(), nullable=True),
        sa.Column("user_gpu_hour", sa.Numeric(14, 4), nullable=False),
        sa.Column("user_cpu_hour", sa.Numeric(14, 4), nullable=False),
        sa.Column("provider_gpu_hour", sa.Numeric(14, 4), nullable=False),
        sa.Column("provider_cpu_hour", sa.Numeric(14, 4), nullable=False),
        sa.Column("captured_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_price_snapshots_attempt_id", "price_snapshots", ["attempt_id"], unique=True)

    op.create_table(
        "allocation_usage",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("attempt_id", sa.Integer(), sa.ForeignKey("attempts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.String(length=36), sa.ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True),
        sa.Column("server_id", sa.Integer(), sa.ForeignKey("servers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "price_snapshot_id", sa.Integer(), sa.ForeignKey("price_snapshots.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("period_start", sa.DateTime(), nullable=False),
        sa.Column("period_end", sa.DateTime(), nullable=False),
        sa.Column("seconds", sa.Float(), nullable=False),
        sa.Column("allocated_gpus", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("allocated_cpu_cores", sa.Float(), nullable=False, server_default="0"),
        sa.Column("allocated_ram_mb", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("user_charge", sa.Numeric(14, 4), nullable=False),
        sa.Column("provider_cost", sa.Numeric(14, 4), nullable=False),
        sa.Column("platform_margin", sa.Numeric(14, 4), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("attempt_id", "period_start", "period_end", name="uq_allocation_usage_slice"),
    )
    op.create_index("ix_allocation_usage_attempt_id", "allocation_usage", ["attempt_id"])
    op.create_index("ix_allocation_usage_job_id", "allocation_usage", ["job_id"])
    op.create_index("ix_allocation_usage_project_id", "allocation_usage", ["project_id"])
    op.create_index("ix_allocation_usage_user_id", "allocation_usage", ["user_id"])
    op.create_index("ix_allocation_usage_provider_user_id", "allocation_usage", ["provider_user_id"])
    op.create_index("ix_allocation_usage_created_at", "allocation_usage", ["created_at"])


def downgrade() -> None:
    op.drop_index("ix_allocation_usage_created_at", table_name="allocation_usage")
    op.drop_index("ix_allocation_usage_provider_user_id", table_name="allocation_usage")
    op.drop_index("ix_allocation_usage_user_id", table_name="allocation_usage")
    op.drop_index("ix_allocation_usage_project_id", table_name="allocation_usage")
    op.drop_index("ix_allocation_usage_job_id", table_name="allocation_usage")
    op.drop_index("ix_allocation_usage_attempt_id", table_name="allocation_usage")
    op.drop_table("allocation_usage")

    op.drop_index("ix_price_snapshots_attempt_id", table_name="price_snapshots")
    op.drop_table("price_snapshots")

    op.drop_index("ix_rate_cards_is_active", table_name="rate_cards")
    op.drop_index("ix_rate_cards_gpu_sku", table_name="rate_cards")
    op.drop_index("ix_rate_cards_provider_user_id", table_name="rate_cards")
    op.drop_index("ix_rate_cards_pool_id", table_name="rate_cards")
    op.drop_index("ix_rate_cards_name", table_name="rate_cards")
    op.drop_table("rate_cards")
