from fastapi import FastAPI, Depends, HTTPException, Body, Query
from pydantic import BaseModel, Field, validator
from pymongo import MongoClient
from sqlalchemy import create_engine, Column, Integer, String, ForeignKey
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session
import os
import requests
from prometheus_client import Counter, Gauge, generate_latest
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from ldap3 import Server, Connection, ALL, MODIFY_REPLACE
from passlib.hash import bcrypt
from datetime import datetime, timedelta
from jose import JWTError, jwt
from typing import Optional, List

# Env Variables
SECRET_KEY = os.getenv("SECRET_KEY")
SECRET_KEY_ALGORITHM = os.getenv("SECRET_KEY_ALGORITHM", default="HS256")
POSTGRESQL_URL = os.getenv("POSTGRESQL_URL")
MONGODB_URL = os.getenv("MONGODB_URL")
JENKINS_URL = os.getenv("JENKINS_URL_REDNER_JOB_ENDPOINT_PIPELINE")
OPENLDAP_URL = os.getenv("OPENLDAP_URL")
OPENLDAP_BIND_DN = os.getenv("LDAP_BIND_DN")
OPENLDAP_BIND_PASSWORD = os.getenv("LDAP_BIND_PASSWORD")

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/auth")

engine = create_engine(POSTGRESQL_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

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
    email: Optional[str]

class UserRegisterSchema(BaseModel):
    username: str
    password: str
    email: str
    role: str = "user"  # default role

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

class JenkinsAPI:
    @staticmethod
    def trigger_task(payload):
        # Minimal example
        response = requests.post(JENKINS_URL, json=payload)
        return response.status_code == 200

########################################
# Mocked Helper Functions for Auth
########################################
def get_ldap_connection():
    """Creates connectivity with LDAP server."""
    server = Server(OPENLDAP_URL, get_info=ALL)
    conn = Connection(server, OPENLDAP_BIND_DN, OPENLDAP_BIND_PASSWORD, auto_bind=True)
    return conn

def create_access_token(data: dict, expires_delta: timedelta = timedelta(hours=1)):
    to_encode = data.copy()
    to_encode.update({"exp": datetime.utcnow() + expires_delta})
    return jwt.encode(to_encode, SECRET_KEY, algorithm=SECRET_KEY_ALGORITHM)

def verify_token(token: str = Depends(oauth2_scheme)):
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[SECRET_KEY_ALGORITHM])
        return payload["sub"]
    except JWTError:
        return None

def get_current_user_role(token: str = Depends(oauth2_scheme)) -> str:
    try:
        user = verify_token(token)
        return user["role"]
    except:
        raise HTTPException(status_code=401, detail="Bad Token Error")

def get_current_user_id(token: str = Depends(oauth2_scheme)) -> int:
    try:
        user = verify_token(token)
        return user["id"]
    except:
        raise HTTPException(status_code=401, detail="Bad Token Error")

########################################
# Auth / Register / User mgmt
########################################

@app.post("/auth")
def login(user: UserAuthSchema):
    user_dn = f"uid={user.username},ou=users,dc=example,dc=com"

    try:
        server = Server(OPENLDAP_URL, get_info=ALL)
        conn = Connection(server, user_dn, user.password, auto_bind=True)
        return {"access_token": f"", "token_type": "bearer"}
    except:
        raise HTTPException(status_code=401, detail="Bad Sign in Inputs")

@app.post("/register/")
def register(user: UserRegisterSchema):
    conn = get_ldap_connection()
    user_dn = f"uid={user.username},ou=users,dc=example,dc=com"

    conn.search(f"ou=users,dc=example,dc=com", f"(uid={user.username})")
    if conn.entries:
        raise HTTPException(status_code=400, detail="User Exist")

    hashed_password = "{CRYPT}" + bcrypt.hash(user.password)

    attributes = {
        "objectClass": ["inetOrgPerson", "posixAccount", "top"],
        "cn": user.username,
        "sn": user.username,
        "uid": user.username,
        "mail": user.email,
        "userPassword": hashed_password,
        "uidNumber": "1001",
        "gidNumber": "1001",
        "homeDirectory": f"/home/{user.username}",
    }

    if not conn.add(user_dn, attributes=attributes):
        raise HTTPException(status_code=500, detail="Register Error")
    
    return {"msg": "User registered", "username": user.username, "role": user.role}

@app.post("/change-password/")
def change_password(user: UserUpdatePasswordSchema):
    user_dn = f"uid={user.username},ou=users,dc=example,dc=com"
    
    try:
        test_conn = Connection(Server(OPENLDAP_URL), user_dn, user.old_password, auto_bind=True)
        test_conn.unbind()
        
        conn = get_ldap_connection()
        hashed_password = "{CRYPT}" + bcrypt.hash(user.new_password)
        conn.modify(user_dn, {'userPassword': [(MODIFY_REPLACE, [hashed_password])]})

        if not conn.result["description"] == "success":
            raise HTTPException(status_code=500, detail="Password Change Error")

        return {"message": "Password Changed Successfuly!"}
    except:
        raise HTTPException(status_code=401, detail="Incorrect Old Password")

