from fastapi import FastAPI, Depends, HTTPException, Body, Query, status, WebSocket, WebSocketDisconnect, Request, Header
from pydantic import BaseModel, Field, validator
from pymongo import MongoClient, ASCENDING, DESCENDING
import psycopg2
from sqlalchemy import create_engine, Column, Integer, String, ForeignKey, Boolean, Enum, JSON, DateTime, or_
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session, relationship
import os
import requests
import pretty_errors
from prometheus_client import Counter, Gauge, generate_latest
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from ldap3 import Server, Connection, ALL, MODIFY_REPLACE
from passlib.hash import ldap_salted_sha1
from datetime import datetime, timedelta
from jose import JWTError, jwt
from typing import Optional, List, Dict, Union
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from passlib.context import CryptContext
from fastapi_utils.tasks import repeat_every
import secrets
import enum
import uuid
import redis
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
import boto3
from botocore.exceptions import ClientError
from minio import Minio
from minio.error import MinioException
import json
import re

# Env Variables
SECRET_KEY = os.getenv("SECRET_KEY")
SECRET_KEY_ALGORITHM = os.getenv("SECRET_KEY_ALGORITHM", default="HS256")

XGPU_SUPER_ADMIN_USERNAME = os.getenv("XGPU_SUPER_ADMIN_USERNAME")
XGPU_SUPER_ADMIN_PASSWORD = os.getenv("XGPU_SUPER_ADMIN_PASSWORD")
XGPU_SUPER_ADMIN_EMAIL = os.getenv("XGPU_SUPER_ADMIN_EMAIL")
AWS_ADMIN_ACCESS_KEY = os.getenv("AWS_ADMIN_ACCESS_KEY")
AWS_ADMIN_SECRET_KEY = os.getenv("AWS_ADMIN_SECRET_KEY")

MINIO_URL = os.getenv("MINIO_URL")
MINIO_ADMIN_ACCESS_KEY = os.getenv("MINIO_ADMIN_ACCESS_KEY")
MINIO_ADMIN_SECRET_KEY = os.getenv("MINIO_ADMIN_SECRET_KEY")

POSTGRESQL_URL = os.getenv("POSTGRESQL_URL")
MONGODB_URL = os.getenv("MONGODB_URL")
JENKINS_RENDER_URL = os.getenv("JENKINS_URL_REDNER_JOB_ENDPOINT_PIPELINE")
JENKINS_AI_URL = os.getenv("JENKINS_URL_AI_JOB_ENDPOINT_PIPELINE")

POSTGRESQL_USERNAME = os.getenv("POSTGRESQL_USERNAME")
POSTGRESQL_PASSWORD = os.getenv("POSTGRESQL_PASSWORD")
POSTGRESQL_DB_NAME = os.getenv("POSTGRESQL_DB_NAME")
MONGODB_DB_NAME = os.getenv("MONGODB_DB_NAME")

POSTGRESQL_URL = f"postgresql://{POSTGRESQL_USERNAME}:{POSTGRESQL_PASSWORD}@{POSTGRESQL_URL}/{POSTGRESQL_DB_NAME}"
MONGODB_URL = f"mongodb://{MONGODB_URL}/{MONGODB_DB_NAME}"

REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6379")

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/token")

engine = create_engine(POSTGRESQL_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()
redis_client = redis.from_url(REDIS_URL)

# Task related enums
class TaskType(str, enum.Enum):
    AI = "AI"
    RENDER_3D = "3D"

class TaskStatus(str, enum.Enum):
    QUEUED = "QUEUED"
    INPROGRESS = "INPROGRESS"
    STOPPED = "STOPPED"
    ERROR = "ERROR"

class WorkerType(str, enum.Enum):
    MASTER = "MASTER"
    SLAVE = "SLAVE"

# Task schemas
class TaskBaseSchema(BaseModel):
    task_type: TaskType
    model_id: int
    params: Dict
    workers_count: Optional[int] = 1

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class TaskRenderSchema(TaskBaseSchema):
    task_type: TaskType = TaskType.RENDER_3D
    render_id: int
    workers_count: Optional[int] = None

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class TaskAISchema(TaskBaseSchema):
    task_type: TaskType = TaskType.AI

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class TaskResponseSchema(BaseModel):
    task_id: str
    server_id: Optional[int]
    user_id: int
    task_type: TaskType
    model_id: int
    render_id: Optional[int]
    params: Dict
    percent_progress: float = 0.0
    operation_logs: str = ""
    status: TaskStatus
    worker_type: WorkerType

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class TaskUpdateSchema(BaseModel):
    status: TaskStatus
    percent_progress: Optional[float] = None
    operation_logs: Optional[str] = None

# Task connection manager
class TaskConnectionManager:
    def __init__(self):
        self.active_connections: Dict[str, List[WebSocket]] = {
            "new_tasks": [],
            "task_updates": {}
        }

    async def connect(self, websocket: WebSocket, connection_type: str, server_id: Optional[int] = None):
        await websocket.accept()
        if connection_type == "new_tasks":
            self.active_connections["new_tasks"].append(websocket)
        elif connection_type == "task_updates" and server_id:
            if server_id not in self.active_connections["task_updates"]:
                self.active_connections["task_updates"][server_id] = []
            self.active_connections["task_updates"][server_id].append(websocket)

    def disconnect(self, websocket: WebSocket, connection_type: str, server_id: Optional[int] = None):
        if connection_type == "new_tasks":
            self.active_connections["new_tasks"].remove(websocket)
        elif connection_type == "task_updates" and server_id and server_id in self.active_connections["task_updates"]:
            self.active_connections["task_updates"][server_id].remove(websocket)
            if not self.active_connections["task_updates"][server_id]:
                del self.active_connections["task_updates"][server_id]

    async def broadcast_new_task(self, task_data: dict):
        for connection in self.active_connections["new_tasks"]:
            await connection.send_json(task_data)

    async def broadcast_task_update(self, server_id: int, task_data: dict):
        if server_id in self.active_connections["task_updates"]:
            for connection in self.active_connections["task_updates"][server_id]:
                await connection.send_json(task_data)

task_manager = TaskConnectionManager()

# MongoDB indexes setup
def setup_mongodb_indexes():
    try:
        # Create indexes for tasks collection
        mongo_db.tasks.create_index([
            ("task_id", ASCENDING),
            ("server_id", ASCENDING),
            ("user_id", ASCENDING),
            ("task_type", ASCENDING),
            ("model_id", ASCENDING),
            ("render_id", ASCENDING)
        ])
        
        # Create compound indexes
        mongo_db.tasks.create_index([("model_id", ASCENDING), ("render_id", ASCENDING)])
        mongo_db.tasks.create_index([("model_id", ASCENDING), ("task_type", ASCENDING)])
        mongo_db.tasks.create_index([("task_type", ASCENDING)])
        mongo_db.tasks.create_index([("user_id", ASCENDING), ("task_type", ASCENDING)])
        mongo_db.tasks.create_index([("server_id", ASCENDING), ("task_type", ASCENDING)])
        mongo_db.tasks.create_index([("task_id", ASCENDING)])
        
    except Exception as e:
        print(f"Error setting up MongoDB indexes: {e}")

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

mongo_client = MongoClient(MONGODB_URL)
mongo_db = mongo_client.render_tasks

app = FastAPI()

# Prometheus metrics
metrics_cpu = Gauge('cpu_usage', 'CPU usage percentage')
metrics_ram = Gauge('ram_usage', 'RAM usage percentage')
metrics_workers = Gauge('active_workers', 'Number of active workers')
metrics_uptime = Gauge('app_uptime', 'Application uptime in seconds')
metrics_sessions = Gauge('active_sessions', 'Number of active user sessions')
metrics_requests = Counter('total_requests', 'Total number of requests received')

########################################
# Database Models
########################################
class UserRole(str, enum.Enum):
    USER = "USER"
    PRO_USER = "PRO_USER"
    ADMIN = "ADMIN"
    SUPER_ADMIN = "SUPER_ADMIN"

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
    aws_secret_key = Column(String)
    aws_access_key = Column(String)
    tokens = relationship("Token", back_populates="user", cascade="all, delete-orphan")
    three_d_models = relationship("ThreeDModel", back_populates="user")
    ai_models = relationship("AiModel", back_populates="user")
    renders = relationship("ThreeDRender", back_populates="user")
    # Dodajemy relacje do grup z forward references
    owned_groups = relationship("Group", back_populates="admin", foreign_keys="Group.admin_id")
    group_memberships = relationship("GroupMember", back_populates="user", cascade="all, delete-orphan")

    def verify_password(self, password: str) -> bool:
        return pwd_context.verify(password, self.password)

class Token(Base):
    __tablename__ = "tokens"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    expiration = Column(DateTime)
    token = Column(String, unique=True, index=True)
    user = relationship("User", back_populates="tokens")

class ModelDB(Base):
    __tablename__ = "models"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))

class RenderDB(Base):
    __tablename__ = "renders"
    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))

class ServerType(str, enum.Enum):
    AI = "AI"
    RENDER = "RENDER"

class ServerStatus(str, enum.Enum):
    ONLINE = "ONLINE"
    OFFLINE = "OFFLINE"

class Server(Base):
    __tablename__ = "servers"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    name = Column(String, index=True)
    gpu = Column(JSON, nullable=True)
    cpu = Column(JSON, nullable=True)
    ram = Column(String)
    type = Column(Enum(ServerType))
    worker_type = Column(Enum(WorkerType), nullable=True)
    description = Column(String)
    shared = Column(Boolean, default=False)
    status = Column(Enum(ServerStatus), default=ServerStatus.OFFLINE)
    token = Column(String, unique=True)
    is_shared = Column(Boolean, default=False)
    tasks_limit = Column(Integer, default=1)
    user = relationship("User", back_populates="servers")

User.servers = relationship("Server", back_populates="user")

class ServerCreateSchema(BaseModel):
    name: str
    type: ServerType
    worker_type: Optional[WorkerType] = None
    description: str
    is_shared: bool = False
    tasks_limit: int = 1

class ServerUpdateSchema(BaseModel):
    name: Optional[str] = None
    type: Optional[ServerType] = None
    description: Optional[str] = None
    is_shared: Optional[bool] = None
    tasks_limit: Optional[int] = None

class ServerSelfUpdateSchema(BaseModel):
    gpu: Optional[Dict] = None
    cpu: Optional[Dict] = None
    ram: str

class ServerResponseSchema(BaseModel):
    id: int
    user_id: int
    name: str
    gpu: Optional[Dict]
    cpu: Optional[Dict]
    ram: Optional[str] = "0"  # Dodajemy wartość domyślną
    type: ServerType
    worker_type: Optional[WorkerType]
    description: str
    shared: bool
    status: ServerStatus
    token: str
    is_shared: bool
    tasks_limit: int

    class Config:
        from_attributes = True

class ServerListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: List[ServerResponseSchema]

class ServerConnectionManager:
    def __init__(self):
        self.active_connections: Dict[int, List[WebSocket]] = {}

    async def connect(self, server_id: int, websocket: WebSocket):
        await websocket.accept()
        if server_id not in self.active_connections:
            self.active_connections[server_id] = []
        self.active_connections[server_id].append(websocket)

    def disconnect(self, server_id: int, websocket: WebSocket):
        if server_id in self.active_connections:
            self.active_connections[server_id].remove(websocket)
            if not self.active_connections[server_id]:
                del self.active_connections[server_id]

    async def broadcast(self, server_id: int, message: dict):
        if server_id in self.active_connections:
            for connection in self.active_connections[server_id]:
                await connection.send_json(message)

