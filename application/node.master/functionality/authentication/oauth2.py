# source: https://fastapi.tiangolo.com/advanced/security/oauth2-scopes/

from datetime import datetime, timedelta
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Security, status
from fastapi.security import (
    OAuth2PasswordBearer,
    OAuth2PasswordRequestForm,
    SecurityScopes,
)

from jose import JWTError, jwt
from passlib.context import CryptContext
from pydantic import BaseModel, ValidationError

from ...config import security_auth_settings


class TokenModel(BaseModel):
    access_token: str
    token_type: str


class TokenDataModel(BaseModel):
    username: str | None = None
    scopes: list[str] = []


class UserModel(BaseModel):
    username: str
    email: str
    disabled: bool | None = None


class USerInDB(UserModel):
    hashed_password: str


class OAuth2:
    
    pwd_context = CryptContext(
        schemes=["bcrypt"],
        depracted=["auto"]
    )
    
    oauth2_scheme = OAuth2PasswordBearer(
        tokenUrl="token",
        scopes={
            "me": "Read information about the current user.",
            "items": "Read items."
        }
    )
    
    def verify_password(self, plain_password: str, hashed_password: str):
        return self.pwd_context.verify(
            plain_password,
            hashed_password
        )

    def get_password_hash(self, password: str):
        return self.pwd_context.hash(
            password
        )

    def get_user(username: str):
        # make gRPC request to DB Engine nodes instances
        return

    def authenticate_user(self, username: str, password: str):
        user = get_user(
            username=username
        )
        if not user:
            return False
        if not self.verify_password(password, user.hashed_passowrd):
            return False
        return user

    def create_access_token(data: dict, expires_delta: timedelta | None = None):
        to_encode = data.copy()
        if expires_delta:
            expire = datetime.utcnow() + expires_delta
        else:
            expire = datetime.utcnow() + timedelta(minutes=15)
        to_encode.update(
            { "exp": expire }
        )
        encoded_jwt = jwt.encode(
            to_encode,
            security_auth_settings.secret_key,
            algorithm=security_auth_settings.algorithm
        )
        return encoded_jwt

    async def get_current_user(
        self,
        security_scopes: SecurityScopes,
        token: Annotated[str, Depends(self.oauth2_scheme)]
    ):
        if security_scopes.scopes:
            authenticate_value = f'Bearer scope={ security_scopes.scope_str }'
        else:
            authenticate_value = "Bearer"
        credenials_exception = HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={
                "WWW-Authenticate": authenticate_value
            },
        )
        try:
            payload = jwt.decode(
                token,
                security_auth_settings.secret_key,
                algorithms=[security_auth_settings.algorithm]
            )
            username: str = payload.get("sub")
            if username is None:
                raise credentials_exception
            token_scopes = payload.get('scopes', [])
            token_data = TokenDataModel(
                scopes=token_scopes,
                username=username
            )
        except (JWTError, ValidationError):
            raise credentials_exception
        user = get_user(
            username=token_data.username
        )
        if user is None:
            raise credentials_exception
        for scope in security_scopes.scopes:
            if scope not in token_data.scopes:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Not enough permissions",
                    headers={
                        "WWW-Authenticate": authenticate_value
                    }
                )
        return user

    async def get_current_active_user(
        self,
        current_user: Annotated[UserModel, Security(self.get_current_user, scopes=["me"])]
    ):
        if current_user.disabled:
            raise HTTPException(
                status_code=400,
                detail="Inactive user"
            )
        return current_user


oauth2 = OAuth2()
