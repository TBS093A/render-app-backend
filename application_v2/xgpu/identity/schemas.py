from pydantic import BaseModel, Field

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
    avatar: str | None = None
    max_priority: int | None = Field(default=None, ge=-100, le=100)
    max_guest_tasks: int | None = Field(default=None, ge=0)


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
    max_priority: int | None = None
    max_guest_tasks: int | None = None

    model_config = {"from_attributes": True}