server_manager = ServerConnectionManager()

def generate_server_token() -> str:
    return secrets.token_urlsafe(32)

########################################
# Schemas
########################################
class UserAuthSchema(BaseModel):
    username: str
    password: str

class UserRegisterSchema(BaseModel):
    login: str
    email: str
    password: str

class UserUpdateSchema(BaseModel):
    email: Optional[str] = None
    old_password: Optional[str] = None
    new_password: Optional[str] = None
    avatar: Optional[str] = None

class UserDeleteSchema(BaseModel):
    password: str

class UserAdminUpdateSchema(BaseModel):
    email: Optional[str] = None
    password: Optional[str] = None
    role: Optional[UserRole] = None
    is_active: Optional[bool] = None
    is_banned: Optional[bool] = None
    objections: Optional[str] = None
    aws_secret_key: Optional[str] = None
    aws_access_key: Optional[str] = None
    avatar: Optional[str] = None

class UserResponseSchema(BaseModel):
    id: int
    login: str
    email: str
    avatar: Optional[str]
    role: UserRole
    
    class Config:
        from_attributes = True

class UserAdminResponseSchema(BaseModel):
    id: int
    login: str
    email: str
    avatar: Optional[str]
    role: UserRole
    is_active: bool
    is_banned: bool
    objections: Optional[str]
    aws_secret_key: str
    aws_access_key: str
    password: str
    
    class Config:
        from_attributes = True

class ModelCreateSchema(BaseModel):
    name: str
    user_id: int  # fingerprint of user

class ModelUpdateSchema(BaseModel):
    name: Optional[str]
    user_id: Optional[int]

class RenderUpdateSchema(BaseModel):
    name: str  # only name can be updated

class TaskPostPhotoSchema(BaseModel):
    USER_ID: int
    MODEL_ID: int
    RENDER_NAME: str
    progress: float = 0.0
    description: str = ""

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class TaskPostVideoSchema(BaseModel):
    USER_ID: int
    MODEL_ID: int
    RENDER_NAME: str
    FRAME_START: int = 0
    FRAME_END: int
    progress: float = 0.0
    description: str = ""

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class TaskPostAiModelSchema(BaseModel):
    USER_ID: int
    progress: float = 0.0
    description: str = ""

class UserUpdateProfileSchema(BaseModel):
    email: str
    current_password: str
    new_password: str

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

User.three_d_models = relationship("ThreeDModel", back_populates="user")

class ThreeDModelCreateSchema(BaseModel):
    name: str
    extension: str
    size: str
    storage_type: StorageType = StorageType.MINIO

class ThreeDModelUpdateSchema(BaseModel):
    name: Optional[str] = None
    version: Optional[str] = None
    extension: Optional[str] = None
    is_upgrade_file: bool = False

class ThreeDModelResponseSchema(BaseModel):
    id: int
    user_id: int
    name: str
    extension: str
    size: str
    storage_type: StorageType
    path: str
    version: str
    access_key: Optional[str] = None
    secret_key: Optional[str] = None

    class Config:
        from_attributes = True

class ThreeDModelListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: List[ThreeDModelResponseSchema]

class AiModel(Base):
    __tablename__ = "ai_models"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    name = Column(String, index=True)
    storage_type = Column(Enum(StorageType), default=StorageType.MINIO)
    path = Column(String)
    is_public = Column(Boolean, default=False)
    user = relationship("User", back_populates="ai_models")

User.ai_models = relationship("AiModel", back_populates="user")

class AiModelCreateSchema(BaseModel):
    name: str
    storage_type: StorageType = StorageType.MINIO
    is_public: bool = False

class AiModelUpdateSchema(BaseModel):
    name: Optional[str] = None
    is_public: Optional[bool] = None

class AiModelResponseSchema(BaseModel):
    id: int
    user_id: int
    name: str
    storage_type: StorageType
    path: str
    is_public: bool
    access_key: Optional[str] = None
    secret_key: Optional[str] = None

    class Config:
        from_attributes = True

class AiModelListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: List[AiModelResponseSchema]

class ThreeDRender(Base):
    __tablename__ = "three_d_renders"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, ForeignKey("users.id"))
    model_id = Column(Integer, ForeignKey("three_d_models.id"))
    name = Column(String, index=True)
    storage_type = Column(Enum(StorageType), default=StorageType.MINIO)
    path = Column(String)
    user = relationship("User", back_populates="renders")
    model = relationship("ThreeDModel", back_populates="renders")

class ThreeDRenderCreateSchema(BaseModel):
    name: str
    model_id: int
    storage_type: StorageType = StorageType.MINIO

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class ThreeDRenderUpdateSchema(BaseModel):
    name: Optional[str] = None

class ThreeDRenderResponseSchema(BaseModel):
    id: int
    user_id: int
    model_id: int
    name: str
    storage_type: StorageType
    path: str
    access_key: Optional[str] = None
    secret_key: Optional[str] = None

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class ThreeDRenderListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: List[ThreeDRenderResponseSchema]

########################################
# CRUD Classes
########################################
class CRUD:
    def __init__(self, model):
        self.model = model

    def get(self, db: Session, obj_id: int):
        return db.query(self.model).filter(self.model.id == obj_id).first()

    def get_single_object_for_user(self, db: Session, obj_id: int, user_id: int, user_role: str):
        if user_role == "admin":
            return db.query(self.model).filter(self.model.id == obj_id).first()
        else:
            return db.query(self.model).filter(self.model.id == obj_id, self.model.user_id == user_id).first()
        
    def get_objects_list_for_user(self, db: Session, user_id: int, user_role: str):
        if user_role == "admin":
            return db.query(self.model)
        else:
            return db.query(self.model).filter(self.model.user_id == user_id)

    def create(self, db: Session, obj_data: BaseModel):
        obj = self.model(**obj_data.dict())
        db.add(obj)
        db.commit()
        db.refresh(obj)
        return obj

    def update(self, db: Session, obj_id: int, user_id: int, user_role: str, obj_data: dict):
        if user_role == "admin":
            db_obj = db.query(self.model).filter(self.model.id == obj_id).first()
        else:
            db_obj = db.query(self.model).filter(self.model.id == obj_id, self.model.user_id == user_id).first()
        if not db_obj:
            return None
        for key, value in obj_data.items():
            setattr(db_obj, key, value)
        db.commit()
        db.refresh(db_obj)
        return db_obj

    def delete(self, db: Session, obj_id: int, user_id: int, user_role: str):
        if user_role == "admin":
            db_obj = db.query(self.model).filter(self.model.id == obj_id).first()
        else:
            db_obj = db.query(self.model).filter(self.model.id == obj_id, self.model.user_id == user_id).first()
        if db_obj:
            db.delete(db_obj)
            db.commit()
            return True
        return False

models_crud = CRUD(ModelDB)
renders_crud = CRUD(RenderDB)

########################################
# Jenkins minimal
########################################
class JenkinsAPI:
    @staticmethod
    def trigger_render_task(payload):
        response = requests.post(JENKINS_RENDER_URL, json=payload)
        return response.status_code == 200
    
    @staticmethod
    def trigger_ai_task(payload):
        response = requests.post(JENKINS_AI_URL, json=payload)
        return response.status_code == 200

########################################
# LDAP Helper
########################################
def get_ldap_connection():
    server = Server(OPENLDAP_URL, get_info=ALL)
    conn = Connection(server, OPENLDAP_BIND_DN, OPENLDAP_BIND_PASSWORD, auto_bind=True)
    return conn

########################################
# JWT Helper
########################################

def create_access_token(data: dict, expires_delta: timedelta = timedelta(hours=1)):
    to_encode = data.copy()
    to_encode.update({"exp": datetime.utcnow() + expires_delta})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=SECRET_KEY_ALGORITHM)


def decode_token(token: str):
    try:
        decoded = jwt.decode(token, SECRET_KEY, algorithms=[SECRET_KEY_ALGORITHM])
        return decoded
    except JWTError:
        return None


def get_current_user_role(token: str = Depends(oauth2_scheme)) -> str:
    decoded = decode_token(token)
    if not decoded:
        raise HTTPException(status_code=401, detail="Invalid token")
    return decoded.get("role", "user")


def get_current_user_id(token: str = Depends(oauth2_scheme)) -> int:
    decoded = decode_token(token)
    if not decoded:
        raise HTTPException(status_code=401, detail="Invalid token")
    return int(decoded.get("id", 0))

########################################
# Auth / Register / User mgmt
########################################

def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    user = verify_token(token, db)
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return user

def get_current_active_user(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    if current_user.is_banned:
        raise HTTPException(status_code=400, detail="User is banned")
    return current_user

def get_current_admin_user(current_user: User = Depends(get_current_active_user)) -> User:
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(status_code=403, detail="Not enough permissions")
    return current_user

def check_group_permissions(db: Session, group_id: int, user_id: int, required_role: UserRole = None) -> bool:
    """
    Sprawdza uprawnienia użytkownika do grupy.
    Zwraca True jeśli użytkownik ma wymagane uprawnienia, False w przeciwnym razie.
    """
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        return False
    
    # Admin grupy ma wszystkie uprawnienia
    if group.admin_id == user_id:
        return True
    
    # Sprawdź członkostwo w grupie
    member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == user_id
    ).first()
    
    if not member:
        return False
    
    # Jeśli wymagana jest konkretna rola
    if required_role:
        return member.role == required_role
    
    return True

def check_object_permissions(db: Session, group_id: int, user_id: int, object_user_id: int, is_write: bool = False) -> bool:
    """
    Sprawdza uprawnienia użytkownika do obiektu w grupie.
    Zwraca True jeśli użytkownik ma wymagane uprawnienia, False w przeciwnym razie.
    """
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        return False
    
    # Admin grupy ma wszystkie uprawnienia
    if group.admin_id == user_id:
        return True
    
    # Sprawdź członkostwo w grupie
    member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == user_id
    ).first()
    
    if not member:
        return False
    
    # Jeśli użytkownik jest właścicielem obiektu
    if object_user_id == user_id:
        return True
    
    # Sprawdź uprawnienia do zapisu
    if is_write:
        if member.role == UserRole.USER:
            return group.user_write_allowed
        elif member.role == UserRole.PRO_USER:
            return group.moderator_write_allowed
    
    # Dla odczytu zawsze true jeśli jest członkiem grupy
    return True

def check_object_remove_permissions(db: Session, group_id: int, user_id: int, object_user_id: int) -> bool:
    """
    Sprawdza uprawnienia użytkownika do usuwania obiektu w grupie.
    Zwraca True jeśli użytkownik ma wymagane uprawnienia, False w przeciwnym razie.
    """
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        return False
    
    # Admin grupy ma wszystkie uprawnienia
    if group.admin_id == user_id:
        return True
    
    # Jeśli użytkownik jest właścicielem obiektu
    if object_user_id == user_id:
        return True
    
    # Sprawdź członkostwo w grupie
    member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == user_id
    ).first()
    
    if not member:
        return False
    
    # Sprawdź uprawnienia do usuwania w zależności od roli
    if member.role == UserRole.USER:
        return group.user_remove_allowed
    elif member.role == UserRole.PRO_USER:
        return group.moderator_remove_allowed
    
    return False