@app.get("/users/{user_id}")
def get_user(user_id: int, token: str = Depends(oauth2_scheme), db: Session = Depends(SessionLocal)):
    role = get_current_user_role(token)
    if role != "admin" and get_current_user_id(token) != user_id:
        raise HTTPException(status_code=403, detail="Not allowed")
    user_obj = db.query(User).filter(User.id == user_id).first()
    if not user_obj:
        raise HTTPException(status_code=404, detail="User not found")
    return {"id": user_obj.id, "username": user_obj.username, "role": user_obj.role}

@app.put("/users/{user_id}")
def update_user(user_id: int, user_data: UserUpdateSchema, token: str = Depends(oauth2_scheme), db: Session = Depends(SessionLocal)):
    role = get_current_user_role(token)
    if role != "admin" and get_current_user_id(token) != user_id:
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
def delete_user(user_id: int, token: str = Depends(oauth2_scheme), db: Session = Depends(SessionLocal)):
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
def get_models(db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    obj_list = models_crud.get_objects_list_for_user(db, user_id, role)
    if not obj_list:
        raise HTTPException(status_code=404, detail="Not found")
    return obj_list

@app.get("/models/{model_id}")
def get_model(model_id: int, db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    obj = models_crud.get_single_object_for_user(db, model_id, user_id, role)
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    return obj

@app.post("/models")
def create_model(model: ModelCreateSchema, db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
    # Only logged in can create
    role = get_current_user_role(token)
    # 'user_id' in payload is set as a fingerprint of ownership.
    # If normal user tries to set different user_id => in real scenario we'd override.
    if role != "admin":
        # force user_id to the current user
        forced_data = ModelCreateSchema(name=model.name, user_id=get_current_user_id(token))
        created = models_crud.create(db, forced_data)
    else:
        created = models_crud.create(db, model)
    return created

@app.put("/models/{model_id}")
def update_model(model_id: int, updates: ModelUpdateSchema, db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    updated_obj = models_crud.update(db, model_id, user_id, role, updates.dict(exclude_unset=True))
    if not updated_obj:
        raise HTTPException(status_code=404, detail="Not found or not authorized")
    return updated_obj

@app.delete("/models/{model_id}")
def delete_model(model_id: int, db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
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
def get_renders(db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    obj_list = renders_crud.get_objects_list_for_user(db, user_id, role)
    if not obj_list:
        raise HTTPException(status_code=404, detail="Not found")
    return obj_list

@app.get("/renders/{render_id}")
def get_render(render_id: int, db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    obj = renders_crud.get_single_object_for_user(db, render_id, user_id, role)
    if not obj:
        raise HTTPException(status_code=404, detail="Not found")
    return obj

@app.put("/renders/{render_id}")
def update_render(render_id: int, updates: RenderUpdateSchema, db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    updated_obj = renders_crud.update(db, render_id, user_id, role, updates.dict())
    if not updated_obj:
        raise HTTPException(status_code=404, detail="Not found or not authorized")
    return updated_obj

@app.delete("/renders/{render_id}")
def delete_render(render_id: int, db: Session = Depends(SessionLocal), token: str = Depends(oauth2_scheme)):
    role = get_current_user_role(token)
    user_id = get_current_user_id(token)
    success = renders_crud.delete(db, render_id, user_id, role)
    if not success:
        raise HTTPException(status_code=404, detail="Not found or not authorized")
    return {"msg": "Deleted render"}

########################################
# Tasks Endpoints
########################################
@app.get("/tasks")
def get_tasks(
    status: Optional[str] = Query(None),
    page: int = 1,
    limit: int = 10,
    token: str = Depends(oauth2_scheme)
):
    # Only mock pagination
    query_filter = {} if not status else {"status": status}
    cursor = mongo_db.tasks.find(query_filter).skip((page - 1) * limit).limit(limit)
    return list(cursor)

@app.post("/tasks")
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
    inserted_id = mongo_db.tasks.insert_one(data).inserted_id

    # Trigger Jenkins
    success = JenkinsAPI.trigger_task(data)

    return {"task_id": str(inserted_id), "status": "triggered" if success else "failed"}

@app.put("/tasks/{task_id}")
def update_task(
    task_id: str,
    action: str = Body(..., embed=True),  # 'stop' or 'resume'
    token: str = Depends(oauth2_scheme)
):
    # In real scenario, we'd verify the user can control the given task.
    # We'll do minimal.

    # Trigger Jenkins if needed
    # For minimal example, we just set status
    new_status = "stopped" if action == "stop" else "resumed"
    mongo_db.tasks.update_one({"_id": task_id}, {"$set": {"status": new_status}})
    return {"status": new_status}

@app.delete("/tasks/{task_id}")
def delete_task(task_id: str, token: str = Depends(oauth2_scheme)):
    # stop task w/o removing from DB
    mongo_db.tasks.update_one({"_id": task_id}, {"$set": {"status": "stopped"}})
    return {"status": "stopped"}

########################################
# Metrics Endpoint
########################################
@app.get("/metrics")
def metrics():
    return generate_latest()
