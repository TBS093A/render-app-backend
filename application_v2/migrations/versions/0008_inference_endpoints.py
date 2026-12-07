"""Inference endpoints: AI models served on demand by autoscaled replica jobs.

- inference_endpoints, endpoint_requests (queue of requests relayed to the replicas),
- jobs.endpoint_id links a replica job to its endpoint.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-07
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

REQUEST_STATUS = postgresql.ENUM(
    "PENDING", "CLAIMED", "DONE", "FAILED", name="request_status"
)


def upgrade() -> None:
    op.create_table(
        "inference_endpoints",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "user_id",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=200), nullable=False),
        sa.Column("params", sa.JSON(), nullable=False),
        sa.Column("min_replicas", sa.Integer(), nullable=False),
        sa.Column("max_replicas", sa.Integer(), nullable=False),
        sa.Column("target_backlog", sa.Integer(), nullable=False),
        sa.Column("idle_seconds", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("last_request_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        op.f("ix_inference_endpoints_user_id"), "inference_endpoints", ["user_id"]
    )

    op.create_table(
        "endpoint_requests",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "endpoint_id",
            sa.String(length=36),
            sa.ForeignKey("inference_endpoints.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("status", REQUEST_STATUS, nullable=False),
        sa.Column("input", sa.JSON(), nullable=False),
        sa.Column("output", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "attempt_id",
            sa.Integer(),
            sa.ForeignKey("attempts.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("claimed_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
    )
    op.create_index(
        "ix_endpoint_requests_queue",
        "endpoint_requests",
        ["endpoint_id", "status", "created_at"],
    )
    op.create_index(
        op.f("ix_endpoint_requests_attempt_id"), "endpoint_requests", ["attempt_id"]
    )

    op.add_column("jobs", sa.Column("endpoint_id", sa.String(length=36), nullable=True))
    op.create_foreign_key(
        "jobs_endpoint_id_fkey",
        "jobs",
        "inference_endpoints",
        ["endpoint_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(op.f("ix_jobs_endpoint_id"), "jobs", ["endpoint_id"])


def downgrade() -> None:
    op.drop_index(op.f("ix_jobs_endpoint_id"), table_name="jobs")
    op.drop_constraint("jobs_endpoint_id_fkey", "jobs", type_="foreignkey")
    op.drop_column("jobs", "endpoint_id")
    op.drop_index(
        op.f("ix_endpoint_requests_attempt_id"), table_name="endpoint_requests"
    )
    op.drop_index("ix_endpoint_requests_queue", table_name="endpoint_requests")
    op.drop_table("endpoint_requests")
    REQUEST_STATUS.drop(op.get_bind(), checkfirst=True)
    op.drop_index(
        op.f("ix_inference_endpoints_user_id"), table_name="inference_endpoints"
    )
    op.drop_table("inference_endpoints")