########################################
# Server token verification
########################################

def verify_server_token(token: str, db: Session) -> Optional[Server]:
    """Weryfikuje token serwera i zwraca obiekt Server jeśli token jest prawidłowy."""
    server = db.query(Server).filter(Server.token == token).first()
    return server

def get_current_server(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> Server:
    """Pobiera aktualny serwer na podstawie tokena."""
    server = verify_server_token(token, db)
    if not server:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid server token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return server

########################################
# Auth / Register / User mgmt
########################################

from fastapi import Form

# Password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

# FastAPI app
app = FastAPI()

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Token verification middleware
@app.middleware("http")
async def verify_token_middleware(request: Request, call_next):
    # Lista endpointów, które nie wymagają żadnego tokenu
    public_paths = ["/register", "/token", "/metrics", "/docs", "/redoc", "/openapi.json"]
    # Lista endpointów, które wymagają tylko tokenu server'a
    server_paths = [
        "/tasks/pop",
        "/tasks/ws/notifications",
        "/tasks/ws/notifications/{_id}",
        "/server/{_id}/self",
        "/server/self",
        "/3d/renders"
    ]
    
    # Lista endpointów, które wymagają tokenu użytkownika lub serwera
    mixed_paths = [
        "/tasks",
        "/tasks/{_id}",
        "/servers/ws/health/{_id}",
        "/servers/ws/tasks/{_id}"
    ]

    def replace_numbers_with_id(path: str) -> str:
        import re
        return re.sub(r'/\d+(\.\d+)?', '/{_id}', path)
    
    current_path = replace_numbers_with_id(request.url.path)
    
    if current_path not in public_paths:
        user_authorization = request.headers.get("Authorization")
        server_authorization = request.headers.get("Server-Token")
        if current_path in server_paths:
            if not server_authorization or not server_authorization.startswith("Bearer "):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Missing or invalid server token"},
                )
        elif current_path in mixed_paths:
            if not user_authorization or not user_authorization.startswith("Bearer "):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Missing or invalid token"},
                    headers={"WWW-Authenticate": "Bearer"},
                )
            if not server_authorization or not server_authorization.startswith("Bearer "):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Missing or invalid server token"},
                )
        else:
            if not user_authorization or not user_authorization.startswith("Bearer "):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Missing or invalid token"},
                    headers={"WWW-Authenticate": "Bearer"},
                )

        if user_authorization:
            if "Bearer " in user_authorization:
                user_token = user_authorization.split(" ")[1]

        if server_authorization:
            if "Bearer " in server_authorization:
                server_token = server_authorization.split(" ")[1]

        db = SessionLocal()
        try:
            # Sprawdź czy ścieżka wymaga tylko tokenu serwera
            if any(current_path.startswith(path) for path in server_paths):
                server = verify_server_token(server_token, db)
                if not server:
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Invalid or expired server token"},
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                request.state.server = server
                request.state.user = None
            # Sprawdź czy ścieżka wymaga tokenu użytkownika lub serwera
            elif any(current_path.startswith(path) for path in mixed_paths):
                # Najpierw spróbuj zweryfikować jako token serwera
                server = verify_server_token(server_token, db)
                if server:
                    request.state.server = server
                    request.state.user = None
                else:
                    # Jeśli nie jest to token serwera, spróbuj zweryfikować jako token użytkownika
                    user = verify_token(user_token, db)
                    if not user:
                        return JSONResponse(
                            status_code=401,
                            content={"detail": "Invalid or expired token"},
                            headers={"WWW-Authenticate": "Bearer"},
                        )
                    request.state.user = user
                    request.state.server = None
            else:
                # Dla pozostałych ścieżek wymagany jest tylko token użytkownika
                user = verify_token(user_token, db)
                if not user:
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Invalid or expired token"},
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                request.state.user = user
                request.state.server = None
        finally:
            db.close()
    
    response = await call_next(request)
    return response

# Authentication endpoints
@app.post("/token")
async def login(
    form_data: OAuth2PasswordRequestForm = Depends(),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.login == form_data.username).first()
    if not user or not user.verify_password(form_data.password):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    if not user.is_active:
        raise HTTPException(status_code=400, detail="User is inactive")
    if user.is_banned:
        raise HTTPException(status_code=400, detail="User is banned")
    
    access_token = create_user_token(user, db)
    return {"access_token": access_token, "token_type": "bearer"}

@app.post("/logout")
async def logout(
    all_devices: bool = False,
    current_user: User = Depends(get_current_active_user),
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db)
):
    if all_devices:
        db.query(Token).filter(Token.user_id == current_user.id).delete()
    else:
        db.query(Token).filter(Token.token == token).delete()
    db.commit()
    return {"message": "Successfully logged out"}

@app.post("/register")
async def register(
    user_data: UserRegisterSchema,
    db: Session = Depends(get_db)
):
    if db.query(User).filter(User.login == user_data.login).first():
        raise HTTPException(status_code=400, detail="Login already registered")
    if db.query(User).filter(User.email == user_data.email).first():
        raise HTTPException(status_code=400, detail="Email already registered")
    
    # Create user
    hashed_password = pwd_context.hash(user_data.password)
    db_user = User(
        login=user_data.login,
        email=user_data.email,
        password=hashed_password,
        role=UserRole.USER,
        is_active=True,
        is_banned=False,
        aws_access_key="",  # Tymczasowo puste
        aws_secret_key=""   # Tymczasowo puste
    )
    
    db.add(db_user)
    db.commit()
    db.refresh(db_user)
    
    return {"message": "User created successfully"}

@app.get("/users/me", response_model=UserResponseSchema)
async def read_user_me(
    current_user: User = Depends(get_current_active_user)
):
    return current_user

