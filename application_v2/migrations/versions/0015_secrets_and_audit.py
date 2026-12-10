"""Project-scoped encrypted secrets (SecretRef/SecretVersion), jobs.secret_refs and immutable AuditEvent (G04/G05).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-10
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    secret_kind = postgresql.ENUM(
        "GENERIC", "REGISTRY_CREDENTIALS", "CLOUD_IDENTITY", "ENV_VAR", name="secret_kind"
    )
    secret_kind.create(op.get_bind(), checkfirst=True)

    op.create_table(
        "secret_refs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column(
            "kind",
            postgresql.ENUM(
                "GENERIC", "REGISTRY_CREDENTIALS", "CLOUD_IDENTITY", "ENV_VAR", name="secret_kind", create_type=False
            ),
            nullable=False,
            server_default="GENERIC",
        ),
        sa.Column("description", sa.String(length=500), nullable=True),
        sa.Column("current_version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_by_actor", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("project_id", "name", name="uq_secret_refs_project_name"),
    )
    op.create_index("ix_secret_refs_project_id", "secret_refs", ["project_id"])
    op.create_index("ix_secret_refs_revoked_at", "secret_refs", ["revoked_at"])

    op.create_table(
        "secret_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("secret_id", sa.Integer(), sa.ForeignKey("secret_refs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("ciphertext", sa.Text(), nullable=False),
        sa.Column("key_id", sa.String(length=64), nullable=False, server_default="local-v1"),
        sa.Column("created_by_actor", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("secret_id", "version", name="uq_secret_versions_secret_version"),
    )
    op.create_index("ix_secret_versions_secret_id", "secret_versions", ["secret_id"])

    op.create_table(
        "audit_events",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("occurred_at", sa.DateTime(), nullable=False),
        sa.Column("actor_type", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.String(length=128), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True),
        sa.Column("action", sa.String(length=128), nullable=False),
        sa.Column("resource_type", sa.String(length=64), nullable=False),
        sa.Column("resource_id", sa.String(length=128), nullable=False),
        sa.Column("request_id", sa.String(length=64), nullable=True),
        sa.Column("before", sa.JSON(), nullable=True),
        sa.Column("after", sa.JSON(), nullable=True),
        sa.Column("meta", sa.JSON(), nullable=True),
    )
    op.create_index("ix_audit_events_occurred_at", "audit_events", ["occurred_at"])
    op.create_index("ix_audit_events_actor_id", "audit_events", ["actor_id"])
    op.create_index("ix_audit_events_project_id", "audit_events", ["project_id"])
    op.create_index("ix_audit_events_action", "audit_events", ["action"])
    op.create_index("ix_audit_events_resource_type", "audit_events", ["resource_type"])
    op.create_index("ix_audit_events_resource_id", "audit_events", ["resource_id"])
    op.create_index("ix_audit_events_request_id", "audit_events", ["request_id"])
    op.create_index("ix_audit_events_project_time", "audit_events", ["project_id", "occurred_at"])

    op.add_column("jobs", sa.Column("secret_refs", sa.JSON(), nullable=True))


def downgrade() -> None:
    op.drop_column("jobs", "secret_refs")

    op.drop_index("ix_audit_events_project_time", table_name="audit_events")
    op.drop_index("ix_audit_events_request_id", table_name="audit_events")
    op.drop_index("ix_audit_events_resource_id", table_name="audit_events")
    op.drop_index("ix_audit_events_resource_type", table_name="audit_events")
    op.drop_index("ix_audit_events_action", table_name="audit_events")
    op.drop_index("ix_audit_events_project_id", table_name="audit_events")
    op.drop_index("ix_audit_events_actor_id", table_name="audit_events")
    op.drop_index("ix_audit_events_occurred_at", table_name="audit_events")
    op.drop_table("audit_events")

    op.drop_index("ix_secret_versions_secret_id", table_name="secret_versions")
    op.drop_table("secret_versions")

    op.drop_index("ix_secret_refs_revoked_at", table_name="secret_refs")
    op.drop_index("ix_secret_refs_project_id", table_name="secret_refs")
    op.drop_table("secret_refs")

    postgresql.ENUM("GENERIC", "REGISTRY_CREDENTIALS", "CLOUD_IDENTITY", "ENV_VAR", name="secret_kind").drop(
        op.get_bind(), checkfirst=True
    )
