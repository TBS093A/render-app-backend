"""attempt_status PREEMPTED: an attempt stopped to make room for other work.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-07
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TYPE attempt_status ADD VALUE IF NOT EXISTS 'PREEMPTED'")


def downgrade() -> None:
    # PostgreSQL cannot drop an enum value: PREEMPTED attempts become CANCELLED, the value stays unused.
    attempts = sa.table("attempts", sa.column("status", sa.String()))
    op.execute(
        attempts.update()
        .where(sa.cast(attempts.c.status, sa.Text()) == "PREEMPTED")
        .values(status=sa.cast(sa.literal("CANCELLED"), postgresql.ENUM(name="attempt_status", create_type=False)))
    )
