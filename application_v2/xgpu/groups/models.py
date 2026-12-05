from sqlalchemy import Boolean, Column, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from xgpu.db import Base
from xgpu.identity.models import UserRole


class Group(Base):
    __tablename__ = "groups"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, unique=True, index=True)
    description = Column(String)
    admin_id = Column(Integer, ForeignKey("users.id"))
    moderator_write_allowed = Column(Boolean, default=False)
    user_write_allowed = Column(Boolean, default=False)
    moderator_remove_allowed = Column(Boolean, default=False)
    user_remove_allowed = Column(Boolean, default=False)
    user_read_allowed = Column(Boolean, default=True)
    moderator_read_allowed = Column(Boolean, default=True)

    admin = relationship("User", back_populates="owned_groups", foreign_keys=[admin_id])
    members = relationship("GroupMember", back_populates="group", cascade="all, delete-orphan")
    three_d_models = relationship("GroupThreeDModel", back_populates="group", cascade="all, delete-orphan")
    ai_models = relationship("GroupAiModel", back_populates="group", cascade="all, delete-orphan")
    datasets = relationship("GroupDataset", back_populates="group", cascade="all, delete-orphan")
    servers = relationship("GroupServer", back_populates="group", cascade="all, delete-orphan")
    renders = relationship("GroupRender", back_populates="group", cascade="all, delete-orphan")
    jobs = relationship("GroupJob", back_populates="group", cascade="all, delete-orphan")


class GroupMember(Base):
    __tablename__ = "group_members"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    role = Column(Enum(UserRole), default=UserRole.USER)

    group = relationship("Group", back_populates="members")
    user = relationship("User", back_populates="group_memberships")


class GroupThreeDModel(Base):
    __tablename__ = "group_three_d_models"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    model_id = Column(Integer, ForeignKey("three_d_models.id", ondelete="CASCADE"))
    group = relationship("Group", back_populates="three_d_models")


class GroupAiModel(Base):
    __tablename__ = "group_ai_models"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    model_id = Column(Integer, ForeignKey("ai_models.id", ondelete="CASCADE"))
    group = relationship("Group", back_populates="ai_models")


class GroupDataset(Base):
    __tablename__ = "group_datasets"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    dataset_id = Column(Integer, ForeignKey("datasets.id", ondelete="CASCADE"))
    group = relationship("Group", back_populates="datasets")


class GroupServer(Base):
    __tablename__ = "group_servers"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    server_id = Column(Integer, ForeignKey("servers.id", ondelete="CASCADE"))
    group = relationship("Group", back_populates="servers")


class GroupRender(Base):
    __tablename__ = "group_renders"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    # Previously pointed at the unused "renders" table; renders live in three_d_renders.
    render_id = Column(Integer, ForeignKey("three_d_renders.id", ondelete="CASCADE"))
    group = relationship("Group", back_populates="renders")


class GroupJob(Base):
    """Replaces GroupTask: tasks used to live in MongoDB, jobs now live in PostgreSQL."""

    __tablename__ = "group_jobs"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    job_id = Column(String(36), ForeignKey("jobs.id", ondelete="CASCADE"))
    group = relationship("Group", back_populates="jobs")
