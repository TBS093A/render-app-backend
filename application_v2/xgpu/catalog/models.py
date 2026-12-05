import enum

from sqlalchemy import Boolean, Column, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from xgpu.db import Base


class StorageType(str, enum.Enum):
    AWS = "AWS"
    MINIO = "MINIO"


class ThreeDModel(Base):
    __tablename__ = "three_d_models"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    name = Column(String, index=True)
    extension = Column(String)
    size = Column(String)  # in MB
    storage_type = Column(Enum(StorageType), default=StorageType.MINIO)
    path = Column(String)
    version = Column(String, default="1.0")
    user = relationship("User", back_populates="three_d_models")
    renders = relationship("ThreeDRender", back_populates="model")


class AiModel(Base):
    __tablename__ = "ai_models"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    name = Column(String, index=True)
    storage_type = Column(Enum(StorageType), default=StorageType.MINIO)
    path = Column(String)
    is_public = Column(Boolean, default=False)
    user = relationship("User", back_populates="ai_models")


class ThreeDRender(Base):
    __tablename__ = "three_d_renders"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    model_id = Column(Integer, ForeignKey("three_d_models.id"))
    # Set when the render was produced by a blender-render job
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="SET NULL"), nullable=True, index=True)
    name = Column(String, index=True)
    storage_type = Column(Enum(StorageType), default=StorageType.MINIO)
    path = Column(String)
    user = relationship("User", back_populates="renders")
    model = relationship("ThreeDModel", back_populates="renders")
