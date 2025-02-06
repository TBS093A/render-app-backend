from fastapi import FastAPI, Depends, HTTPException, Body, Query
from pydantic import BaseModel, Field, validator
from pymongo import MongoClient
import psycopg2
from sqlalchemy import create_engine, Column, Integer, String, ForeignKey
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session
import os
import requests
from prometheus_client import Counter, Gauge, generate_latest
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from ldap3 import Server, Connection, ALL, MODIFY_REPLACE
from passlib.hash import ldap_salted_sha1
from datetime import datetime, timedelta
from jose import JWTError, jwt
from typing import Optional, List

# Env Variables
SECRET_KEY = os.getenv("SECRET_KEY")
SECRET_KEY_ALGORITHM = os.getenv("SECRET_KEY_ALGORITHM", default="HS256")

OPENLDAP_URL = os.getenv("OPENLDAP_URL")
OPENLDAP_BIND_DN = os.getenv("OPENLDAP_BIND_DN")
OPENLDAP_BIND_PASSWORD = os.getenv("OPENLDAP_BIND_PASSWORD")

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
OPENLDAP_URL = f"ldap://{OPENLDAP_URL}"

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth")

engine = create_engine(POSTGRESQL_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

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
class User(Base):
    __tablename__ = "users"
    id = Column(Integer, primary_key=True, index=True)
    username = Column(String, unique=True, index=True)
    hashed_password = Column(String)
    role = Column(String)  # "admin" or "user"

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

Base.metadata.create_all(bind=engine)

########################################
# Schemas
########################################
class UserAuthSchema(BaseModel):
    username: str
    password: str

class UserRegisterSchema(BaseModel):
    username: str
    password: str
    email: str

class UserUpdatePasswordSchema(BaseModel):
    username: str
    new_password: str
    old_password: str

class UserUpdateRoleSchema(BaseModel):
    role: str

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

class TaskPostVideoSchema(BaseModel):
    USER_ID: int
    MODEL_ID: int
    RENDER_NAME: str
    FRAME_START: int = 0
    FRAME_END: int

class TaskPostAiModelSchema(BaseModel):
    USER_ID: int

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

from fastapi import Form

@app.post("/auth")
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    """
    Authenticates user with LDAP. On success, fetch or create local DB user record, then return JWT.
    """
    user_dn = f"uid={form_data.username},ou=users,dc=example,dc=com"

    try:
        # Attempt LDAP bind
        _conn = Connection(Server(OPENLDAP_URL), user_dn, form_data.password, auto_bind=True)
    except:
        raise HTTPException(status_code=401, detail="LDAP Invalid Credentials")

    # If LDAP ok, let's fetch local user from DB
    local_user = db.query(User).filter(User.username == form_data.username).first()
    if not local_user:
        hashed_password = ldap_salted_sha1.hash(form_data.password)
        # create local user with default role = user
        # hashed_password is optional, as we store in LDAP.
        local_user = User(
            username=form_data.username,
            hashed_password=hashed_password,
            role="user"
        )
        db.add(local_user)
        db.commit()
        db.refresh(local_user)

    # Build token payload
    payload = {
        "id": local_user.id,
        "username": local_user.username,
        "role": local_user.role,
        # 'sub' could also be local_user.username
    }
    token = create_access_token(payload)

    return {"access_token": token, "token_type": "bearer"}

@app.post("/register/")
def register(user: UserRegisterSchema, db: Session = Depends(get_db)):
    """
    Register user in LDAP + local DB.
    """
    conn = get_ldap_connection()
    user_dn = f"uid={user.username},ou=users,dc=example,dc=com"

    # Check if user exists in LDAP
    conn.search("ou=users,dc=example,dc=com", f"(uid={user.username})")
    if conn.entries:
        raise HTTPException(status_code=400, detail="User Already In LDAP")

    hashed_password = ldap_salted_sha1.hash(user.password)

    attributes = {
        "objectClass": ["inetOrgPerson", "posixAccount", "top"],
        "cn": "Test User",
        "sn": "User",
        "uid": user.username,
        "mail": user.email,
        "userPassword": hashed_password,
        "uidNumber": "1001",
        "gidNumber": "1001",
        "homeDirectory": f"/home/{user.username}",
    }

    if not conn.add(user_dn, attributes=attributes):
        raise HTTPException(status_code=500, detail="Unable to register in LDAP.")

    # Also create local DB record
    local_user = db.query(User).filter(User.username == user.username).first()
    if local_user:
        raise HTTPException(status_code=400, detail="User Already In Local DB")

    local_user = User(
        username=user.username,
        hashed_password=hashed_password,
        role="user"
    )
    db.add(local_user)
    db.commit()
    db.refresh(local_user)

    return {"msg": "User registered successfully.", "username": user.username, "role": "User"}

@app.post("/change-password/")
def change_password(user: UserUpdatePasswordSchema):
    """
    Change password in LDAP.
    """
    user_dn = f"uid={user.username},ou=users,dc=example,dc=com"
    try:
        # Check old password correctness
        test_conn = Connection(Server(OPENLDAP_URL), user_dn, user.old_password, auto_bind=True)
        test_conn.unbind()
    except:
        raise HTTPException(status_code=401, detail="Incorrect Old Password")

    # If old password is correct, proceed
    conn = get_ldap_connection()
    hashed_password = ldap_salted_sha1.hash(user.new_password)

    conn.modify(user_dn, {'userPassword': [(MODIFY_REPLACE, [hashed_password])]})

    if conn.result["description"] != "success":
        raise HTTPException(status_code=500, detail="LDAP Password Change Error")

    return {"message": "Password Changed Successfully."}

@app.get("/users/{user_id}")
def get_user(user_id: int, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    if role != "admin" and get_current_user_id(token) != user_id:
        raise HTTPException(status_code=403, detail="Not allowed")
    user_obj = db.query(User).filter(User.id == user_id).first()
    if not user_obj:
        raise HTTPException(status_code=404, detail="User not found")
    return {"id": user_obj.id, "username": user_obj.username, "role": user_obj.role}

class UserUpdateSchema(BaseModel):
    role: Optional[str]

@app.put("/users/{user_id}")
def update_user(user_id: int, user_data: UserUpdateSchema, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    if role != "admin" and get_current_user_id(token) != user_id or role != "admin" and get_current_user_id(token) == user_id:
        raise HTTPException(status_code=403, detail="Not allowed")
    user_obj = db.query(User).filter(User.id == user_id).first()
    if not user_obj:
        raise HTTPException(status_code=404, detail="User not found")
    if user_data.role:
        user_obj.role = user_data.role
    db.commit()
    db.refresh(user_obj)
    return {"msg": "User updated", "role": user_obj.role}

@app.delete("/users/{user_id}")
def delete_user(user_id: int, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    if role != "admin" and get_current_user_id(token) != user_id:
        raise HTTPException(status_code=403, detail="Not allowed")
    user_obj = db.query(User).filter(User.id == user_id).first()
    if not user_obj:
        raise HTTPException(status_code=404, detail="User not found")
    db.delete(user_obj)
    db.commit()
    return {"msg": "User deleted"}

########################################
# Models Endpoints
########################################

@app.get("/models/")
def get_models(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    db: Session = Depends(get_db),
    token: str = Depends(oauth2_scheme)
):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    query = models_crud.get_objects_list_for_user(db, user_id, role)
    total_count = query.count()
    items = query.offset((page - 1) * limit).limit(limit).all()
    if not items:
        raise HTTPException(status_code=404, detail="Not found")
    return {
        "page": page,
        "limit": limit,
        "total_count": total_count,
        "items": items
    }

@app.get("/models/{model_id}")
def get_model(model_id: int, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    obj = models_crud.get_single_object_for_user(db, model_id, user_id, role)
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    return obj

@app.post("/models")
def create_model(model: ModelCreateSchema, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    # Only logged in can create
    role = get_current_user_role(token)
    # 'user_id' in payload is set as a fingerprint of ownership.
    # If normal user tries to set different user_id => in real scenario we'd override.
    if role != "admin":
        forced_data = ModelCreateSchema(name=model.name, user_id=get_current_user_id(token))
        created = models_crud.create(db, forced_data)
    else:
        created = models_crud.create(db, model)
    return created

@app.put("/models/{model_id}")
def update_model(model_id: int, updates: ModelUpdateSchema, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    updated_obj = models_crud.update(db, model_id, user_id, role, updates.dict(exclude_unset=True))
    if not updated_obj:
        raise HTTPException(status_code=404, detail="Not found or not authorized")
    return updated_obj

@app.delete("/models/{model_id}")
def delete_model(model_id: int, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    success = models_crud.delete(db, model_id, user_id, role)
    if not success:
        raise HTTPException(status_code=404, detail="Not found or not authorized")
    return {"msg": "Deleted model"}

########################################
# Renders Endpoints
########################################
@app.get("/renders/")
def get_renders(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    db: Session = Depends(get_db),
    token: str = Depends(oauth2_scheme)
):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    query = renders_crud.get_objects_list_for_user(db, user_id, role)
    total_count = query.count()
    items = query.offset((page - 1) * limit).limit(limit).all()
    if not items:
        raise HTTPException(status_code=404, detail="Not found")
    return {
        "page": page,
        "limit": limit,
        "total_count": total_count,
        "items": items
    }

@app.get("/renders/{render_id}")
def get_render(render_id: int, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    obj = renders_crud.get_single_object_for_user(db, render_id, user_id, role)
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    return obj

@app.put("/renders/{render_id}")
def update_render(render_id: int, updates: RenderUpdateSchema, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    updated_obj = renders_crud.update(db, render_id, user_id, role, updates.dict())
    if not updated_obj:
        raise HTTPException(status_code=404, detail="Not found or not authorized")
    return updated_obj

@app.delete("/renders/{render_id}")
def delete_render(render_id: int, db: Session = Depends(get_db), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    success = renders_crud.delete(db, render_id, user_id, role)
    if not success:
        raise HTTPException(status_code=404, detail="Not found or not authorized")
    return {"msg": "Deleted render"}

########################################
# Render Tasks Endpoints
########################################
@app.get("/renders/tasks")
def get_tasks(
    status: Optional[str] = Query(None),
    page: int = 1,
    limit: int = 10,
    token: str = Depends(oauth2_scheme)
):
    # Only mock pagination
    query_filter = {} if not status else {"status": status}
    cursor = mongo_db.render_tasks.find(query_filter).skip((page - 1) * limit).limit(limit)
    return list(cursor)

@app.post("/renders/tasks")
def create_task(
    photo: Optional[TaskPostPhotoSchema] = None,
    video: Optional[TaskPostVideoSchema] = None,
    token: str = Depends(oauth2_scheme)
):
    # Decide if it's photo or video
    if photo:
        data = {
            "USER_ID": photo.USER_ID,
            "MODEL_ID": photo.MODEL_ID,
            "RENDER_NAME": photo.RENDER_NAME,
            "SOFTWARE_FLAGS": "photo_rendering_flags",  # example
            "status": "active"
        }
    elif video:
        data = {
            "USER_ID": video.USER_ID,
            "MODEL_ID": video.MODEL_ID,
            "RENDER_NAME": video.RENDER_NAME,
            "SOFTWARE_FLAGS": "video_rendering_flags",  # example
            "FRAME_START": video.FRAME_START,
            "FRAME_END": video.FRAME_END,
            "status": "active"
        }
    else:
        raise HTTPException(status_code=422, detail="Provide either photo or video payload")

    # Insert into Mongo
    inserted_id = mongo_db.render_tasks.insert_one(data).inserted_id

    # Trigger Jenkins
    success = JenkinsAPI.trigger_render_task(data)

    return {"task_id": str(inserted_id), "status": "triggered" if success else "failed"}

@app.put("/renders/tasks/{task_id}")
def update_task(
    task_id: str,
    action: str = Body(..., embed=True),  # 'stop' or 'resume'
    token: str = Depends(oauth2_scheme)
):
    new_status = "stopped" if action == "stop" else "resumed"
    mongo_db.render_tasks.update_one({"_id": task_id}, {"$set": {"status": new_status}})
    return {"status": new_status}

@app.delete("/renders/tasks/{task_id}")
def delete_task(task_id: str, token: str = Depends(oauth2_scheme)):
    # stop task w/o removing from DB
    mongo_db.render_tasks.update_one({"_id": task_id}, {"$set": {"status": "stopped"}})
    return {"status": "stopped"}

########################################
# Render Tasks Endpoints
########################################
@app.get("/ai/tasks")
def get_tasks(
    status: Optional[str] = Query(None),
    page: int = 1,
    limit: int = 10,
    token: str = Depends(oauth2_scheme)
):
    # Only mock pagination
    query_filter = {} if not status else {"status": status}
    cursor = mongo_db.ai_tasks.find(query_filter).skip((page - 1) * limit).limit(limit)
    return list(cursor)

@app.post("/ai/tasks")
def create_task(
    ai_model: Optional[TaskPostAiModelSchema] = None,
    token: str = Depends(oauth2_scheme)
):
    # Decide if it's photo or video
    if ai_model:
        data = {
            "status": "active"
        }
    else:
        raise HTTPException(status_code=422, detail="Provide either photo or video payload")

    # Insert into Mongo
    inserted_id = mongo_db.ai_tasks.insert_one(data).inserted_id

    # Trigger Jenkins
    success = JenkinsAPI.trigger_ai_task(data)

    return {"task_id": str(inserted_id), "status": "triggered" if success else "failed"}

@app.put("/ai/tasks/{task_id}")
def update_task(
    task_id: str,
    action: str = Body(..., embed=True),  # 'stop' or 'resume'
    token: str = Depends(oauth2_scheme)
):
    new_status = "stopped" if action == "stop" else "resumed"
    mongo_db.ai_tasks.update_one({"_id": task_id}, {"$set": {"status": new_status}})
    return {"status": new_status}

@app.delete("/ai/tasks/{task_id}")
def delete_task(task_id: str, token: str = Depends(oauth2_scheme)):
    # stop task w/o removing from DB
    mongo_db.ai_tasks.update_one({"_id": task_id}, {"$set": {"status": "stopped"}})
    return {"status": "stopped"}

########################################
# Metrics Endpoint
########################################
@app.get("/metrics")
def metrics():
    return generate_latest()
