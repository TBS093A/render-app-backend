from pydantic import BaseModel
from enum import Enum


class UserRole(Enum):

    USER: int = 0
    ADMIN: int = -1


class User(BaseModel):
    id: int
    username: str
    password: str
    email: str
    role: UserRole
