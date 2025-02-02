from fastapi import FastAPI, Depends, HTTPException, status, Request
from fastapi.security import OAuth2PasswordRequestForm
from fastapi_login import LoginManager
from fastapi_login.exceptions import InvalidCredentialsException

from .abstract_process import AbstractProcess
from pydantic import BaseModel

from utils.db.models_crud import (
    UserCRUD,
)


# Serializers


class UserRegisterSerializer(BaseModel):
    id: int
    email: str
    password: str


class UserReadSerializer(BaseModel):
    id: int
    email: str


# API

env = EnvSingleton()
manager = LoginManager(env.secret_key, token_url="/auth/token")


class LoginUser(AbstractProcess):

    operation_name: str = "Login User"

    def invoke(data: OAuth2PasswordRequestForm = Depends()):
        email = data.username
        password = data.password
        user = UserCRUD().read_by_email(email)
        if not user or user.password != password:
            raise InvalidCredentialsException

        access_token = manager.create_access_token(
            data={"sub": email}, expires=timedelta(minutes=30)
        )

        return {
            "access_token": access_token,
            "token_type": "bearer"
        }


class RegisterUser(AbstractProcess):

    operation_name: str = "Register User"

    def invoke(self, data: UserCreate) -> str:

        if UserCRUD().verify_user_is_not_exist(data.email):
            return UserCRUD().create(
                email = data.email,
                password = data.password
            )


class ProtectedRoute(AbstractProcess):

    operation_name: str = "Protected Route"

    def invoke(self, user=Depends(manager)):
        return {
            "message": f"Welcome {user.email}"
        }


class RefreshToken(AbstractProcess):

    operation_name: str = "Refresh Token"

    def invoke(self, user=Depends(manager)):
        new_access_token = manager.create_access_token(
            data={"sub": user.email}, expires=timedelta(minutes=30)
        )
        return {
            "access_token": new_access_token,
            "token_type": "bearer"
        }

