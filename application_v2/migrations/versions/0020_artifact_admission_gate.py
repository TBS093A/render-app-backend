"""Add source_snapshots, scan_runs, and admission_decisions tables for digest-pinned admission gate (Stage Q3: SEC08).

Revision ID: 0020
Revises: 0019
Create Date: 2026-12-10
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    scan_run_status = sa.Enum("CLEAN", "VULNERABLE", "PARTIAL", "ERROR", name="scan_run_status")
    admission_state = sa.Enum("APPROVED", "REJECTED", "EXPIRED", "REVOKED", name="admission_state")

    op.create_table(
        "source_snapshots",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("repo_url", sa.String(length=512), nullable=False),
        sa.Column("artifact_kind", sa.String(length=32), nullable=False, server_default="repo"),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("artifact_digest", sa.String(length=128), nullable=False),
        sa.Column("adapter_version", sa.String(length=64), nullable=False, server_default="1.0.0"),
        sa.Column("runtime_profile", sa.String(length=64), nullable=False, server_default="untrusted_workload"),
        sa.Column("dependency_digest", sa.String(length=128), nullable=False),
        sa.Column("sbom_digest", sa.String(length=128), nullable=False),
        sa.Column("registry_ref", sa.String(length=512), nullable=True),
        sa.Column("signature_verified", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_source_snapshots_project_id", "source_snapshots", ["project_id"])
    op.create_index("ix_source_snapshots_repo_url", "source_snapshots", ["repo_url"])
    op.create_index("ix_source_snapshots_commit_sha", "source_snapshots", ["commit_sha"])
    op.create_index("ix_source_snapshots_artifact_digest", "source_snapshots", ["artifact_digest"])

    op.create_table(
        "scan_runs",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("snapshot_id", sa.String(length=36), sa.ForeignKey("source_snapshots.id", ondelete="CASCADE"), nullable=False),
        sa.Column("status", scan_run_status, nullable=False),
        sa.Column("policy_version", sa.String(length=64), nullable=False),
        sa.Column("scanner_versions", sa.JSON(), nullable=False),
        sa.Column("coverage", sa.JSON(), nullable=False),
        sa.Column("findings", sa.JSON(), nullable=False),
        sa.Column("sbom_components", sa.JSON(), nullable=False),
        sa.Column("scanned_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_scan_runs_snapshot_id", "scan_runs", ["snapshot_id"])
    op.create_index("ix_scan_runs_status", "scan_runs", ["status"])

    op.create_table(
        "admission_decisions",
        sa.Column("id", sa.String(length=36), primary_key=True),
        sa.Column("snapshot_id", sa.String(length=36), sa.ForeignKey("source_snapshots.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scan_run_id", sa.String(length=36), sa.ForeignKey("scan_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("runtime_profile", sa.String(length=64), nullable=False),
        sa.Column("state", admission_state, nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("decided_by", sa.String(length=128), nullable=False),
        sa.Column("exception_owner", sa.String(length=128), nullable=True),
        sa.Column("exception_reason", sa.String(length=500), nullable=True),
        sa.Column("revoked_reason", sa.String(length=500), nullable=True),
        sa.Column("revoked_at", sa.DateTime(), nullable=True),
        sa.Column("drain_plan", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_admission_decisions_snapshot_id", "admission_decisions", ["snapshot_id"])
    op.create_index("ix_admission_decisions_project_id", "admission_decisions", ["project_id"])
    op.create_index("ix_admission_decisions_runtime_profile", "admission_decisions", ["runtime_profile"])
    op.create_index("ix_admission_decisions_state", "admission_decisions", ["state"])
    op.create_index("ix_admission_decisions_expires_at", "admission_decisions", ["expires_at"])


def downgrade() -> None:
    op.drop_table("admission_decisions")
    op.drop_table("scan_runs")
    op.drop_table("source_snapshots")
    sa.Enum(name="admission_state").drop(op.get_bind(), checkfirst=True)
    sa.Enum(name="scan_run_status").drop(op.get_bind(), checkfirst=True)
