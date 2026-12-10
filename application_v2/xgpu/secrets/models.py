"""Project-scoped SecretRef and versioned encrypted SecretVersion ORM models (G04)."""

from __future__ import annotations

import enum
from datetime import datetime

from sqlalchemy import Column, DateTime, Enum, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import relationship

from xgpu.db import Base


class SecretKind(str, enum.Enum):
    GENERIC = "GENERIC"
    REGISTRY_CREDENTIALS = "REGISTRY_CREDENTIALS"
    CLOUD_IDENTITY = "CLOUD_IDENTITY"
    ENV_VAR = "ENV_VAR"


class SecretRef(Base):
    """Metadata handle for a project-scoped secret; plaintext is NEVER stored on this row (G04)."""

    __tablename__ = "secret_refs"
    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(128), nullable=False)
    kind = Column(
        Enum(SecretKind, name="secret_kind"),
        nullable=False,
        default=SecretKind.GENERIC,
        server_default=SecretKind.GENERIC.name,
    )
    description = Column(String(500), nullable=True)
    current_version = Column(Integer, nullable=False, default=1)
    created_by_actor = Column(String(128), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    revoked_at = Column(DateTime, nullable=True, index=True)

    versions = relationship(
        "SecretVersion",
        back_populates="secret_ref",
        cascade="all, delete-orphan",
        order_by="SecretVersion.version",
    )

    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_secret_refs_project_name"),)


class SecretVersion(Base):
    """One encrypted version of a SecretRef (authenticated ciphertext bound to project+name+version)."""

    __tablename__ = "secret_versions"
    id = Column(Integer, primary_key=True)
    secret_id = Column(Integer, ForeignKey("secret_refs.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    ciphertext = Column(Text, nullable=False)
    key_id = Column(String(64), nullable=False, default="local-v1")
    created_by_actor = Column(String(128), nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    revoked_at = Column(DateTime, nullable=True)

    secret_ref = relationship("SecretRef", back_populates="versions")

    __table_args__ = (UniqueConstraint("secret_id", "version", name="uq_secret_versions_secret_version"),)