@app.put("/users/me")
async def update_user(
    user_data: UserUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    if user_data.email:
        if user_data.old_password is None:
            raise HTTPException(status_code=400, detail="Password required to change email")
        if not current_user.verify_password(user_data.old_password):
            raise HTTPException(status_code=400, detail="Incorrect password")
        if db.query(User).filter(User.email == user_data.email, User.id != current_user.id).first():
            raise HTTPException(status_code=400, detail="Email already registered")
        current_user.email = user_data.email
    
    if user_data.new_password:
        if not user_data.old_password:
            raise HTTPException(status_code=400, detail="Old password required")
        if not current_user.verify_password(user_data.old_password):
            raise HTTPException(status_code=400, detail="Incorrect password")
        current_user.password = pwd_context.hash(user_data.new_password)
    
    if user_data.avatar:
        current_user.avatar = compress_image(user_data.avatar)
    
    db.commit()
    return {"message": "User updated successfully"}

@app.delete("/users/me")
async def delete_user(
    user_data: UserDeleteSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    if not current_user.verify_password(user_data.password):
        raise HTTPException(status_code=400, detail="Incorrect password")
    
    db.delete(current_user)
    db.commit()
    return {"message": "User deleted successfully"}

@app.get("/admin/users", response_model=List[UserAdminResponseSchema])
async def read_users(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    users = db.query(User).offset((page - 1) * limit).limit(limit).all()
    return users

@app.get("/admin/users/{user_id}", response_model=UserAdminResponseSchema)
async def read_user(
    user_id: int,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user

@app.put("/admin/users/{user_id}")
async def update_user_admin(
    user_id: int,
    user_data: UserAdminUpdateSchema,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Check permissions
    if user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        if current_user.role != UserRole.SUPER_ADMIN:
            raise HTTPException(status_code=403, detail="Not authorized to modify admin users")
    
    # Update fields
    for field, value in user_data.dict(exclude_unset=True).items():
        if field == "password" and value:
            setattr(user, field, pwd_context.hash(value))
        else:
            setattr(user, field, value)
    
    db.commit()
    return {"message": "User updated successfully"}

@app.delete("/admin/users/{user_id}")
async def delete_user_admin(
    user_id: int,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db)
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    
    # Check permissions
    if user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        if current_user.role != UserRole.SUPER_ADMIN:
            raise HTTPException(status_code=403, detail="Not authorized to delete admin users")
    
    db.delete(user)
    db.commit()
    return {"message": "User deleted successfully"}

########################################
# Metrics Endpoint
########################################
@app.get("/metrics")
def metrics():
    return generate_latest()

@app.put("/user/profile")
async def update_user_profile(
    profile_data: UserUpdateProfileSchema,
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
    token: str = Depends(oauth2_scheme)
):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    
    if user_id != current_user_id:
        raise HTTPException(status_code=403, detail="Not authorized to update this profile")

    user = db.query(User).filter(User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Verify current password
    if not verify_password(profile_data.current_password, user.password):
        raise HTTPException(status_code=401, detail="Current password is incorrect")

    # Update email and password
    user.email = profile_data.email
    user.password = get_password_hash(profile_data.new_password)
    
    db.commit()
    return {"message": "Profile updated successfully"}

@app.delete("/user/delete")
async def delete_user_account(
    delete_data: UserDeleteSchema,
    current_user_id: int = Depends(get_current_user_id),
    db: Session = Depends(get_db),
    token: str = Depends(oauth2_scheme)
):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    
    if user_id != current_user_id:
        raise HTTPException(status_code=403, detail="Not authorized to delete this account")

    if delete_data.password != "DELETE":
        raise HTTPException(status_code=400, detail="Invalid confirmation text")

    user = db.query(User).filter(User.id == current_user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Delete user's data
    db.query(ModelDB).filter(ModelDB.user_id == current_user_id).delete()
    db.query(RenderDB).filter(RenderDB.user_id == current_user_id).delete()
    db.delete(user)
    
    db.commit()
    return {"message": "Account deleted successfully"}

########################################
#  WebSocket Configuration  #
########################################

class ConnectionManager:
    def __init__(self):
        self.active_connections: List[WebSocket] = []

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.append(websocket)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.remove(websocket)

    async def broadcast(self, message: dict):
        for connection in self.active_connections:
            await connection.send_json(message)

manager = ConnectionManager()

########################################
# Self Server Endpoints
########################################

@app.get("/server/self", response_model=ServerResponseSchema)
def self_get_server(
    token: str = Header(..., alias="Server-Token"),
    db: Session = Depends(get_db)
):
    server_token = token.split(" ")[1]
    server = db.query(Server).filter(Server.token == server_token).first()
    
    if not server:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid server token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    return server

@app.put("/server/{server_id}/self", response_model=ServerResponseSchema)
async def self_update_server(
    server_id: int,
    update_data: ServerSelfUpdateSchema,
    token: str = Header(..., alias="Server-Token"),
    db: Session = Depends(get_db),
):

    server_token = token.split(" ")[1]
    server = db.query(Server).filter(Server.token == server_token).first()
    
    # Sprawdź czy token serwera odpowiada serwerowi, który chcemy zaktualizować
    if server.id != server_id:
        raise HTTPException(status_code=403, detail="Not authorized to update this server")

    # Aktualizuj dane serwera
    server.gpu = update_data.gpu
    server.cpu = update_data.cpu
    server.ram = update_data.ram
    server.status = ServerStatus.ONLINE
    
    db.commit()
    db.refresh(server)
    return server
    
########################################
# Servers Endpoints
########################################

@app.post("/servers", response_model=ServerResponseSchema)
def create_server(
    server: ServerCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź czy typ serwera to AI i czy podano worker_type
    if server.type == ServerType.AI and not server.worker_type:
        raise HTTPException(
            status_code=400,
            detail="Worker type must be specified for AI servers"
        )
    
    # Generuj token serwera
    server_token = generate_server_token()
    
    # Utwórz nowy serwer
    db_server = Server(
        user_id=current_user.id,
        name=server.name,
        type=server.type,
        worker_type=server.worker_type,
        description=server.description,
        is_shared=server.is_shared,
        tasks_limit=server.tasks_limit,
        token=server_token,
        status=ServerStatus.OFFLINE,
        ram="0"  # Dodajemy domyślną wartość dla ram
    )
    
    db.add(db_server)
    db.commit()
    db.refresh(db_server)
    
    return db_server

@app.put("/servers/{server_id}", response_model=ServerResponseSchema)
def update_server(
    server_id: int,
    server: ServerUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia użytkownika
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        db_server = db.query(Server).filter(Server.id == server_id).first()
    else:
        db_server = db.query(Server).filter(
            Server.id == server_id,
            Server.user_id == current_user.id
        ).first()

    if not db_server:
        raise HTTPException(status_code=404, detail="Server not found or not authorized")

    # Aktualizuj tylko podane pola
    update_data = server.dict(exclude_unset=True)
    if not update_data:
        raise HTTPException(status_code=400, detail="No fields to update")

    # Sprawdź czy nie próbujemy zmienić zbyt wielu pól na raz
    if len(update_data) > 1:
        raise HTTPException(status_code=400, detail="Only one field can be updated at a time")

    # Aktualizuj pole
    for field, value in update_data.items():
        setattr(db_server, field, value)
    
    db.commit()
    db.refresh(db_server)
    return db_server

@app.delete("/servers/{server_id}")
def delete_server(
    server_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia użytkownika
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        db_server = db.query(Server).filter(Server.id == server_id).first()
    else:
        db_server = db.query(Server).filter(
            Server.id == server_id,
            Server.user_id == current_user.id
        ).first()

    if not db_server:
        # Sprawdź uprawnienia w grupach
        has_permission = False
        group_servers = db.query(GroupServer).filter(
            GroupServer.server_id == server_id
        ).all()
        
        for group_server in group_servers:
            if check_object_remove_permissions(db, group_server.group_id, current_user.id, db_server.user_id):
                has_permission = True
                break
        
        if not has_permission:
            raise HTTPException(status_code=404, detail="Server not found or not authorized")

    db.delete(db_server)
    db.commit()
    return {"message": "Server deleted successfully"}

@app.get("/servers", response_model=ServerListResponseSchema)
def get_servers(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Przygotuj zapytanie bazowe
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        query = db.query(Server)
    else:
        # Dla zwykłych użytkowników - tylko ich własne serwery
        query = db.query(Server).filter(Server.user_id == current_user.id)
        
        # Sprawdź czy użytkownik ma dostęp do serwerów z grup
        if check_group_read_permissions(db, current_user.id, current_user.role):
            # Pobierz ID serwerów z grup
            group_server_ids = db.query(GroupServer.server_id).join(GroupMember).filter(
                GroupMember.user_id == current_user.id
            ).all()
            group_server_ids = [server_id[0] for server_id in group_server_ids]
            
            # Dodaj serwery z grup do zapytania
            if group_server_ids:
                query = query.union(
                    db.query(Server).filter(Server.id.in_(group_server_ids))
                )
    
    # Oblicz offset
    offset = (page - 1) * limit
    
    # Pobierz serwery z paginacją
    total_count = query.count()
    servers = query.offset(offset).limit(limit).all()
    
    return ServerListResponseSchema(
        page=page,
        limit=limit,
        total_count=total_count,
        items=servers
    )

@app.get("/servers/{server_id}", response_model=ServerResponseSchema)
def get_server(
    server_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz serwer
    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
        
    # Sprawdź uprawnienia
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        pass
    elif server.user_id == current_user.id:
        pass
    else:
        # Sprawdź czy użytkownik ma dostęp do serwera przez grupę
        has_group_access = False
        if check_group_read_permissions(db, current_user.id, current_user.role):
            group_server = db.query(GroupServer).filter(
                GroupServer.server_id == server_id
            ).join(GroupMember).filter(
                GroupMember.user_id == current_user.id
            ).first()
            has_group_access = group_server is not None
            
        if not has_group_access:
            raise HTTPException(status_code=403, detail="Not enough permissions")
            
    return server

@app.websocket("/servers/ws/health/{server_id}")
async def websocket_server_health(
    server_id: int,
    websocket: WebSocket,
    token: str = Query(...),
    db: Session = Depends(get_db)
):
    # Pobierz serwer
    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        await websocket.close(code=4004, reason="Server not found")
        return

    try:
        # Sprawdź czy to token serwera
        if token == server.token:
            await server_manager.connect(server_id, websocket)
            try:
                while True:
                    data = await websocket.receive_json()
                    await server_manager.broadcast(server_id, data)
            except WebSocketDisconnect:
                server_manager.disconnect(server_id, websocket)
            return

        # Jeśli nie jest to token serwera, sprawdź token użytkownika
        decoded = decode_token(token)
        if not decoded:
            await websocket.close(code=4003, reason="Invalid token")
            return

        user_id = int(decoded.get("id", 0))
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            await websocket.close(code=4003, reason="User not found")
            return

        # Sprawdź uprawnienia dostępu
        if not server.is_shared and server.user_id != user.id:
            await websocket.close(code=4003, reason="Not authorized - server is private")
            return

        await server_manager.connect(server_id, websocket)
        try:
            while True:
                await websocket.receive_text()  # Keep connection alive
        except WebSocketDisconnect:
            server_manager.disconnect(server_id, websocket)

    except Exception as e:
        await websocket.close(code=4003, reason=f"Authentication failed: {str(e)}")
        return

@app.websocket("/servers/ws/tasks/{server_id}")
async def websocket_server_tasks(
    server_id: int,
    websocket: WebSocket,
    token: str = Query(...),
    db: Session = Depends(get_db)
):
    # Pobierz serwer
    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        await websocket.close(code=4004, reason="Server not found")
        return

    try:
        # Sprawdź czy to token serwera
        if token == server.token:
            await server_manager.connect(server_id, websocket)
            try:
                while True:
                    data = await websocket.receive_json()
                    if isinstance(data, list):
                        for task_update in data:
                            task_id = task_update.get("_id")
                            if task_id:
                                # Update task in MongoDB
                                collection = mongo_db.render_tasks if server.type == ServerType.RENDER else mongo_db.ai_tasks
                                collection.update_one(
                                    {"_id": task_id, "server_id": server_id},
                                    {"$set": task_update}
                                )
                        await server_manager.broadcast(server_id, data)
            except WebSocketDisconnect:
                server_manager.disconnect(server_id, websocket)
            return

        # Jeśli nie jest to token serwera, sprawdź token użytkownika
        decoded = decode_token(token)
        if not decoded:
            await websocket.close(code=4003, reason="Invalid token")
            return

        user_id = int(decoded.get("id", 0))
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            await websocket.close(code=4003, reason="User not found")
            return

        # Sprawdź uprawnienia dostępu
        if not server.is_shared and server.user_id != user.id:
            await websocket.close(code=4003, reason="Not authorized - server is private")
            return

        await server_manager.connect(server_id, websocket)
        try:
            while True:
                await websocket.receive_text()  # Keep connection alive
        except WebSocketDisconnect:
            server_manager.disconnect(server_id, websocket)

    except Exception as e:
        await websocket.close(code=4003, reason=f"Authentication failed: {str(e)}")
        return

########################################
# Helper Functions
########################################

def create_aws_credentials():
    """Create AWS IAM user with limited permissions and return access/secret keys."""
    try:
        # Initialize IAM client with admin credentials
        iam = boto3.client(
            'iam',
            aws_access_key_id=AWS_ADMIN_ACCESS_KEY,
            aws_secret_access_key=AWS_ADMIN_SECRET_KEY
        )

        # Generate unique username
        username = f"user_{uuid.uuid4().hex[:8]}"

        # Create IAM user
        iam.create_user(UserName=username)

        # Create policy for limited S3 access
        policy_document = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": [
                        "s3:PutObject",
                        "s3:GetObject",
                        "s3:DeleteObject"
                    ],
                    "Resource": [
                        f"arn:aws:s3:::{username}/*"  # Only access to their own bucket
                    ]
                },
                {
                    "Effect": "Allow",
                    "Action": [
                        "s3:ListBucket"
                    ],
                    "Resource": [
                        f"arn:aws:s3:::{username}"
                    ],
                    "Condition": {
                        "StringLike": {
                            "s3:prefix": ["*"]
                        }
                    }
                }
            ]
        }

        # Create policy
        policy_name = f"{username}_policy"
        iam.create_policy(
            PolicyName=policy_name,
            PolicyDocument=json.dumps(policy_document)
        )

        # Attach policy to user
        policy_arn = f"arn:aws:iam::{iam.get_user()['User']['Arn'].split(':')[4]}:policy/{policy_name}"
        iam.attach_user_policy(
            UserName=username,
            PolicyArn=policy_arn
        )

        # Create access key
        response = iam.create_access_key(UserName=username)
        
        return {
            "access_key": response['AccessKey']['AccessKeyId'],
            "secret_key": response['AccessKey']['SecretAccessKey']
        }
    except ClientError as e:
        logger.error(f"Error creating AWS credentials: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail="Failed to create AWS credentials"
        )

def create_minio_credentials():
    """Create MinIO user with limited permissions and return access/secret keys."""
    try:
        # Initialize MinIO admin client
        minioClient = Minio(
            MINIO_URL,
            access_key=MINIO_ADMIN_ACCESS_KEY,
            secret_key=MINIO_ADMIN_SECRET_KEY,
            secure=True  # Use HTTPS
        )

        # Generate unique access and secret keys
        access_key = f"user_{uuid.uuid4().hex[:8]}"
        secret_key = uuid.uuid4().hex

        # Create policy for the user
        policy = {
            "Version": "2012-10-17",
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": [
                        "s3:PutObject",
                        "s3:GetObject",
                        "s3:DeleteObject"
                    ],
                    "Resource": [f"arn:aws:s3:::{access_key}/*"]
                },
                {
                    "Effect": "Allow",
                    "Action": ["s3:ListBucket"],
                    "Resource": [f"arn:aws:s3:::{access_key}"]
                }
            ]
        }

        # Create user and set policy
        minioClient.add_user(access_key, secret_key)
        minioClient.set_policy(access_key, json.dumps(policy))

        return {
            "access_key": access_key,
            "secret_key": secret_key
        }
    except MinioException as e:
        print(f"Error creating MinIO credentials: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail="Failed to create MinIO credentials"
        )

def create_user_token(user: User, db: Session) -> str:
    expiration = datetime.utcnow() + timedelta(hours=3)
    token_data = {
        "sub": user.login,
        "email": user.email,
        "role": user.role,
        "exp": expiration
    }
    token_str = create_access_token(token_data)
    
    db_token = Token(
        user_id=user.id,
        expiration=expiration,
        token=token_str
    )
    db.add(db_token)
    db.commit()
    
    return token_str

def verify_token(token: str, db: Session) -> Optional[User]:
    db_token = db.query(Token).filter(Token.token == token).first()
    if not db_token:
        return None
    
    if db_token.expiration < datetime.utcnow():
        db.delete(db_token)
        db.commit()
        return None
    
    return db_token.user

def cleanup_expired_tokens(db: Session):
    db.query(Token).filter(Token.expiration < datetime.utcnow()).delete()
    db.commit()

def compress_image(image_base64: str, max_size_mb: int = 5) -> str:
    # TODO: Implement image compression
    # This is a placeholder that should be implemented with actual image processing
    return image_base64

# Add scheduled task for token cleanup
@app.on_event("startup")
@repeat_every(seconds=60*60*3)  # Run every 3 hours
def cleanup_tokens_job():
    db = SessionLocal()
    try:
        cleanup_expired_tokens(db)
    finally:
        db.close()

########################################
# 3D Models Endpoints
########################################

@app.get("/3d/models", response_model=ThreeDModelListResponseSchema)
def get_models(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia użytkownika
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        # Dla adminów - wszystkie modele
        query = db.query(ThreeDModel)
    else:
        # Dla zwykłych użytkowników - tylko ich własne modele
        query = db.query(ThreeDModel).filter(ThreeDModel.user_id == current_user.id)
        
        # Sprawdź czy użytkownik ma dostęp do modeli z grup
        if check_group_read_permissions(db, current_user.id, current_user.role):
            # Pobierz ID modeli z grup
            group_model_ids = db.query(GroupThreeDModel.model_id).join(GroupMember).filter(
                GroupMember.user_id == current_user.id
            ).all()
            group_model_ids = [model_id[0] for model_id in group_model_ids]
            
            # Dodaj modele z grup do zapytania
            if group_model_ids:
                query = query.union(
                    db.query(ThreeDModel).filter(ThreeDModel.id.in_(group_model_ids))
                )
    
    # Oblicz offset
    offset = (page - 1) * limit
    
    # Pobierz modele z paginacją
    total_count = query.count()
    models = query.offset(offset).limit(limit).all()
    
    return ThreeDModelListResponseSchema(
        page=page,
        limit=limit,
        total_count=total_count,
        items=models
    )

@app.get("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def get_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz model
    model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
        
    # Sprawdź uprawnienia
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        pass
    elif model.user_id == current_user.id:
        pass
    else:
        # Sprawdź czy użytkownik ma dostęp do modelu przez grupę
        has_group_access = False
        if check_group_read_permissions(db, current_user.id, current_user.role):
            group_model = db.query(GroupThreeDModel).filter(
                GroupThreeDModel.model_id == model_id
            ).join(GroupMember).filter(
                GroupMember.user_id == current_user.id
            ).first()
            has_group_access = group_model is not None
            
        if not has_group_access:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Dodaj klucze dostępu do odpowiedzi
    response = ThreeDModelResponseSchema.from_orm(model)
    if model.storage_type == StorageType.AWS:
        response.access_key = current_user.aws_access_key
        response.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response.access_key = MINIO_ADMIN_ACCESS_KEY
        response.secret_key = MINIO_ADMIN_SECRET_KEY
        
    return response

@app.post("/3d/models", response_model=ThreeDModelResponseSchema)
def create_model(
    model_data: ThreeDModelCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Utwórz ścieżkę do pliku
    file_name = f"1.0.{model_data.extension}"
    model_path = f"{current_user.id}/3d_models/{model_data.name}/{file_name}"
    
    # Utwórz nowy model
    new_model = ThreeDModel(
        user_id=current_user.id,
        name=model_data.name,
        extension=model_data.extension,
        size=model_data.size,
        storage_type=model_data.storage_type,
        path=model_path,
        version="1.0"
    )
    
    db.add(new_model)
    db.commit()
    db.refresh(new_model)
    
    # Przygotuj odpowiedź z kluczami dostępu
    response_model = ThreeDModelResponseSchema.from_orm(new_model)
    if model_data.storage_type == StorageType.AWS:
        response_model.access_key = current_user.aws_access_key
        response_model.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response_model.access_key = MINIO_ADMIN_ACCESS_KEY
        response_model.secret_key = MINIO_ADMIN_SECRET_KEY
    
    return response_model

@app.put("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def update_model(
    model_id: int,
    model_data: ThreeDModelUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz istniejący model
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    else:
        model = db.query(ThreeDModel).filter(
            ThreeDModel.id == model_id,
            ThreeDModel.user_id == current_user.id
        ).first()
    
    if not model:
        raise HTTPException(status_code=404, detail="Model not found or access denied")
    
    if model_data.is_upgrade_file:
        # Tworzenie nowego modelu jako nowej wersji
        new_model = ThreeDModel(
            user_id=model.user_id,
            name=model_data.name or model.name,
            extension=model_data.extension or model.extension,
            size=model.size,
            storage_type=model.storage_type,
            version=model_data.version or str(float(model.version) + 0.1),
            path=f"{model.user_id}/3d_models/{model_data.name or model.name}/{model_data.version or str(float(model.version) + 0.1)}.{model_data.extension or model.extension}"
        )
        
        db.add(new_model)
        db.commit()
        db.refresh(new_model)
        
        # Przygotuj odpowiedź z kluczami dostępu
        response_model = ThreeDModelResponseSchema.from_orm(new_model)
    else:
        # Aktualizacja istniejącego modelu
        if model_data.name:
            model.name = model_data.name
            # Aktualizacja ścieżki
            model.path = f"{model.user_id}/3d_models/{model.name}/{model.version}.{model.extension}"
        
        if model_data.version:
            model.version = model_data.version
            # Aktualizacja ścieżki
            model.path = f"{model.user_id}/3d_models/{model.name}/{model.version}.{model.extension}"
        
        if model_data.extension:
            model.extension = model_data.extension
            # Aktualizacja ścieżki
            model.path = f"{model.user_id}/3d_models/{model.name}/{model.version}.{model.extension}"
        
        db.commit()
        db.refresh(model)
        response_model = ThreeDModelResponseSchema.from_orm(model)
    
    # Dodaj odpowiednie klucze dostępu
    if model.storage_type == StorageType.AWS:
        response_model.access_key = current_user.aws_access_key
        response_model.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response_model.access_key = MINIO_ADMIN_ACCESS_KEY
        response_model.secret_key = MINIO_ADMIN_SECRET_KEY
    
    return response_model

@app.delete("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def delete_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz model do usunięcia
    model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")

    # Sprawdź uprawnienia użytkownika
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        # Sprawdź czy użytkownik jest właścicielem
        if model.user_id != current_user.id:
            # Sprawdź uprawnienia w grupach
            has_permission = False
            group_models = db.query(GroupThreeDModel).filter(
                GroupThreeDModel.model_id == model_id
            ).all()
            
            for group_model in group_models:
                if check_object_remove_permissions(db, group_model.group_id, current_user.id, model.user_id):
                    has_permission = True
                    break
            
            if not has_permission:
                raise HTTPException(status_code=403, detail="Not enough permissions")

    # Dodaj klucze dostępu do storage przed usunięciem
    if model.storage_type == StorageType.MINIO:
        model.access_key = MINIO_ADMIN_ACCESS_KEY
        model.secret_key = MINIO_ADMIN_SECRET_KEY
    else:
        model.access_key = current_user.aws_access_key
        model.secret_key = current_user.aws_secret_key

    # Usuń model
    db.delete(model)
    db.commit()

    return model

########################################
# 3D Renders Endpoints
########################################

@app.get("/3d/renders", response_model=ThreeDRenderListResponseSchema)
def get_renders(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Przygotuj zapytanie bazowe
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        query = db.query(ThreeDRender)
    else:
        # Dla zwykłych użytkowników - tylko ich własne rendery
        query = db.query(ThreeDRender).filter(ThreeDRender.user_id == current_user.id)
        
        # Sprawdź czy użytkownik ma dostęp do renderów z grup
        if check_group_read_permissions(db, current_user.id, current_user.role):
            # Pobierz ID renderów z grup
            group_render_ids = db.query(GroupRender.render_id).join(GroupMember).filter(
                GroupMember.user_id == current_user.id
            ).all()
            group_render_ids = [render_id[0] for render_id in group_render_ids]
            
            # Dodaj rendery z grup do zapytania
            if group_render_ids:
                query = query.union(
                    db.query(ThreeDRender).filter(ThreeDRender.id.in_(group_render_ids))
                )
    
    # Oblicz offset
    offset = (page - 1) * limit
    
    # Pobierz rendery z paginacją
    total_count = query.count()
    renders = query.offset(offset).limit(limit).all()
    
    return ThreeDRenderListResponseSchema(
        page=page,
        limit=limit,
        total_count=total_count,
        items=renders
    )

@app.get("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def get_render(
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz render
    render = db.query(ThreeDRender).filter(ThreeDRender.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")
        
    # Sprawdź uprawnienia
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        pass
    elif render.user_id == current_user.id:
        pass
    else:
        # Sprawdź czy użytkownik ma dostęp do renderu przez grupę
        has_group_access = False
        if check_group_read_permissions(db, current_user.id, current_user.role):
            group_render = db.query(GroupRender).filter(
                GroupRender.render_id == render_id
            ).join(GroupMember).filter(
                GroupMember.user_id == current_user.id
            ).first()
            has_group_access = group_render is not None
            
        if not has_group_access:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Dodaj klucze dostępu do odpowiedzi
    response = ThreeDRenderResponseSchema.from_orm(render)
    if render.storage_type == StorageType.AWS:
        response.access_key = current_user.aws_access_key
        response.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response.access_key = MINIO_ADMIN_ACCESS_KEY
        response.secret_key = MINIO_ADMIN_SECRET_KEY
        
    return response

@app.post("/3d/renders", response_model=ThreeDRenderResponseSchema)
def create_render(
    render_data: ThreeDRenderCreateSchema,
    current_server: Server = Depends(get_current_server),
    db: Session = Depends(get_db)
):
    # Sprawdź czy model istnieje
    model = db.query(ThreeDModel).filter(ThreeDModel.id == render_data.model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")

    # Utwórz ścieżkę do pliku
    path = f"{model.user_id}/3d_renders/{render_data.name}"

    # Utwórz nowy render
    render = ThreeDRender(
        user_id=model.user_id,
        model_id=model.id,
        name=render_data.name,
        storage_type=render_data.storage_type,
        path=path
    )

    db.add(render)
    db.commit()
    db.refresh(render)

    # Dodaj klucze dostępu do storage
    if render.storage_type == StorageType.MINIO:
        render.access_key = MINIO_ADMIN_ACCESS_KEY
        render.secret_key = MINIO_ADMIN_SECRET_KEY
    else:
        render.access_key = model.user.aws_access_key
        render.secret_key = model.user.aws_secret_key

    return render

@app.put("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def update_render(
    render_id: int,
    render_data: ThreeDRenderUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz render
    render = db.query(ThreeDRender).filter(ThreeDRender.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")

    # Sprawdź uprawnienia użytkownika
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN] and render.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not enough permissions")

    # Aktualizuj nazwę i ścieżkę
    if render_data.name:
        old_path = render.path
        render.name = render_data.name
        render.path = f"{render.user_id}/3d_renders/{render_data.name}"

        # TODO: Implement storage file rename logic here
        # This would involve using the appropriate storage client (AWS/MinIO)
        # to rename the file from old_path to render.path

    db.commit()
    db.refresh(render)

    # Dodaj klucze dostępu do storage
    if render.storage_type == StorageType.MINIO:
        render.access_key = MINIO_ADMIN_ACCESS_KEY
        render.secret_key = MINIO_ADMIN_SECRET_KEY
    else:
        render.access_key = current_user.aws_access_key
        render.secret_key = current_user.aws_secret_key

    return render

@app.delete("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def delete_render(
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz render
    render = db.query(ThreeDRender).filter(ThreeDRender.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")

    # Sprawdź uprawnienia użytkownika
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        # Sprawdź czy użytkownik jest właścicielem
        if render.user_id != current_user.id:
            # Sprawdź uprawnienia w grupach
            has_permission = False
            group_renders = db.query(GroupRender).filter(
                GroupRender.render_id == render_id
            ).all()
            
            for group_render in group_renders:
                if check_object_remove_permissions(db, group_render.group_id, current_user.id, render.user_id):
                    has_permission = True
                    break
            
            if not has_permission:
                raise HTTPException(status_code=403, detail="Not enough permissions")

    # Dodaj klucze dostępu do storage przed usunięciem
    if render.storage_type == StorageType.MINIO:
        render.access_key = MINIO_ADMIN_ACCESS_KEY
        render.secret_key = MINIO_ADMIN_SECRET_KEY
    else:
        render.access_key = current_user.aws_access_key
        render.secret_key = current_user.aws_secret_key

    # Usuń render
    db.delete(render)
    db.commit()

    return render

########################################
# AI Models Endpoints
########################################

@app.get("/ai/models", response_model=AiModelListResponseSchema)
def get_ai_models(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Dla adminów - wszystkie modele
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        query = db.query(AiModel)
    else:
        # Dla zwykłych użytkowników - tylko ich własne modele
        query = db.query(AiModel).filter(AiModel.user_id == current_user.id)
        
        # Sprawdź czy użytkownik ma dostęp do modeli z grup
        if check_group_read_permissions(db, current_user.id, current_user.role):
            # Pobierz ID modeli z grup
            group_model_ids = db.query(GroupAiModel.model_id).join(GroupMember).filter(
                GroupMember.user_id == current_user.id
            ).all()
            group_model_ids = [model_id[0] for model_id in group_model_ids]
            
            # Dodaj modele z grup do zapytania
            if group_model_ids:
                query = query.union(
                    db.query(AiModel).filter(AiModel.id.in_(group_model_ids))
                )
    
    # Oblicz offset
    offset = (page - 1) * limit
    
    # Pobierz modele z paginacją
    total_count = query.count()
    models = query.offset(offset).limit(limit).all()
    
    return AiModelListResponseSchema(
        page=page,
        limit=limit,
        total_count=total_count,
        items=models
    )

@app.get("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def get_ai_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz model
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
        
    # Sprawdź uprawnienia
    if current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        pass
    elif model.user_id == current_user.id:
        pass
    else:
        # Sprawdź czy użytkownik ma dostęp do modelu przez grupę
        has_group_access = False
        if check_group_read_permissions(db, current_user.id, current_user.role):
            group_model = db.query(GroupAiModel).filter(
                GroupAiModel.model_id == model_id
            ).join(GroupMember).filter(
                GroupMember.user_id == current_user.id
            ).first()
            has_group_access = group_model is not None
            
        if not has_group_access:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Dodaj klucze dostępu do odpowiedzi
    response = AiModelResponseSchema.from_orm(model)
    if model.storage_type == StorageType.AWS:
        response.access_key = current_user.aws_access_key
        response.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response.access_key = MINIO_ADMIN_ACCESS_KEY
        response.secret_key = MINIO_ADMIN_SECRET_KEY
        
    return response

@app.post("/ai/models", response_model=AiModelResponseSchema)
def create_ai_model(
    model_data: AiModelCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Utwórz ścieżkę do pliku
    model_path = f"{current_user.id}/ai_models/{model_data.name}"
    
    # Utwórz nowy model
    new_model = AiModel(
        user_id=current_user.id,
        name=model_data.name,
        storage_type=model_data.storage_type,
        path=model_path,
        is_public=model_data.is_public
    )
    
    db.add(new_model)
    db.commit()
    db.refresh(new_model)
    
    # Przygotuj odpowiedź z kluczami dostępu
    response_model = AiModelResponseSchema.from_orm(new_model)
    if model_data.storage_type == StorageType.AWS:
        response_model.access_key = current_user.aws_access_key
        response_model.secret_key = current_user.aws_secret_key
    else:  # MINIO
        response_model.access_key = MINIO_ADMIN_ACCESS_KEY
        response_model.secret_key = MINIO_ADMIN_SECRET_KEY
    
    return response_model

@app.put("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def update_ai_model(
    model_id: int,
    model_data: AiModelUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz istniejący model
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    # Sprawdź uprawnienia do edycji
    if not (current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN] or 
            model.user_id == current_user.id):
        raise HTTPException(status_code=403, detail="Not authorized to modify this model")
    
    # Aktualizuj model
    if model_data.name:
        model.name = model_data.name
        # Aktualizuj ścieżkę
        model.path = f"{model.user_id}/ai_models/{model.name}"
    
    if model_data.is_public is not None:
        model.is_public = model_data.is_public
    
    db.commit()
    db.refresh(model)
    
    # Przygotuj odpowiedź
    response_model = AiModelResponseSchema.from_orm(model)
    if model.user_id == current_user.id:
        if model.storage_type == StorageType.AWS:
            response_model.access_key = current_user.aws_access_key
            response_model.secret_key = current_user.aws_secret_key
        else:  # MINIO
            response_model.access_key = MINIO_ADMIN_ACCESS_KEY
            response_model.secret_key = MINIO_ADMIN_SECRET_KEY
    
    return response_model

@app.delete("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def delete_ai_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz model do usunięcia
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    # Sprawdź uprawnienia do usunięcia
    if not (current_user.role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]):
        # Sprawdź czy użytkownik jest właścicielem
        if model.user_id != current_user.id:
            # Sprawdź uprawnienia w grupach
            has_permission = False
            group_models = db.query(GroupAiModel).filter(
                GroupAiModel.model_id == model_id
            ).all()
            
            for group_model in group_models:
                if check_object_remove_permissions(db, group_model.group_id, current_user.id, model.user_id):
                    has_permission = True
                    break
            
            if not has_permission:
                raise HTTPException(status_code=403, detail="Not authorized to delete this model")
    
    # Przygotuj odpowiedź przed usunięciem
    response_model = AiModelResponseSchema.from_orm(model)
    if model.user_id == current_user.id:
        if model.storage_type == StorageType.AWS:
            response_model.access_key = current_user.aws_access_key
            response_model.secret_key = current_user.aws_secret_key
        else:  # MINIO
            response_model.access_key = MINIO_ADMIN_ACCESS_KEY
            response_model.secret_key = MINIO_ADMIN_SECRET_KEY
    
    # Usuń model z bazy
    db.delete(model)
    db.commit()
    
    return response_model


########################################
# Tasks Endpoints
########################################

@app.get("/tasks")
async def get_tasks(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    task_type: Optional[TaskType] = None,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Przygotuj filtr bazowy
    filter_query = {}
    if task_type:
        filter_query["task_type"] = task_type

    # Zastosuj filtrowanie na podstawie roli użytkownika
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        filter_query["user_id"] = current_user.id

    # Wykonaj zapytanie z paginacją
    total_count = mongo_db.tasks.count_documents(filter_query)
    cursor = mongo_db.tasks.find(filter_query).skip((page - 1) * limit).limit(limit)
    
    return {
        "page": page,
        "limit": limit,
        "total_count": total_count,
        "items": list(cursor)
    }

@app.get("/tasks/{task_id}")
async def get_task(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz task
    task = mongo_db.tasks.find_one({"_id.task_id": task_id})
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # Sprawdź uprawnienia
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN] and task["_id"]["user_id"] != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to access this task")

    return task

@app.post("/tasks")
async def create_task(
    task_data: Union[TaskRenderSchema, TaskAISchema],
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Generuj task_id
    task_id = str(uuid.uuid4())
    
    # Przygotuj bazowy dokument
    base_task = {
        "_id": {
            "task_id": task_id,
            "user_id": current_user.id,
            "task_type": task_data.task_type,
            "model_id": task_data.model_id
        },
        "params": task_data.params,
        "percent_progress": 0.0,
        "operation_logs": "",
        "status": TaskStatus.QUEUED
    }

    tasks_to_create = []
    
    if isinstance(task_data, TaskRenderSchema):
        # Dla zadań renderowania 3D
        base_task["_id"]["render_id"] = task_data.render_id
        base_task["worker_type"] = WorkerType.MASTER
        tasks_to_create.append(base_task)
    else:
        # Dla zadań AI
        workers_count = max(1, task_data.workers_count)
        for i in range(workers_count):
            task_copy = base_task.copy()
            task_copy["worker_type"] = WorkerType.MASTER if i == 0 else WorkerType.SLAVE
            task_copy["_id"] = base_task["_id"].copy()
            task_copy["_id"]["task_id"] = str(uuid.uuid4())
            tasks_to_create.append(task_copy)

    # Dodaj taski do MongoDB
    mongo_db.tasks.insert_many(tasks_to_create)

    # Dodaj taski do Redis
    for task in tasks_to_create:
        redis_client.lpush("task_queue", task["_id"]["task_id"])

    # Wyślij notyfikację przez WebSocket
    for task in tasks_to_create:
        await task_manager.broadcast_new_task(task)

    return {"tasks": tasks_to_create}

@app.put("/tasks/{task_id}")
async def update_task(
    task_id: str,
    update_data: TaskUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz task
    task = mongo_db.tasks.find_one({"_id.task_id": task_id})
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # Sprawdź uprawnienia
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN] and task["_id"]["user_id"] != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to update this task")

    # Sprawdź czy task może być zaktualizowany
    if task["status"] == TaskStatus.QUEUED:
        raise HTTPException(status_code=400, detail="Cannot update queued task")
    if task["status"] == TaskStatus.ERROR:
        raise HTTPException(status_code=400, detail="Cannot update task in error state")
    if task["status"] == update_data.status:
        return {"message": "Task is already in this status"}

    # Przygotuj aktualizację
    update_fields = {"status": update_data.status}
    if update_data.percent_progress is not None:
        update_fields["percent_progress"] = update_data.percent_progress
    if update_data.operation_logs is not None:
        update_fields["operation_logs"] = update_data.operation_logs

    # Aktualizuj task
    mongo_db.tasks.update_one(
        {"_id.task_id": task_id},
        {"$set": update_fields}
    )

    # Jeśli status zmienia się na STOPPED, wyślij notyfikację
    if update_data.status == TaskStatus.STOPPED and task["server_id"]:
        await task_manager.broadcast_task_update(task["server_id"], {
            "task_id": task_id,
            "action": "stop"
        })

    return {"message": "Task updated successfully"}

@app.delete("/tasks/{task_id}")
async def delete_task(
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz task
    task = mongo_db.tasks.find_one({"_id.task_id": task_id})
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    # Sprawdź uprawnienia
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN] and task["_id"]["user_id"] != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to delete this task")

    # Jeśli task jest w trakcie wykonywania, wyślij notyfikację o zatrzymaniu
    if task["status"] == TaskStatus.INPROGRESS and task.get("server_id"):
        await task_manager.broadcast_task_update(task["server_id"], {
            "task_id": task_id,
            "action": "stop"
        })

    # Jeśli task jest w kolejce, usuń go z Redis
    if task["status"] == TaskStatus.QUEUED:
        redis_client.lrem("task_queue", 0, task_id)

    # Usuń task z MongoDB
    mongo_db.tasks.delete_one({"_id.task_id": task_id})

    return {"message": "Task deleted successfully"}

@app.post("/tasks/pop")
async def pop_task(
    current_server: Server = Depends(get_current_server),
    db: Session = Depends(get_db)
):
    # Pobierz task_id z Redis
    task_id = redis_client.rpop("task_queue")
    if not task_id:
        raise HTTPException(status_code=404, detail="No tasks in queue")

    task_id = task_id.decode('utf-8')

    # Zaktualizuj task w MongoDB
    result = mongo_db.tasks.find_one_and_update(
        {"_id.task_id": task_id},
        {
            "$set": {
                "server_id": current_server.id,
                "status": TaskStatus.INPROGRESS
            }
        },
        return_document=True
    )

    if not result:
        raise HTTPException(status_code=404, detail="Task not found")

    return result

@app.websocket("/tasks/ws/notifications")
async def websocket_task_new_notifications(
    websocket: WebSocket,
    db: Session = Depends(get_db)
):
    await task_manager.connect(websocket, "new_tasks")
    try:
        while True:
            await websocket.receive_text()  # Keep connection alive
    except WebSocketDisconnect:
        task_manager.disconnect(websocket, "new_tasks")

@app.websocket("/tasks/ws/notifications/{server_id}")
async def websocket_task_updates_notifications(
    websocket: WebSocket,
    server_id: int,
    db: Session = Depends(get_db)
):
    await task_manager.connect(websocket, "task_updates", server_id)
    try:
        while True:
            await websocket.receive_text()  # Keep connection alive
    except WebSocketDisconnect:
        task_manager.disconnect(websocket, "task_updates", server_id)

# Inicjalizacja super admina
def setup_super_admin(db: Session):
    """Inicjalizuje lub aktualizuje super admina w bazie danych."""
    try:
        # Sprawdź czy istnieje super admin
        super_admin = db.query(User).filter(User.role == UserRole.SUPER_ADMIN).first()
        
        if super_admin:
            # Jeśli istnieje, zaktualizuj jego dane
            super_admin.login = XGPU_SUPER_ADMIN_USERNAME
            super_admin.email = f"{XGPU_SUPER_ADMIN_EMAIL}"
            super_admin.password = pwd_context.hash(XGPU_SUPER_ADMIN_PASSWORD)
            super_admin.is_active = True
            super_admin.is_banned = False
            db.commit()
            print(f"Super admin {XGPU_SUPER_ADMIN_USERNAME} został zaktualizowany pomyślnie.")
        else:
            # Jeśli nie istnieje, utwórz nowego
            hashed_password = pwd_context.hash(XGPU_SUPER_ADMIN_PASSWORD)
            new_super_admin = User(
                login=XGPU_SUPER_ADMIN_USERNAME,
                email=f"{XGPU_SUPER_ADMIN_EMAIL}",
                password=hashed_password,
                role=UserRole.SUPER_ADMIN,
                is_active=True,
                is_banned=False,
                aws_access_key="",
                aws_secret_key=""
            )
            
            db.add(new_super_admin)
            db.commit()
            print(f"Super admin {XGPU_SUPER_ADMIN_USERNAME} został utworzony pomyślnie.")
        
    except Exception as e:
        print(f"Błąd podczas inicjalizacji super admina: {str(e)}")
        db.rollback()

# Dodaj inicjalizację indeksów MongoDB oraz PostgreSQL przy starcie aplikacji
@app.on_event("startup")
async def startup_event():
    # Inicjalizacja tabel PostgreSQL
    Base.metadata.create_all(bind=engine)
    
    # Inicjalizacja indeksów MongoDB
    setup_mongodb_indexes()
    
    # Inicjalizacja super admina
    db = SessionLocal()
    try:
        setup_super_admin(db)
    finally:
        db.close()

class GroupCreateSchema(BaseModel):
    name: str
    description: str
    moderator_write_allowed: bool = False
    user_write_allowed: bool = False
    moderator_remove_allowed: bool = False
    user_remove_allowed: bool = False
    user_read_allowed: bool = True
    moderator_read_allowed: bool = True

class GroupUpdateSchema(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    moderator_write_allowed: Optional[bool] = None
    user_write_allowed: Optional[bool] = None
    moderator_remove_allowed: Optional[bool] = None
    user_remove_allowed: Optional[bool] = None
    user_read_allowed: Optional[bool] = None
    moderator_read_allowed: Optional[bool] = None

class GroupMemberAddSchema(BaseModel):
    user_id: int
    role: UserRole = UserRole.USER

class GroupMemberUpdateSchema(BaseModel):
    role: Optional[UserRole] = None

class GroupMemberResponseSchema(BaseModel):
    id: int
    group_id: int
    user_id: int
    role: UserRole

    model_config = {
        "from_attributes": True
    }

class GroupThreeDModelResponseSchema(BaseModel):
    id: int
    group_id: int
    model_id: int

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class GroupAiModelResponseSchema(BaseModel):
    id: int
    group_id: int
    model_id: int

    model_config = {
        "protected_namespaces": (),
        "from_attributes": True
    }

class GroupServerResponseSchema(BaseModel):
    id: int
    group_id: int
    server_id: int

    model_config = {
        "from_attributes": True
    }

class GroupRenderResponseSchema(BaseModel):
    id: int
    group_id: int
    render_id: int

    model_config = {
        "from_attributes": True
    }

class GroupTaskResponseSchema(BaseModel):
    id: int
    group_id: int
    task_id: str

    model_config = {
        "from_attributes": True
    }

class GroupResponseSchema(BaseModel):
    id: int
    name: str
    description: str
    admin_id: int
    moderator_write_allowed: bool
    user_write_allowed: bool
    members: List[GroupMemberResponseSchema]
    three_d_models: List[GroupThreeDModelResponseSchema]
    ai_models: List[GroupAiModelResponseSchema]
    servers: List[GroupServerResponseSchema]
    renders: List[GroupRenderResponseSchema]
    tasks: List[GroupTaskResponseSchema]

    model_config = {
        "from_attributes": True
    }

class GroupListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: List[GroupResponseSchema]

    model_config = {
        "from_attributes": True
    }

@app.delete("/groups/{group_id}/members/{user_id}", response_model=GroupResponseSchema)
def remove_group_member(
    group_id: int,
    user_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")
    
    # Sprawdź uprawnienia
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        if group.admin_id != current_user.id:
            raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz członka grupy
    member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == user_id
    ).first()
    
    if not member:
        raise HTTPException(status_code=404, detail="Group member not found")
    
    # Usuń członka grupy
    db.delete(member)
    db.commit()
    db.refresh(group)
    
    return group

# Endpointy do zarządzania obiektami w grupach
@app.post("/groups/{group_id}/3d-models/{model_id}")
def add_3d_model_to_group(
    group_id: int,
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do modelu
    model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    if not check_object_permissions(db, group_id, current_user.id, model.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy model już jest w grupie
    if db.query(GroupThreeDModel).filter(
        GroupThreeDModel.group_id == group_id,
        GroupThreeDModel.model_id == model_id
    ).first():
        raise HTTPException(status_code=400, detail="Model is already in this group")
    
    # Dodaj model do grupy
    group_model = GroupThreeDModel(
        group_id=group_id,
        model_id=model_id
    )
    
    db.add(group_model)
    db.commit()
    
    return {"message": "Model added to group successfully"}

@app.delete("/groups/{group_id}/3d-models/{model_id}")
def remove_3d_model_from_group(
    group_id: int,
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do modelu
    model = db.query(ThreeDModel).filter(ThreeDModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    if not check_object_permissions(db, group_id, current_user.id, model.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie modelu z grupą
    group_model = db.query(GroupThreeDModel).filter(
        GroupThreeDModel.group_id == group_id,
        GroupThreeDModel.model_id == model_id
    ).first()
    
    if not group_model:
        raise HTTPException(status_code=404, detail="Model is not in this group")
    
    # Usuń powiązanie
    db.delete(group_model)
    db.commit()
    
    return {"message": "Model removed from group successfully"}

@app.post("/groups/{group_id}/ai-models/{model_id}")
def add_ai_model_to_group(
    group_id: int,
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do modelu
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    if not check_object_permissions(db, group_id, current_user.id, model.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy model już jest w grupie
    if db.query(GroupAiModel).filter(
        GroupAiModel.group_id == group_id,
        GroupAiModel.model_id == model_id
    ).first():
        raise HTTPException(status_code=400, detail="Model is already in this group")
    
    # Dodaj model do grupy
    group_model = GroupAiModel(
        group_id=group_id,
        model_id=model_id
    )
    
    db.add(group_model)
    db.commit()
    
    return {"message": "Model added to group successfully"}

@app.delete("/groups/{group_id}/ai-models/{model_id}")
def remove_ai_model_from_group(
    group_id: int,
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do modelu
    model = db.query(AiModel).filter(AiModel.id == model_id).first()
    if not model:
        raise HTTPException(status_code=404, detail="Model not found")
    
    if not check_object_permissions(db, group_id, current_user.id, model.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie modelu z grupą
    group_model = db.query(GroupAiModel).filter(
        GroupAiModel.group_id == group_id,
        GroupAiModel.model_id == model_id
    ).first()
    
    if not group_model:
        raise HTTPException(status_code=404, detail="Model is not in this group")
    
    # Usuń powiązanie
    db.delete(group_model)
    db.commit()
    
    return {"message": "Model removed from group successfully"}

@app.post("/groups/{group_id}/servers/{server_id}")
def add_server_to_group(
    group_id: int,
    server_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do serwera
    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    if not check_object_permissions(db, group_id, current_user.id, server.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy serwer już jest w grupie
    if db.query(GroupServer).filter(
        GroupServer.group_id == group_id,
        GroupServer.server_id == server_id
    ).first():
        raise HTTPException(status_code=400, detail="Server is already in this group")
    
    # Dodaj serwer do grupy
    group_server = GroupServer(
        group_id=group_id,
        server_id=server_id
    )
    
    db.add(group_server)
    db.commit()
    
    return {"message": "Server added to group successfully"}

@app.delete("/groups/{group_id}/servers/{server_id}")
def remove_server_from_group(
    group_id: int,
    server_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do serwera
    server = db.query(Server).filter(Server.id == server_id).first()
    if not server:
        raise HTTPException(status_code=404, detail="Server not found")
    
    if not check_object_permissions(db, group_id, current_user.id, server.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie serwera z grupą
    group_server = db.query(GroupServer).filter(
        GroupServer.group_id == group_id,
        GroupServer.server_id == server_id
    ).first()
    
    if not group_server:
        raise HTTPException(status_code=404, detail="Server is not in this group")
    
    # Usuń powiązanie
    db.delete(group_server)
    db.commit()
    
    return {"message": "Server removed from group successfully"}

@app.post("/groups/{group_id}/renders/{render_id}")
def add_render_to_group(
    group_id: int,
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do renderu
    render = db.query(RenderDB).filter(RenderDB.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")
    
    if not check_object_permissions(db, group_id, current_user.id, render.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy render już jest w grupie
    if db.query(GroupRender).filter(
        GroupRender.group_id == group_id,
        GroupRender.render_id == render_id
    ).first():
        raise HTTPException(status_code=400, detail="Render is already in this group")
    
    # Dodaj render do grupy
    group_render = GroupRender(
        group_id=group_id,
        render_id=render_id
    )
    
    db.add(group_render)
    db.commit()
    
    return {"message": "Render added to group successfully"}

@app.delete("/groups/{group_id}/renders/{render_id}")
def remove_render_from_group(
    group_id: int,
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do renderu
    render = db.query(RenderDB).filter(RenderDB.id == render_id).first()
    if not render:
        raise HTTPException(status_code=404, detail="Render not found")
    
    if not check_object_permissions(db, group_id, current_user.id, render.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie renderu z grupą
    group_render = db.query(GroupRender).filter(
        GroupRender.group_id == group_id,
        GroupRender.render_id == render_id
    ).first()
    
    if not group_render:
        raise HTTPException(status_code=404, detail="Render is not in this group")
    
    # Usuń powiązanie
    db.delete(group_render)
    db.commit()
    
    return {"message": "Render removed from group successfully"}

@app.post("/groups/{group_id}/tasks/{task_id}")
def add_task_to_group(
    group_id: int,
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do taska
    task = db.query(Task).filter(Task.task_id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    
    if not check_object_permissions(db, group_id, current_user.id, task.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź czy task już jest w grupie
    if db.query(GroupTask).filter(
        GroupTask.group_id == group_id,
        GroupTask.task_id == task_id
    ).first():
        raise HTTPException(status_code=400, detail="Task is already in this group")
    
    # Dodaj task do grupy
    group_task = GroupTask(
        group_id=group_id,
        task_id=task_id
    )
    
    db.add(group_task)
    db.commit()
    
    return {"message": "Task added to group successfully"}

@app.delete("/groups/{group_id}/tasks/{task_id}")
def remove_task_from_group(
    group_id: int,
    task_id: str,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź uprawnienia do grupy
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Sprawdź uprawnienia do taska
    task = db.query(Task).filter(Task.task_id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    
    if not check_object_permissions(db, group_id, current_user.id, task.user_id, is_write=True):
        raise HTTPException(status_code=403, detail="Not enough permissions")
    
    # Pobierz powiązanie taska z grupą
    group_task = db.query(GroupTask).filter(
        GroupTask.group_id == group_id,
        GroupTask.task_id == task_id
    ).first()
    
    if not group_task:
        raise HTTPException(status_code=404, detail="Task is not in this group")
    
    # Usuń powiązanie
    db.delete(group_task)
    db.commit()
    
    return {"message": "Task removed from group successfully"}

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
    
    # Relacje
    admin = relationship("User", back_populates="owned_groups")
    members = relationship("GroupMember", back_populates="group", cascade="all, delete-orphan")
    three_d_models = relationship("GroupThreeDModel", back_populates="group", cascade="all, delete-orphan")
    ai_models = relationship("GroupAiModel", back_populates="group", cascade="all, delete-orphan")
    servers = relationship("GroupServer", back_populates="group", cascade="all, delete-orphan")
    renders = relationship("GroupRender", back_populates="group", cascade="all, delete-orphan")
    tasks = relationship("GroupTask", back_populates="group", cascade="all, delete-orphan")

class GroupMember(Base):
    __tablename__ = "group_members"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"))
    role = Column(Enum(UserRole), default=UserRole.USER)
    
    # Relacje
    group = relationship("Group", back_populates="members")
    user = relationship("User", back_populates="group_memberships")

class GroupThreeDModel(Base):
    __tablename__ = "group_three_d_models"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    model_id = Column(Integer, ForeignKey("three_d_models.id", ondelete="CASCADE"))
    
    # Relacje
    group = relationship("Group", back_populates="three_d_models")
    model = relationship("ThreeDModel")

class GroupAiModel(Base):
    __tablename__ = "group_ai_models"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    model_id = Column(Integer, ForeignKey("ai_models.id", ondelete="CASCADE"))
    
    # Relacje
    group = relationship("Group", back_populates="ai_models")
    model = relationship("AiModel")

class GroupServer(Base):
    __tablename__ = "group_servers"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    server_id = Column(Integer, ForeignKey("servers.id", ondelete="CASCADE"))
    
    # Relacje
    group = relationship("Group", back_populates="servers")
    server = relationship("Server")

class GroupRender(Base):
    __tablename__ = "group_renders"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    render_id = Column(Integer, ForeignKey("renders.id", ondelete="CASCADE"))
    
    # Relacje
    group = relationship("Group", back_populates="renders")
    render = relationship("RenderDB")

class GroupTask(Base):
    __tablename__ = "group_tasks"
    id = Column(Integer, primary_key=True, index=True)
    group_id = Column(Integer, ForeignKey("groups.id", ondelete="CASCADE"))
    task_id = Column(String)  # Usuwamy ForeignKey, ponieważ tasks jest w MongoDB
    
    # Relacje
    group = relationship("Group", back_populates="tasks")
    # Usuwamy relację do Task, ponieważ jest w MongoDB

@app.post("/groups", response_model=GroupResponseSchema)
def create_group(
    group_data: GroupCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Sprawdź czy nazwa grupy jest unikalna
    existing_group = db.query(Group).filter(Group.name == group_data.name).first()
    if existing_group:
        raise HTTPException(
            status_code=400,
            detail="Group with this name already exists"
        )
    
    # Utwórz nową grupę
    group = Group(
        name=group_data.name,
        description=group_data.description,
        admin_id=current_user.id,
        moderator_write_allowed=group_data.moderator_write_allowed,
        user_write_allowed=group_data.user_write_allowed,
        moderator_remove_allowed=group_data.moderator_remove_allowed,
        user_remove_allowed=group_data.user_remove_allowed,
        user_read_allowed=group_data.user_read_allowed,
        moderator_read_allowed=group_data.moderator_read_allowed
    )
    
    db.add(group)
    db.commit()
    db.refresh(group)
    
    return group

@app.get("/groups", response_model=GroupListResponseSchema)
def get_groups(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Przygotuj zapytanie bazowe
    query = db.query(Group)
    
    # Jeśli użytkownik nie jest adminem, pokazuj tylko grupy gdzie jest członkiem lub adminem
    if current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        query = query.join(GroupMember).filter(
            or_(
                Group.admin_id == current_user.id,
                GroupMember.user_id == current_user.id
            )
        )
    
    # Oblicz całkowitą liczbę grup
    total_count = query.count()
    
    # Pobierz grupy z paginacją
    groups = query.offset((page - 1) * limit).limit(limit).all()
    
    return {
        "page": page,
        "limit": limit,
        "total_count": total_count,
        "items": groups
    }

@app.get("/groups/{group_id}", response_model=GroupResponseSchema)
def get_group(
    group_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź uprawnienia
    if not check_group_permissions(db, group_id, current_user.id):
        raise HTTPException(
            status_code=403,
            detail="Not enough permissions"
        )
    
    return group

@app.put("/groups/{group_id}", response_model=GroupResponseSchema)
def update_group(
    group_id: int,
    group_data: GroupUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź czy użytkownik jest adminem grupy
    if group.admin_id != current_user.id and current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(
            status_code=403,
            detail="Only group admin can update group"
        )
    
    # Aktualizuj dane grupy
    if group_data.name is not None:
        # Sprawdź czy nowa nazwa jest unikalna
        existing_group = db.query(Group).filter(
            Group.name == group_data.name,
            Group.id != group_id
        ).first()
        if existing_group:
            raise HTTPException(
                status_code=400,
                detail="Group with this name already exists"
            )
        group.name = group_data.name
    
    if group_data.description is not None:
        group.description = group_data.description
    
    if group_data.moderator_write_allowed is not None:
        group.moderator_write_allowed = group_data.moderator_write_allowed
    
    if group_data.user_write_allowed is not None:
        group.user_write_allowed = group_data.user_write_allowed
    
    if group_data.moderator_remove_allowed is not None:
        group.moderator_remove_allowed = group_data.moderator_remove_allowed
    
    if group_data.user_remove_allowed is not None:
        group.user_remove_allowed = group_data.user_remove_allowed
    
    if group_data.user_read_allowed is not None:
        group.user_read_allowed = group_data.user_read_allowed
    
    if group_data.moderator_read_allowed is not None:
        group.moderator_read_allowed = group_data.moderator_read_allowed
    
    db.commit()
    db.refresh(group)
    
    return group

@app.delete("/groups/{group_id}")
def delete_group(
    group_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź czy użytkownik jest adminem grupy
    if group.admin_id != current_user.id and current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(
            status_code=403,
            detail="Only group admin can delete group"
        )
    
    # Usuń grupę
    db.delete(group)
    db.commit()
    
    return {"message": "Group deleted successfully"}

@app.post("/groups/{group_id}/members", response_model=GroupResponseSchema)
def add_group_member(
    group_id: int,
    member_data: GroupMemberAddSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź czy użytkownik jest adminem grupy
    if group.admin_id != current_user.id and current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(
            status_code=403,
            detail="Only group admin can add members"
        )
    
    # Sprawdź czy użytkownik już jest członkiem grupy
    existing_member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == member_data.user_id
    ).first()
    if existing_member:
        raise HTTPException(
            status_code=400,
            detail="User is already a member of this group"
        )
    
    # Sprawdź czy użytkownik istnieje
    user = db.query(User).filter(User.id == member_data.user_id).first()
    if not user:
        raise HTTPException(
            status_code=404,
            detail="User not found"
        )
    
    # Dodaj członka do grupy
    member = GroupMember(
        group_id=group_id,
        user_id=member_data.user_id,
        role=member_data.role
    )
    
    db.add(member)
    db.commit()
    db.refresh(group)
    
    return group

@app.put("/groups/{group_id}/members/{user_id}", response_model=GroupResponseSchema)
def update_group_member(
    group_id: int,
    user_id: int,
    member_data: GroupMemberUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db)
):
    # Pobierz grupę
    group = db.query(Group).filter(Group.id == group_id).first()
    if not group:
        raise HTTPException(
            status_code=404,
            detail="Group not found"
        )
    
    # Sprawdź czy użytkownik jest adminem grupy
    if group.admin_id != current_user.id and current_user.role not in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        raise HTTPException(
            status_code=403,
            detail="Only group admin can update member roles"
        )
    
    # Pobierz członka grupy
    member = db.query(GroupMember).filter(
        GroupMember.group_id == group_id,
        GroupMember.user_id == user_id
    ).first()
    if not member:
        raise HTTPException(
            status_code=404,
            detail="Member not found in this group"
        )
    
    # Aktualizuj rolę członka
    if member_data.role is not None:
        member.role = member_data.role
    
    db.commit()
    db.refresh(group)
    
    return group

def check_group_read_permissions(db: Session, user_id: int, user_role: UserRole) -> bool:
    """Sprawdza czy użytkownik ma uprawnienia do odczytu w jakiejkolwiek grupie."""
    if user_role in [UserRole.ADMIN, UserRole.SUPER_ADMIN]:
        return True
        
    # Sprawdź czy użytkownik jest członkiem jakiejkolwiek grupy
    user_groups = db.query(GroupMember).filter(GroupMember.user_id == user_id).all()
    
    for group_member in user_groups:
        group = group_member.group
        if group_member.role == UserRole.USER and group.user_read_allowed:
            return True
        elif group_member.role == UserRole.PRO_USER and group.moderator_read_allowed:
            return True
            
    return False
