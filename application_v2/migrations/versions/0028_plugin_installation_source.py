"""Remember which GitHub repository and release a plugin was installed from.

The manifest ``version`` is the plugin's contract version (dependency ranges are written against
it) and stays put across releases, so an upgrade is detected by comparing the installed release
tag with the newest one.

Revision ID: 0028
Revises: 0027
Create Date: 2026-12-11
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0028"
down_revision = "0027"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("plugin_installations", sa.Column("source_repo", sa.String(200), nullable=True))
    op.add_column("plugin_installations", sa.Column("source_ref", sa.String(200), nullable=True))


def downgrade() -> None:
    op.drop_column("plugin_installations", "source_ref")
    op.drop_column("plugin_installations", "source_repo")
