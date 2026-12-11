"""Multi-tenant models: Organization, Project, ProjectMember, ServiceAccount, AccessToken (G01 + G03)."""

from __future__ import annotations

import enum
from datetime import datetime

from sqlalchemy import (
    JSON,
    Boolean,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from xgpu.db import Base


class ProjectRole(str, enum.Enum):
    """Resource-scoped role within a Project (G01)."""

    OWNER = "OWNER"
    ADMIN = "ADMIN"
    MEMBER = "MEMBER"
    VIEWER = "VIEWER"

    @property
    def can_write(self) -> bool:
        return self in (ProjectRole.OWNER, ProjectRole.ADMIN, ProjectRole.MEMBER)

    @property
    def can_manage(self) -> bool:
        return self in (ProjectRole.OWNER, ProjectRole.ADMIN)


class PrincipalKind(str, enum.Enum):
    """Distinct identity kind so automation (ServiceAccount) is never conflated with humans (G03)."""

    USER = "user"
    PAT = "pat"
    SERVICE_ACCOUNT = "service_account"


# Canonical capability scopes enforced across HTTP, WebSocket, transfer refresh and MCP/plugins.
KNOWN_SCOPES: frozenset[str] = frozenset(
    {
        "jobs:submit",
        "jobs:read",
        "jobs:cancel",
        "datasets:read",
        "datasets:write",
        "models:read",
        "models:write",
        "servers:read",
        "servers:write",
        "servers:manage",
        "pools:read",
        "pools:manage",
        "projects:read",
        "projects:manage",
        "service_accounts:manage",
        "secrets:read",
        "secrets:manage",
        "audit:read",
        "plugins:read",
        "plugins:invoke",
        "plugins:admin",
        "inference:invoke",
        "endpoints:manage",
        "transfer:refresh",
        "admin:users",
    }
)


def validate_scopes(scopes: list[str], *, extra_scopes: frozenset[str] = frozenset()) -> list[str]:
    """Validate and normalize a non-empty list of capability scopes (core + installed plugin scopes)."""
    allowed = KNOWN_SCOPES | extra_scopes
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in scopes or []:
        scope = str(raw).strip()
        if not scope:
            continue
        if scope not in allowed:
            raise ValueError(f"Unknown scope: {scope!r}")
        if scope not in seen:
            seen.add(scope)
            cleaned.append(scope)
    if not cleaned:
        raise ValueError("At least one valid scope is required")
    return cleaned


class Organization(Base):
    """Top-level tenant boundary owning Projects (G01)."""

    __tablename__ = "organizations"
    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(128), unique=True, index=True, nullable=False)
    name = Column(String(200), nullable=False)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    projects = relationship("Project", back_populates="organization", cascade="all, delete-orphan")


class Project(Base):
    """Tenant workspace scoping jobs, datasets, models, endpoints, secrets, quotas & service accounts (G01)."""

    __tablename__ = "projects"
    id = Column(Integer, primary_key=True, index=True)
    organization_id = Column(Integer, ForeignKey("organizations.id", ondelete="CASCADE"), nullable=False, index=True)
    slug = Column(String(128), nullable=False)
    name = Column(String(200), nullable=False)
    description = Column(String(500), nullable=True)
    owner_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    # Optional project-level quota overrides inherited by project jobs
    max_priority = Column(Integer, nullable=True)
    max_guest_tasks = Column(Integer, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    organization = relationship("Organization", back_populates="projects")
    members = relationship("ProjectMember", back_populates="project", cascade="all, delete-orphan")
    service_accounts = relationship("ServiceAccount", back_populates="project", cascade="all, delete-orphan")

    __table_args__ = (UniqueConstraint("organization_id", "slug", name="uq_projects_org_slug"),)


class ProjectMember(Base):
    """User membership and role within a Project (G01)."""

    __tablename__ = "project_members"
    id = Column(Integer, primary_key=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(Enum(ProjectRole, name="project_role"), nullable=False, default=ProjectRole.MEMBER)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    project = relationship("Project", back_populates="members")

    __table_args__ = (UniqueConstraint("project_id", "user_id", name="uq_project_members_project_user"),)


class ServiceAccount(Base):
    """Non-human automation identity strictly scoped to one Project (G03)."""

    __tablename__ = "service_accounts"
    id = Column(Integer, primary_key=True, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    created_by_user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    name = Column(String(128), nullable=False)
    description = Column(String(500), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    revoked_at = Column(DateTime, nullable=True)

    project = relationship("Project", back_populates="service_accounts")
    tokens = relationship("AccessToken", back_populates="service_account", cascade="all, delete-orphan")

    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_service_accounts_project_name"),)


class AccessToken(Base):
    """Scoped Personal Access Token (PAT) or ServiceAccount credential stored only as SHA-256 hash (G03)."""

    __tablename__ = "access_tokens"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(128), nullable=False)
    token_prefix = Column(String(16), nullable=False)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)
    principal_kind = Column(Enum(PrincipalKind, name="principal_kind"), nullable=False)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=True, index=True)
    service_account_id = Column(
        Integer, ForeignKey("service_accounts.id", ondelete="CASCADE"), nullable=True, index=True
    )
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=True, index=True)
    scopes = Column(JSON, nullable=False)
    expires_at = Column(DateTime, nullable=True, index=True)
    revoked_at = Column(DateTime, nullable=True, index=True)
    last_used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    service_account = relationship("ServiceAccount", back_populates="tokens")
