"""Add graceful preemption checkpoint fields/state on attempts (T04) and node lifecycle state on servers (S05).

Revision ID: 0018
Revises: 0017
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # PostgreSQL enum extension for AttemptStatus.CHECKPOINT_REQUESTED (T04)
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("ALTER TYPE attempt_status ADD VALUE IF NOT EXISTS 'CHECKPOINT_REQUESTED'")

    op.add_column("attempts", sa.Column("checkpoint_requested_at", sa.DateTime(), nullable=True))
    op.add_column("attempts", sa.Column("checkpoint_deadline_at", sa.DateTime(), nullable=True))
    op.add_column("attempts", sa.Column("checkpoint_reason", sa.Text(), nullable=True))
    op.create_index("ix_attempts_checkpoint_deadline", "attempts", ["status", "checkpoint_deadline_at"])

    # NodeLifecycleState enum + columns on servers (S05)
    lifecycle_enum = sa.Enum(
        "SCHEDULABLE",
        "CORDONED",
        "DRAINING",
        "MAINTENANCE",
        "QUARANTINED",
        name="node_lifecycle_state",
    )
    lifecycle_enum.create(bind, checkfirst=True)
    op.add_column(
        "servers",
        sa.Column(
            "lifecycle_state",
            lifecycle_enum,
            nullable=False,
            server_default="SCHEDULABLE",
        ),
    )
    op.add_column("servers", sa.Column("lifecycle_reason", sa.String(length=500), nullable=True))
    op.add_column("servers", sa.Column("lifecycle_updated_at", sa.DateTime(), nullable=True))
    op.add_column("servers", sa.Column("drain_deadline_at", sa.DateTime(), nullable=True))
    op.create_index("ix_servers_lifecycle_state", "servers", ["lifecycle_state"])


def downgrade() -> None:
    op.drop_index("ix_servers_lifecycle_state", table_name="servers")
    op.drop_column("servers", "drain_deadline_at")
    op.drop_column("servers", "lifecycle_updated_at")
    op.drop_column("servers", "lifecycle_reason")
    op.drop_column("servers", "lifecycle_state")
    sa.Enum(name="node_lifecycle_state").drop(op.get_bind(), checkfirst=True)

    op.drop_index("ix_attempts_checkpoint_deadline", table_name="attempts")
    op.drop_column("attempts", "checkpoint_reason")
    op.drop_column("attempts", "checkpoint_deadline_at")
    op.drop_column("attempts", "checkpoint_requested_at")
