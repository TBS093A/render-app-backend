"""Immutable DatasetVersion snapshots, ArtifactManifest digests & published namespace columns (D01).

Revision ID: 0017
Revises: 0016
Create Date: 2026-12-10
"""

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("datasets", sa.Column("published_prefix", sa.String(), nullable=True))
    op.add_column("datasets", sa.Column("active_version", sa.Integer(), nullable=False, server_default="0"))
    op.add_column("datasets", sa.Column("manifest_sha256", sa.String(length=64), nullable=True))

    op.create_table(
        "dataset_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("dataset_id", sa.Integer(), sa.ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column(
            "parent_version_id", sa.Integer(), sa.ForeignKey("dataset_versions.id", ondelete="SET NULL"), nullable=True
        ),
        sa.Column("published_prefix", sa.String(), nullable=False),
        sa.Column("manifest", sa.JSON(), nullable=False),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column("file_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("size_bytes", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("diff_summary", sa.JSON(), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("dataset_id", "version", name="uq_dataset_versions_dataset_version"),
        sa.UniqueConstraint("published_prefix", name="uq_dataset_versions_published_prefix"),
    )
    op.create_index("ix_dataset_versions_dataset_id", "dataset_versions", ["dataset_id"])
    op.create_index("ix_dataset_versions_manifest_sha256", "dataset_versions", ["manifest_sha256"])


def downgrade() -> None:
    op.drop_index("ix_dataset_versions_manifest_sha256", table_name="dataset_versions")
    op.drop_index("ix_dataset_versions_dataset_id", table_name="dataset_versions")
    op.drop_table("dataset_versions")

    op.drop_column("datasets", "manifest_sha256")
    op.drop_column("datasets", "active_version")
    op.drop_column("datasets", "published_prefix")
