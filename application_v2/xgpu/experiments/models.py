"""SQLAlchemy models for Experiment, ExperimentRun, RunMetric, ModelFamily, and ModelVersion (Stage T1: M01, M02, M04, D02)."""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import relationship

from xgpu.db import Base


class ModelStage(str, enum.Enum):
    STAGING = "STAGING"
    PRODUCTION = "PRODUCTION"
    ARCHIVED = "ARCHIVED"


class Experiment(Base):
    """Logical research experiment grouping multiple Runs and comparisons (M01)."""

    __tablename__ = "experiments"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String(128), nullable=False)
    description = Column(Text, nullable=True)
    tags = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    runs = relationship("ExperimentRun", back_populates="experiment", cascade="all, delete-orphan")


class ExperimentRun(Base):
    """Logical training/evaluation Run spanning multiple execution Attempts across retries (M01, M04)."""

    __tablename__ = "experiment_runs"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    experiment_id = Column(String(36), ForeignKey("experiments.id", ondelete="CASCADE"), nullable=False, index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String(128), nullable=False)
    status = Column(String(32), nullable=False, default="RUNNING", index=True)
    tags = Column(JSON, nullable=False, default=list)
    notes = Column(Text, nullable=True)
    params = Column(JSON, nullable=False, default=dict)
    summary_metrics = Column(JSON, nullable=False, default=dict)
    dataset_version_id = Column(String(64), nullable=True, index=True)
    base_model_version_id = Column(String(36), nullable=True, index=True)
    manifest = Column(JSON, nullable=True)  # Immutable RunManifest snapshot (M04)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    experiment = relationship("Experiment", back_populates="runs")


class RunMetric(Base):
    """Idempotent structured training time-series point keyed by (run_id, name, step, rank) (M02)."""

    __tablename__ = "run_metrics"

    id = Column(Integer, primary_key=True)
    run_id = Column(String(36), ForeignKey("experiment_runs.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(128), nullable=False, index=True)
    step = Column(Integer, nullable=False)
    rank = Column(Integer, nullable=False, default=0)
    value = Column(Float, nullable=False)
    recorded_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (UniqueConstraint("run_id", "name", "step", "rank", name="uq_run_metric_point"),)


class ModelFamily(Base):
    """Named business model family separated from immutable artifact versions (D02)."""

    __tablename__ = "model_families"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    name = Column(String(128), nullable=False)
    framework = Column(String(64), nullable=False, default="pytorch")
    license = Column(String(128), nullable=True)
    model_card = Column(Text, nullable=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    versions = relationship("ModelVersion", back_populates="family", cascade="all, delete-orphan")

    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_model_family_proj_name"),)


class ModelVersion(Base):
    """Immutable versioned model artifact with digest, I/O signature, lineage, aliases & promotions (D02)."""

    __tablename__ = "model_versions"

    id = Column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    family_id = Column(String(36), ForeignKey("model_families.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    artifact_uri = Column(String(512), nullable=False)
    artifact_digest = Column(String(128), nullable=False, index=True)
    io_signature = Column(JSON, nullable=False, default=dict)
    source_run_id = Column(String(36), ForeignKey("experiment_runs.id", ondelete="SET NULL"), nullable=True, index=True)
    base_version_id = Column(String(36), ForeignKey("model_versions.id", ondelete="SET NULL"), nullable=True)
    stage = Column(Enum(ModelStage, name="model_stage"), nullable=False, default=ModelStage.STAGING, index=True)
    aliases = Column(JSON, nullable=False, default=list)
    promotion_history = Column(JSON, nullable=False, default=list)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)

    family = relationship("ModelFamily", back_populates="versions")

    __table_args__ = (UniqueConstraint("family_id", "version", name="uq_model_version_num"),)
