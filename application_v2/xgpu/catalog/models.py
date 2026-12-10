"""Catalog: users' files in object storage.

Storage keys depend only on the owner and the row id, never on display names, so renaming an
object never has to move files:

- 3D model: ``{user_id}/3d_models/{id}/{version}.{extension}`` (one file per row; a new version
  is a new row),
- AI model: ``{user_id}/ai_models/{id}/`` (a directory: weights, config, tokenizer...),
- render: ``{user_id}/renders/{job_id}/`` (frames written by a blender-render job),
- dataset: ``{user_id}/datasets/{id}/`` when uploaded, ``{user_id}/datasets/{job_id}/`` when a job
  produced it (a directory of any files: images, HDRIs, audio, text...).
"""

from datetime import datetime, timezone

from sqlalchemy import JSON, BigInteger, Boolean, Column, DateTime, ForeignKey, Integer, String, UniqueConstraint
from sqlalchemy.orm import relationship

from xgpu.db import Base


class ThreeDModel(Base):
    __tablename__ = "three_d_models"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String, index=True)
    extension = Column(String)
    size = Column(String)  # in MB
    path = Column(String)
    version = Column(String, default="1.0")
    user = relationship("User", back_populates="three_d_models")
    renders = relationship("ThreeDRender", back_populates="model")

    @property
    def storage_prefix(self) -> str:
        """The folder of ``path``: ``<user>/3d_models/<id>/`` for uploads, the job's folder for
        models made by a job (photogrammetry)."""
        if self.path:
            return self.path.rsplit("/", 1)[0] + "/"
        return f"{self.user_id}/3d_models/{self.id}/"

    def assign_path(self) -> None:
        """Set ``path`` once the row has an id."""
        self.path = f"{self.storage_prefix}{self.version}.{self.extension}"


class AiModel(Base):
    __tablename__ = "ai_models"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String, index=True)
    path = Column(String)
    is_public = Column(Boolean, default=False)
    user = relationship("User", back_populates="ai_models")

    @property
    def storage_prefix(self) -> str:
        return self.path

    def assign_path(self) -> None:
        self.path = f"{self.user_id}/ai_models/{self.id}/"


class ThreeDRender(Base):
    __tablename__ = "three_d_renders"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    model_id = Column(Integer, ForeignKey("three_d_models.id", ondelete="SET NULL"), nullable=True)
    # Set when the render was produced by a blender-render job
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String, index=True)
    path = Column(String)
    user = relationship("User", back_populates="renders")
    model = relationship("ThreeDModel", back_populates="renders")

    @property
    def storage_prefix(self) -> str:
        return self.path


class Dataset(Base):
    """A directory of files used as job input (and produced by jobs such as blender-synthetic).

    Files are uploaded to the staging prefix while open; sealing publishes them into an immutable
    versioned namespace ``{user_id}/datasets/{id}/v/{version}/`` with an ``ArtifactManifest`` of
    SHA-256 digests so policies issued before seal can never mutate published versions (D01).
    """

    __tablename__ = "datasets"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"), index=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String, index=True)
    description = Column(String, nullable=True)
    path = Column(String)  # staging upload prefix
    published_prefix = Column(String, nullable=True)  # immutable version namespace once published (D01)
    active_version = Column(Integer, nullable=False, default=0, server_default="0")
    manifest_sha256 = Column(String(64), nullable=True)
    is_public = Column(Boolean, default=False, nullable=False)
    # set by sealing; a dataset written by a job is sealed when the job finishes
    sealed_at = Column(DateTime(timezone=True), nullable=True)
    file_count = Column(Integer, default=0, nullable=False)
    size_bytes = Column(BigInteger, nullable=True)  # None: not measured (written by a job)
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    user = relationship("User", back_populates="datasets")
    versions = relationship(
        "DatasetVersion",
        back_populates="dataset",
        cascade="all, delete-orphan",
        order_by="DatasetVersion.version",
    )

    @property
    def storage_prefix(self) -> str:
        """Published immutable namespace once sealed, otherwise the open staging prefix."""
        return self.published_prefix or self.path

    @property
    def staging_prefix(self) -> str:
        return self.path

    @property
    def sealed(self) -> bool:
        return self.sealed_at is not None

    def assign_path(self) -> None:
        self.path = f"{self.user_id}/datasets/{self.id}/"

    def seal(
        self,
        file_count: int,
        size_bytes: int | None = None,
        *,
        published_prefix: str | None = None,
        version: int | None = None,
        manifest_sha256: str | None = None,
    ) -> None:
        """Freeze the dataset with the published files and optional immutable manifest metadata."""
        self.file_count = file_count
        self.size_bytes = size_bytes
        if published_prefix is not None:
            self.published_prefix = published_prefix
        if version is not None:
            self.active_version = version
        if manifest_sha256 is not None:
            self.manifest_sha256 = manifest_sha256
        self.sealed_at = datetime.now(timezone.utc)


class DatasetVersion(Base):
    """Immutable published snapshot of a Dataset with SHA-256 ArtifactManifest and parent lineage (D01)."""

    __tablename__ = "dataset_versions"
    id = Column(Integer, primary_key=True, index=True)
    dataset_id = Column(Integer, ForeignKey("datasets.id", ondelete="CASCADE"), nullable=False, index=True)
    version = Column(Integer, nullable=False)
    parent_version_id = Column(Integer, ForeignKey("dataset_versions.id", ondelete="SET NULL"), nullable=True)
    published_prefix = Column(String, nullable=False, unique=True)
    manifest = Column(JSON, nullable=False)
    manifest_sha256 = Column(String(64), nullable=False, index=True)
    file_count = Column(Integer, nullable=False, default=0)
    size_bytes = Column(BigInteger, nullable=False, default=0)
    diff_summary = Column(JSON, nullable=True)
    published_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)

    dataset = relationship("Dataset", back_populates="versions")

    __table_args__ = (UniqueConstraint("dataset_id", "version", name="uq_dataset_versions_dataset_version"),)
