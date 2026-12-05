"""User authentication and account endpoints (logic moved 1:1 from main.py).

Endpoints are plain ``def`` so FastAPI runs the synchronous SQLAlchemy calls in its threadpool
instead of blocking the event loop.
"""

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user, get_current_admin_user, oauth2_scheme
from xgpu.catalog.models import ThreeDModel, ThreeDRender
from xgpu.db import get_db
from xgpu.identity.models import Token, User, UserRole, get_password_hash, verify_password
from xgpu.identity.schemas import (
    UserAdminResponseSchema,
    UserAdminUpdateSchema,
    UserDeleteSchema,
    UserRegisterSchema,
    UserResponseSchema,
    UserUpdateProfileSchema,
    UserUpdateSchema,
)
from xgpu.identity.service import compress_image, create_user_token

router = APIRouter(tags=["identity"])


@router.post("/token")
def login(form_data: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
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
    return {"access_token": create_user_token(user, db), "token_type": "bearer"}


@router.post("/logout")
def logout(
    all_devices: bool = False,
    current_user: User = Depends(get_current_active_user),
    token: str = Depends(oauth2_scheme),
    db: Session = Depends(get_db),
):
    if all_devices:
        db.query(Token).filter(Token.user_id == current_user.id).delete()
    else:
        db.query(Token).filter(Token.token == token).delete()
    db.commit()
    return {"message": "Successfully logged out"}


@router.post("/register")
def register(user_data: UserRegisterSchema, db: Session = Depends(get_db)):
    if db.query(User).filter(User.login == user_data.login).first():
        raise HTTPException(status_code=400, detail="Login already registered")
    if db.query(User).filter(User.email == user_data.email).first():
        raise HTTPException(status_code=400, detail="Email already registered")
    db_user = User(
        login=user_data.login,
        email=user_data.email,
        password=get_password_hash(user_data.password),
        role=UserRole.USER,
        is_active=True,
        is_banned=False,
        # TODO: create_aws_credentials()/create_minio_credentials() were never wired in (carried over).
        aws_access_key="",
        aws_secret_key="",
    )
    db.add(db_user)
    db.commit()
    return {"message": "User created successfully"}


@router.get("/users/me", response_model=UserResponseSchema)
def read_user_me(current_user: User = Depends(get_current_active_user)):
    return current_user


@router.put("/users/me")
def update_user(
    user_data: UserUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    user = db.merge(current_user)
    if user_data.email:
        if user_data.old_password is None:
            raise HTTPException(status_code=400, detail="Password required to change email")
        if not user.verify_password(user_data.old_password):
            raise HTTPException(status_code=400, detail="Incorrect password")
        if db.query(User).filter(User.email == user_data.email, User.id != user.id).first():
            raise HTTPException(status_code=400, detail="Email already registered")
        user.email = user_data.email
    if user_data.new_password:
        if not user_data.old_password:
            raise HTTPException(status_code=400, detail="Old password required")
        if not user.verify_password(user_data.old_password):
            raise HTTPException(status_code=400, detail="Incorrect password")
        user.password = get_password_hash(user_data.new_password)
    if user_data.avatar:
        user.avatar = compress_image(user_data.avatar)
    db.commit()
    return {"message": "User updated successfully"}


@router.delete("/users/me")
def delete_user(
    user_data: UserDeleteSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    user = db.merge(current_user)
    if not user.verify_password(user_data.password):
        raise HTTPException(status_code=400, detail="Incorrect password")
    db.delete(user)
    db.commit()
    return {"message": "User deleted successfully"}


@router.get("/admin/users", response_model=list[UserAdminResponseSchema])
def read_users(
    page: int = Query(1, gt=0),
    limit: int = Query(10, gt=0),
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    return db.query(User).order_by(User.id).offset((page - 1) * limit).limit(limit).all()


@router.get("/admin/users/{user_id}", response_model=UserAdminResponseSchema)
def read_user(user_id: int, current_user: User = Depends(get_current_admin_user), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return user


@router.put("/admin/users/{user_id}")
def update_user_admin(
    user_id: int,
    user_data: UserAdminUpdateSchema,
    current_user: User = Depends(get_current_admin_user),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_admin and current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Not authorized to modify admin users")
    for field, value in user_data.model_dump(exclude_unset=True).items():
        if field == "password" and value:
            setattr(user, field, get_password_hash(value))
        else:
            setattr(user, field, value)
    db.commit()
    return {"message": "User updated successfully"}


@router.delete("/admin/users/{user_id}")
def delete_user_admin(user_id: int, current_user: User = Depends(get_current_admin_user), db: Session = Depends(get_db)):
    user = db.query(User).filter(User.id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if user.is_admin and current_user.role != UserRole.SUPER_ADMIN:
        raise HTTPException(status_code=403, detail="Not authorized to delete admin users")
    db.delete(user)
    db.commit()
    return {"message": "User deleted successfully"}


@router.put("/user/profile")
def update_user_profile(
    profile_data: UserUpdateProfileSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    user = db.query(User).filter(User.id == current_user.id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    if not verify_password(profile_data.current_password, user.password):
        raise HTTPException(status_code=401, detail="Current password is incorrect")
    user.email = profile_data.email
    user.password = get_password_hash(profile_data.new_password)
    db.commit()
    return {"message": "Profile updated successfully"}


@router.delete("/user/delete")
def delete_user_account(
    delete_data: UserDeleteSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    if delete_data.password != "DELETE":
        raise HTTPException(status_code=400, detail="Invalid confirmation text")
    user = db.query(User).filter(User.id == current_user.id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    # Previously deleted rows of the unused models/renders tables; the real tables are these.
    db.query(ThreeDRender).filter(ThreeDRender.user_id == user.id).delete()
    db.query(ThreeDModel).filter(ThreeDModel.user_id == user.id).delete()
    db.delete(user)
    db.commit()
    return {"message": "Account deleted successfully"}
