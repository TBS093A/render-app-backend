"""SQLAlchemy persistence models for SourceSnapshot, ScanRun, and AdmissionDecision (Stage Q3: SEC08)."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import JSON, Boolean, Column, DateTime, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from xgpu.db import Base


class ScanRunStatus(str, enum.Enum):
    CLEAN = "CLEAN"
    VULNERABLE = "VULNERABLE"
    PARTIAL = "PARTIAL"
    ERROR = "ERROR"


class AdmissionState(str, enum.Enum):
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    EXPIRED = "EXPIRED"
    REVOKED = "REVOKED"


class SourceSnapshot(Base):
    """Immutable pinned source/artifact snapshot bound to commit SHA, adapter, deps, and runtime profile (SEC08)."""

    __tablename__ = "source_snapshots"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    repo_url = Column(String(512), nullable=False, index=True)
    artifact_kind = Column(String(32), nullable=False, default="repo")
    commit_sha = Column(String(64), nullable=False, index=True)
    artifact_digest = Column(String(128), nullable=False, index=True)
    adapter_version = Column(String(64), nullable=False, default="1.0.0")
    runtime_profile = Column(String(64), nullable=False, default="untrusted_workload")
    dependency_digest = Column(String(128), nullable=False)
    sbom_digest = Column(String(128), nullable=False)
    registry_ref = Column(String(512), nullable=True)  # internal registry digest-pinned ref (never mutable tag)
    signature_verified = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    scan_runs = relationship("ScanRun", back_populates="snapshot", cascade="all, delete-orphan")
    decisions = relationship("AdmissionDecision", back_populates="snapshot", cascade="all, delete-orphan")


class ScanRun(Base):
    """Quarantine scan report attached to a SourceSnapshot (SEC07 -> SEC08)."""

    __tablename__ = "scan_runs"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    snapshot_id = Column(String(36), ForeignKey("source_snapshots.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(Enum(ScanRunStatus, name="scan_run_status"), nullable=False, index=True)
    policy_version = Column(String(64), nullable=False)
    scanner_versions = Column(JSON, nullable=False, default=dict)
    coverage = Column(JSON, nullable=False, default=dict)
    findings = Column(JSON, nullable=False, default=list)
    sbom_components = Column(JSON, nullable=False, default=list)
    scanned_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    snapshot = relationship("SourceSnapshot", back_populates="scan_runs")


class AdmissionDecision(Base):
    """Project- and profile-scoped admission decision pinned to a snapshot and scan run (SEC08).

    Never acts as a global repository trust badge: validity is always scoped to
    ``(project_id, runtime_profile, snapshot.artifact_digest, expires_at)``.
    """

    __tablename__ = "admission_decisions"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    snapshot_id = Column(String(36), ForeignKey("source_snapshots.id", ondelete="CASCADE"), nullable=False, index=True)
    scan_run_id = Column(String(36), ForeignKey("scan_runs.id", ondelete="CASCADE"), nullable=False)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    runtime_profile = Column(String(64), nullable=False, index=True)
    state = Column(Enum(AdmissionState, name="admission_state"), nullable=False, index=True)
    expires_at = Column(DateTime, nullable=False, index=True)
    decided_by = Column(String(128), nullable=False)
    exception_owner = Column(String(128), nullable=True)
    exception_reason = Column(String(500), nullable=True)
    revoked_reason = Column(String(500), nullable=True)
    revoked_at = Column(DateTime, nullable=True)
    drain_plan = Column(JSON, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    snapshot = relationship("SourceSnapshot", back_populates="decisions")
    scan_run = relationship("ScanRun")
