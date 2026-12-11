"""Add DAG columns on pipelines and adaptive HPO columns on sweeps (Review #6).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("pipelines", sa.Column("mode", sa.String(length=16), nullable=False, server_default="linear"))
    op.add_column("pipelines", sa.Column("dag_state", sa.JSON(), nullable=True))

    op.add_column("sweeps", sa.Column("search_config", sa.JSON(), nullable=True))
    op.add_column("sweeps", sa.Column("hpo_state", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("sweeps", "hpo_state")
    op.drop_column("sweeps", "search_config")
    op.drop_column("pipelines", "dag_state")
    op.drop_column("pipelines", "mode")
