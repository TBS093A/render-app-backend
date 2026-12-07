import enum

from passlib.context import CryptContext
from sqlalchemy import Boolean, Column, DateTime, Enum, ForeignKey, Integer, String
from sqlalchemy.orm import relationship

from xgpu.db import Base

pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def get_password_hash(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


class UserRole(str, enum.Enum):
    USER = "USER"
    PRO_USER = "PRO_USER"
    ADMIN = "ADMIN"
    SUPER_ADMIN = "SUPER_ADMIN"


ADMIN_ROLES = (UserRole.ADMIN, UserRole.SUPER_ADMIN)


class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    login = Column(String, unique=True, index=True)
    password = Column(String)
    email = Column(String, unique=True, index=True)
    avatar = Column(String, nullable=True)  # base64 string
    role = Column(Enum(UserRole), default=UserRole.USER)
    is_active = Column(Boolean, default=True)
    is_banned = Column(Boolean, default=False)
    objections = Column(String, nullable=True)
    # per-user limits (xgpu.quotas); None: the defaults of the role and the settings
    max_priority = Column(Integer, nullable=True)
    max_guest_tasks = Column(Integer, nullable=True)

    tokens = relationship("Token", back_populates="user", cascade="all, delete-orphan")
    three_d_models = relationship("ThreeDModel", back_populates="user")
    ai_models = relationship("AiModel", back_populates="user")
    renders = relationship("ThreeDRender", back_populates="user")
    datasets = relationship("Dataset", back_populates="user")
    servers = relationship("Server", back_populates="user")
    owned_groups = relationship("Group", back_populates="admin", foreign_keys="Group.admin_id")
    group_memberships = relationship("GroupMember", back_populates="user", cascade="all, delete-orphan")

    @property
    def is_admin(self) -> bool:
        return self.role in ADMIN_ROLES

    def verify_password(self, password: str) -> bool:
        return verify_password(password, self.password)


class Token(Base):
    __tablename__ = "tokens"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    expiration = Column(DateTime)
    token_hash = Column(String(64), unique=True, index=True, nullable=False)  # see xgpu.auth.tokens
    user = relationship("User", back_populates="tokens")
