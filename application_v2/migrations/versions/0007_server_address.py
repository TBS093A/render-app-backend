"""servers.address: where the other nodes of the site reach a node (multi-node gangs, e.g. DDP).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-06
"""

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("servers", sa.Column("address", sa.String(length=255), nullable=True))


def downgrade() -> None:
    op.drop_column("servers", "address")
