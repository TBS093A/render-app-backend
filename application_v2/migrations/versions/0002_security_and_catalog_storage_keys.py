"""Security hardening and storage-agnostic catalog.

- user session tokens and server (agent) tokens are stored as SHA-256 hashes; existing tokens keep
  working because their hashes are computed here,
- per-user AWS/MinIO key columns and the per-object storage_type are gone: clients only receive
  presigned URLs, and the storage backend is a deployment setting,
- servers.shared (duplicate of is_shared) is gone,
- jobs.idempotency_key (unique per user) for safe retries of POST /jobs,
- deleting a 3D model keeps its renders (model_id is set to NULL).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-05
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

STORAGE_TYPE = postgresql.ENUM("AWS", "MINIO", name="storagetype")
CATALOG_TABLES = ("three_d_models", "ai_models", "three_d_renders")


def _hash_tokens(table: str, unique_constraint: str | None, old_index: str | None) -> None:
    op.add_column(table, sa.Column("token_hash", sa.String(length=64), nullable=True))
    rows = sa.table(table, sa.column("token"), sa.column("token_hash"))
    digest = sa.func.encode(sa.func.sha256(sa.func.convert_to(rows.c.token, "UTF8")), "hex")
    op.execute(rows.update().values(token_hash=digest))
    op.execute(rows.delete().where(rows.c.token_hash.is_(None)))
    op.alter_column(table, "token_hash", nullable=False)
    if unique_constraint:
        op.drop_constraint(unique_constraint, table, type_="unique")
    if old_index:
        op.drop_index(old_index, table_name=table)
    op.create_index(op.f(f"ix_{table}_token_hash"), table, ["token_hash"], unique=True)
    op.drop_column(table, "token")


def upgrade() -> None:
    _hash_tokens("tokens", None, "ix_tokens_token")
    _hash_tokens("servers", "servers_token_key", None)
    op.drop_column("servers", "shared")

    op.drop_column("users", "aws_secret_key")
    op.drop_column("users", "aws_access_key")
    for table in CATALOG_TABLES:
        op.drop_column(table, "storage_type")
    STORAGE_TYPE.drop(op.get_bind(), checkfirst=True)

    op.drop_constraint("three_d_renders_model_id_fkey", "three_d_renders", type_="foreignkey")
    op.create_foreign_key(
        "three_d_renders_model_id_fkey", "three_d_renders", "three_d_models", ["model_id"], ["id"], ondelete="SET NULL"
    )

    op.add_column("jobs", sa.Column("idempotency_key", sa.String(length=128), nullable=True))
    op.create_unique_constraint("uq_jobs_user_idempotency_key", "jobs", ["user_id", "idempotency_key"])


def downgrade() -> None:
    """Hashes cannot be turned back into tokens: every user session is dropped and every server
    gets a new random token (agents have to be re-registered)."""
    op.drop_constraint("uq_jobs_user_idempotency_key", "jobs", type_="unique")
    op.drop_column("jobs", "idempotency_key")

    op.drop_constraint("three_d_renders_model_id_fkey", "three_d_renders", type_="foreignkey")
    op.create_foreign_key("three_d_renders_model_id_fkey", "three_d_renders", "three_d_models", ["model_id"], ["id"])

    STORAGE_TYPE.create(op.get_bind(), checkfirst=True)
    for table in CATALOG_TABLES:
        op.add_column(table, sa.Column("storage_type", STORAGE_TYPE, nullable=True))
        op.execute(sa.table(table, sa.column("storage_type")).update().values(storage_type="MINIO"))
    op.add_column("users", sa.Column("aws_access_key", sa.VARCHAR(), nullable=True))
    op.add_column("users", sa.Column("aws_secret_key", sa.VARCHAR(), nullable=True))

    op.add_column("servers", sa.Column("shared", sa.BOOLEAN(), nullable=True))
    op.add_column("servers", sa.Column("token", sa.VARCHAR(), nullable=True))
    op.execute("UPDATE servers SET token = md5(random()::text || id::text) || md5(random()::text)")
    op.drop_index(op.f("ix_servers_token_hash"), table_name="servers")
    op.create_unique_constraint("servers_token_key", "servers", ["token"])
    op.drop_column("servers", "token_hash")

    op.execute("DELETE FROM tokens")
    op.add_column("tokens", sa.Column("token", sa.VARCHAR(), nullable=True))
    op.drop_index(op.f("ix_tokens_token_hash"), table_name="tokens")
    op.create_index("ix_tokens_token", "tokens", ["token"], unique=True)
    op.drop_column("tokens", "token_hash")
