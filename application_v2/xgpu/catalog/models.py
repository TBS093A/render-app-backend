"""Catalog: users' files in object storage.

Storage keys depend only on the owner and the row id, never on display names, so renaming an
object never has to move files:

- 3D model: ``{user_id}/3d_models/{id}/{version}.{extension}`` (one file per row; a new version
  is a new row),
- AI model: ``{user_id}/ai_models/{id}/`` (a directory: weights, config, tokenizer...),
- render: ``{user_id}/renders/{job_id}/`` (frames written by a blender-render job).
"""

from sqlalchemy import Boolean, Column, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from xgpu.db import Base


class ThreeDModel(Base):
    __tablename__ = "three_d_models"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    name = Column(String, index=True)
    extension = Column(String)
    size = Column(String)  # in MB
    path = Column(String)
    version = Column(String, default="1.0")
    user = relationship("User", back_populates="three_d_models")
    renders = relationship("ThreeDRender", back_populates="model")

    @property
    def storage_prefix(self) -> str:
        return f"{self.user_id}/3d_models/{self.id}/"

    def assign_path(self) -> None:
        """Set ``path`` once the row has an id."""
        self.path = f"{self.storage_prefix}{self.version}.{self.extension}"


class AiModel(Base):
    __tablename__ = "ai_models"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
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
