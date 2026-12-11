"""servers.agent_version and servers.agent_runner: what the node's agent reported on registration.

Revision ID: 0029
Revises: 0028
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0029"
down_revision = "0028"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("servers", sa.Column("agent_version", sa.String(64), nullable=True))
    op.add_column("servers", sa.Column("agent_runner", sa.String(16), nullable=True))


def downgrade() -> None:
    op.drop_column("servers", "agent_runner")
    op.drop_column("servers", "agent_version")
