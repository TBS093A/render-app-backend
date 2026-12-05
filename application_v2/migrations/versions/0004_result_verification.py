"""Result verification: check tasks, verdicts and node reputation.

- tasks.verifies_task_id: a check task re-does a sample of that task's work on another node,
- tasks.verification: the verdict on a succeeded task (task_verification enum),
- servers.checks_passed / checks_failed: the node's record, from which its reputation follows,
- attempt_status REJECTED: an attempt that reported success but whose output a check disagreed with.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

VERIFICATION = postgresql.ENUM(
    "SKIPPED", "PENDING", "PASSED", "FAILED", "INCONCLUSIVE", name="task_verification"
)


def upgrade() -> None:
    # PostgreSQL 12+ allows this inside the migration's transaction (the value is used later).
    op.execute("ALTER TYPE attempt_status ADD VALUE IF NOT EXISTS 'REJECTED'")

    VERIFICATION.create(op.get_bind(), checkfirst=True)
    op.add_column("tasks", sa.Column("verifies_task_id", sa.Integer(), nullable=True))
    op.add_column("tasks", sa.Column("verification", VERIFICATION, nullable=True))
    op.create_foreign_key(
        "tasks_verifies_task_id_fkey", "tasks", "tasks", ["verifies_task_id"], ["id"], ondelete="CASCADE"
    )
    op.create_index(op.f("ix_tasks_verifies_task_id"), "tasks", ["verifies_task_id"])

    op.add_column("servers", sa.Column("checks_passed", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("servers", sa.Column("checks_failed", sa.Integer(), nullable=False, server_default="0"))


def downgrade() -> None:
    op.drop_column("servers", "checks_failed")
    op.drop_column("servers", "checks_passed")
    op.drop_index(op.f("ix_tasks_verifies_task_id"), table_name="tasks")
    op.drop_constraint("tasks_verifies_task_id_fkey", "tasks", type_="foreignkey")
    op.drop_column("tasks", "verification")
    op.drop_column("tasks", "verifies_task_id")
    VERIFICATION.drop(op.get_bind(), checkfirst=True)
    # PostgreSQL cannot drop an enum value: REJECTED attempts become FAILED, the value stays unused.
    attempts = sa.table("attempts", sa.column("status", sa.String()))
    op.execute(
        attempts.update()
        .where(sa.cast(attempts.c.status, sa.Text()) == "REJECTED")
        .values(status=sa.cast(sa.literal("FAILED"), postgresql.ENUM(name="attempt_status", create_type=False)))
    )
