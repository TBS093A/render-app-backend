"""Add endpoint_revisions table, revision_id on jobs & endpoint_requests, and stream_chunks for SSE (Review #5).

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "endpoint_revisions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "endpoint_id",
            sa.String(length=36),
            sa.ForeignKey("inference_endpoints.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("revision_number", sa.Integer(), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("runtime_id", sa.String(length=64), nullable=False, server_default="simple-transformers"),
        sa.Column("traffic_weight", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("state", sa.String(length=32), nullable=False, server_default="WARMING_UP"),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("activated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("endpoint_id", "revision_number", name="uq_endpoint_revisions_number"),
    )
    op.create_index("ix_endpoint_revisions_endpoint_id", "endpoint_revisions", ["endpoint_id"])

    op.add_column(
        "jobs",
        sa.Column(
            "revision_id",
            sa.String(length=36),
            sa.ForeignKey("endpoint_revisions.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_jobs_revision_id", "jobs", ["revision_id"])

    op.add_column(
        "endpoint_requests",
        sa.Column(
            "revision_id",
            sa.String(length=36),
            sa.ForeignKey("endpoint_revisions.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.add_column("endpoint_requests", sa.Column("stream_chunks", sa.JSON(), nullable=True))
    op.create_index("ix_endpoint_requests_revision_id", "endpoint_requests", ["revision_id"])


def downgrade() -> None:
    op.drop_index("ix_endpoint_requests_revision_id", table_name="endpoint_requests")
    op.drop_column("endpoint_requests", "stream_chunks")
    op.drop_column("endpoint_requests", "revision_id")
    op.drop_index("ix_jobs_revision_id", table_name="jobs")
    op.drop_column("jobs", "revision_id")
    op.drop_index("ix_endpoint_revisions_endpoint_id", table_name="endpoint_revisions")
    op.drop_table("endpoint_revisions")
