"""Add plugin_installations, plugin_operations, and external host import columns on servers (PLG02, PLG04, INF01).

Revision ID: 0019
Revises: 0018
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    plugin_state_enum = sa.Enum("INSTALLED", "ENABLED", "DISABLED", "DEGRADED", name="plugin_state")
    plugin_health_enum = sa.Enum("UNKNOWN", "HEALTHY", "DEGRADED", "UNREACHABLE", name="plugin_health_status")
    op_status_enum = sa.Enum(
        "PENDING", "RUNNING", "SUCCEEDED", "FAILED", "CANCELLED", "TIMED_OUT", name="plugin_operation_status"
    )

    op.create_table(
        "plugin_installations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plugin_id", sa.String(length=64), nullable=False, unique=True),
        sa.Column("name", sa.String(length=128), nullable=False),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=32), nullable=False, server_default="integration"),
        sa.Column("tool_namespace", sa.String(length=32), nullable=False, unique=True),
        sa.Column("base_url", sa.String(length=512), nullable=True),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("state", plugin_state_enum, nullable=False, server_default="INSTALLED"),
        sa.Column("health_status", plugin_health_enum, nullable=False, server_default="UNKNOWN"),
        sa.Column("last_health_check_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("catalog_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_plugin_installations_plugin_id", "plugin_installations", ["plugin_id"])
    op.create_index("ix_plugin_installations_state", "plugin_installations", ["state"])

    op.create_table(
        "plugin_operations",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column(
            "plugin_id",
            sa.String(length=64),
            sa.ForeignKey("plugin_installations.plugin_id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("operation_name", sa.String(length=128), nullable=False),
        sa.Column("idempotency_key", sa.String(length=128), nullable=True),
        sa.Column("actor_type", sa.String(length=32), nullable=False),
        sa.Column("actor_id", sa.String(length=64), nullable=False),
        sa.Column("caller_plugin_id", sa.String(length=64), nullable=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="SET NULL"), nullable=True),
        sa.Column("correlation_id", sa.String(length=64), nullable=True),
        sa.Column("status", op_status_enum, nullable=False, server_default="PENDING"),
        sa.Column("mode", sa.String(length=16), nullable=False, server_default="async"),
        sa.Column(
            "cancel_semantics",
            sa.String(length=64),
            nullable=False,
            server_default="best_effort_no_auto_rollback",
        ),
        sa.Column("steps", sa.JSON(), nullable=False),
        sa.Column("progress", sa.Float(), nullable=False, server_default="0"),
        sa.Column("deadline_at", sa.DateTime(), nullable=True),
        sa.Column("input_payload", sa.JSON(), nullable=False),
        sa.Column("output_payload", sa.JSON(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("logs_url", sa.String(length=512), nullable=True),
        sa.Column("artifacts", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint(
            "project_id",
            "plugin_id",
            "operation_name",
            "idempotency_key",
            name="uq_plugin_operations_idempotency",
        ),
    )
    op.create_index("ix_plugin_operations_plugin_status", "plugin_operations", ["plugin_id", "status"])
    op.create_index("ix_plugin_operations_project_id", "plugin_operations", ["project_id"])
    op.create_index("ix_plugin_operations_correlation_id", "plugin_operations", ["correlation_id"])

    # External infrastructure import provenance on servers (INF01, ADR A05/A07)
    op.add_column("servers", sa.Column("external_plugin_id", sa.String(length=64), nullable=True))
    op.add_column("servers", sa.Column("external_uid", sa.String(length=128), nullable=True))
    op.add_column("servers", sa.Column("external_resource_version", sa.String(length=64), nullable=True))
    op.add_column("servers", sa.Column("management_mode", sa.String(length=32), nullable=False, server_default="execution"))
    op.add_column("servers", sa.Column("last_observed_at", sa.DateTime(), nullable=True))
    op.create_index(
        "uq_servers_external_plugin_uid",
        "servers",
        ["external_plugin_id", "external_uid"],
        unique=True,
        postgresql_where=sa.text("external_plugin_id IS NOT NULL AND external_uid IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("uq_servers_external_plugin_uid", table_name="servers")
    op.drop_column("servers", "last_observed_at")
    op.drop_column("servers", "management_mode")
    op.drop_column("servers", "external_resource_version")
    op.drop_column("servers", "external_uid")
    op.drop_column("servers", "external_plugin_id")

    op.drop_index("ix_plugin_operations_correlation_id", table_name="plugin_operations")
    op.drop_index("ix_plugin_operations_project_id", table_name="plugin_operations")
    op.drop_index("ix_plugin_operations_plugin_status", table_name="plugin_operations")
    op.drop_table("plugin_operations")

    op.drop_index("ix_plugin_installations_state", table_name="plugin_installations")
    op.drop_index("ix_plugin_installations_plugin_id", table_name="plugin_installations")
    op.drop_table("plugin_installations")

    bind = op.get_bind()
    sa.Enum(name="plugin_operation_status").drop(bind, checkfirst=True)
    sa.Enum(name="plugin_health_status").drop(bind, checkfirst=True)
    sa.Enum(name="plugin_state").drop(bind, checkfirst=True)
