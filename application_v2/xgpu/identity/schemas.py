from pydantic import BaseModel

from xgpu.identity.models import UserRole


class UserRegisterSchema(BaseModel):
    login: str
    email: str
    password: str


class UserUpdateSchema(BaseModel):
    email: str | None = None
    old_password: str | None = None
    new_password: str | None = None
    avatar: str | None = None


class UserDeleteSchema(BaseModel):
    password: str


class UserAdminUpdateSchema(BaseModel):
    email: str | None = None
    password: str | None = None
    role: UserRole | None = None
    is_active: bool | None = None
    is_banned: bool | None = None
    objections: str | None = None
    aws_secret_key: str | None = None
    aws_access_key: str | None = None
    avatar: str | None = None


class UserUpdateProfileSchema(BaseModel):
    email: str
    current_password: str
    new_password: str


class UserResponseSchema(BaseModel):
    id: int
    login: str
    email: str
    avatar: str | None
    role: UserRole

    model_config = {"from_attributes": True}


class UserAdminResponseSchema(BaseModel):
    id: int
    login: str
    email: str
    avatar: str | None
    role: UserRole
    is_active: bool
    is_banned: bool
    objections: str | None
    aws_secret_key: str | None
    aws_access_key: str | None
    password: str

    model_config = {"from_attributes": True}
