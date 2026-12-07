"""Credits: the ledger (credit_entries) and attempts.metered_until.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-07
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

ENTRY_KIND = postgresql.ENUM("GRANT", "USAGE", "EARNING", "ADJUSTMENT", name="credit_entry_kind")


def upgrade() -> None:
    op.create_table(
        "credit_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("kind", ENTRY_KIND, nullable=False),
        sa.Column("amount", sa.Numeric(14, 4), nullable=False),
        sa.Column("job_id", sa.String(length=36), sa.ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("attempt_id", sa.Integer(), sa.ForeignKey("attempts.id", ondelete="SET NULL"), nullable=True),
        sa.Column("server_id", sa.Integer(), sa.ForeignKey("servers.id", ondelete="SET NULL"), nullable=True),
        sa.Column("seconds", sa.Float(), nullable=True),
        sa.Column("note", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index(op.f("ix_credit_entries_user_id"), "credit_entries", ["user_id"])
    op.create_index(op.f("ix_credit_entries_job_id"), "credit_entries", ["job_id"])
    op.create_index(op.f("ix_credit_entries_created_at"), "credit_entries", ["created_at"])
    op.add_column("attempts", sa.Column("metered_until", sa.DateTime(), nullable=True))
    # time before billing existed is not billed
    op.execute(
        "UPDATE attempts SET metered_until = COALESCE(finished_at, timezone('utc', now())) "
        "WHERE started_at IS NOT NULL"
    )


def downgrade() -> None:
    op.drop_column("attempts", "metered_until")
    op.drop_index(op.f("ix_credit_entries_created_at"), table_name="credit_entries")
    op.drop_index(op.f("ix_credit_entries_job_id"), table_name="credit_entries")
    op.drop_index(op.f("ix_credit_entries_user_id"), table_name="credit_entries")
    op.drop_table("credit_entries")
    ENTRY_KIND.drop(op.get_bind(), checkfirst=True)
