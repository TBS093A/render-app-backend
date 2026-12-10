"""Per-device GPU leases with PostgreSQL atomic fencing and per-attempt CPU/RAM allocations (R01/R02).

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-10
"""

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("attempts", sa.Column("allocated_cpu_cores", sa.Float(), nullable=False, server_default="0"))
    op.add_column("attempts", sa.Column("allocated_ram_mb", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("attempts", sa.Column("allocated_gpu_uuids", sa.JSON(), nullable=True))

    op.create_table(
        "device_leases",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("attempt_id", sa.Integer(), sa.ForeignKey("attempts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("server_id", sa.Integer(), sa.ForeignKey("servers.id", ondelete="CASCADE"), nullable=False),
        sa.Column("device_uuid", sa.String(length=128), nullable=False),
        sa.Column("device_index", sa.Integer(), nullable=True),
        sa.Column("device_name", sa.String(length=255), nullable=True),
        sa.Column("memory_mb", sa.Integer(), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("leased_at", sa.DateTime(), nullable=False),
        sa.Column("released_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_device_leases_attempt_id", "device_leases", ["attempt_id"])
    op.create_index("ix_device_leases_server_active", "device_leases", ["server_id", "active"])
    # Atomic PostgreSQL fencing: at most one active lease per (server_id, device_uuid).
    op.create_index(
        "uq_device_leases_active_device",
        "device_leases",
        ["server_id", "device_uuid"],
        unique=True,
        postgresql_where=sa.text("active IS TRUE"),
    )


def downgrade() -> None:
    op.drop_index("uq_device_leases_active_device", table_name="device_leases")
    op.drop_index("ix_device_leases_server_active", table_name="device_leases")
    op.drop_index("ix_device_leases_attempt_id", table_name="device_leases")
    op.drop_table("device_leases")
    op.drop_column("attempts", "allocated_gpu_uuids")
    op.drop_column("attempts", "allocated_ram_mb")
    op.drop_column("attempts", "allocated_cpu_cores")
