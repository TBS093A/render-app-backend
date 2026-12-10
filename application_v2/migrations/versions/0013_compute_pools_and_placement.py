"""Compute pools, node pool/region/taints, job placement constraints & pending reason projections (S03/S04).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-10
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pool_workload_kind = postgresql.ENUM("GENERAL", "TRAINING", "INFERENCE", "RENDER", name="pool_workload_kind")
    pool_access_policy = postgresql.ENUM("OPEN", "RESTRICTED", name="pool_access_policy")
    pool_workload_kind.create(op.get_bind(), checkfirst=True)
    pool_access_policy.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "compute_pools",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("owner_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column(
            "workload_kind",
            postgresql.ENUM("GENERAL", "TRAINING", "INFERENCE", "RENDER", name="pool_workload_kind", create_type=False),
            nullable=False,
            server_default="GENERAL",
        ),
        sa.Column("region", sa.String(length=64), nullable=False, server_default="default"),
        sa.Column("labels", sa.JSON(), nullable=True),
        sa.Column("taints", sa.JSON(), nullable=True),
        sa.Column(
            "access_policy",
            postgresql.ENUM("OPEN", "RESTRICTED", name="pool_access_policy", create_type=False),
            nullable=False,
            server_default="OPEN",
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_compute_pools_name", "compute_pools", ["name"], unique=True)
    op.create_index("ix_compute_pools_owner_id", "compute_pools", ["owner_id"])

    op.create_table(
        "compute_pool_access",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("pool_id", sa.Integer(), sa.ForeignKey("compute_pools.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=True),
        sa.Column(
            "role",
            postgresql.ENUM("USER", "PRO_USER", "ADMIN", "SUPER_ADMIN", name="userrole", create_type=False),
            nullable=True,
        ),
        sa.Column("allow_submit", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("pool_id", "user_id", name="uq_pool_access_pool_user"),
        sa.UniqueConstraint("pool_id", "role", name="uq_pool_access_pool_role"),
    )
    op.create_index("ix_compute_pool_access_pool_id", "compute_pool_access", ["pool_id"])
    op.create_index("ix_compute_pool_access_user_id", "compute_pool_access", ["user_id"])

    op.add_column("servers", sa.Column("region", sa.String(length=64), nullable=True))
    op.add_column(
        "servers",
        sa.Column("pool_id", sa.Integer(), sa.ForeignKey("compute_pools.id", ondelete="SET NULL"), nullable=True),
    )
    op.add_column("servers", sa.Column("taints", sa.JSON(), nullable=True))
    op.create_index("ix_servers_pool_id", "servers", ["pool_id"])

    op.add_column("jobs", sa.Column("placement", sa.JSON(), nullable=True))
    op.add_column("task_groups", sa.Column("pending_reason", sa.String(length=64), nullable=True))
    op.add_column("task_groups", sa.Column("pending_detail", sa.String(length=500), nullable=True))
    op.add_column("task_groups", sa.Column("pending_histogram", sa.JSON(), nullable=True))
    op.add_column("task_groups", sa.Column("last_schedule_attempt_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("task_groups", "last_schedule_attempt_at")
    op.drop_column("task_groups", "pending_histogram")
    op.drop_column("task_groups", "pending_detail")
    op.drop_column("task_groups", "pending_reason")
    op.drop_column("jobs", "placement")

    op.drop_index("ix_servers_pool_id", table_name="servers")
    op.drop_column("servers", "taints")
    op.drop_column("servers", "pool_id")
    op.drop_column("servers", "region")

    op.drop_index("ix_compute_pool_access_user_id", table_name="compute_pool_access")
    op.drop_index("ix_compute_pool_access_pool_id", table_name="compute_pool_access")
    op.drop_table("compute_pool_access")

    op.drop_index("ix_compute_pools_owner_id", table_name="compute_pools")
    op.drop_index("ix_compute_pools_name", table_name="compute_pools")
    op.drop_table("compute_pools")

    postgresql.ENUM("OPEN", "RESTRICTED", name="pool_access_policy").drop(op.get_bind(), checkfirst=True)
    postgresql.ENUM("GENERAL", "TRAINING", "INFERENCE", "RENDER", name="pool_workload_kind").drop(
        op.get_bind(), checkfirst=True
    )
