from fastapi import APIRouter, HTTPException, Depends
from typing import Annotated
from fastapi.security import (
    OAuth2PasswordBearer,
    OAuth2PasswordRequestForm,
    SecurityScopes,
)
from ..functionality.authentication.oauth2 import (
    oauth2,
    UserModel
)


router = APIRouter(
    prefix="/auth",
    tags=["user"],
    responses={}
)


@router.post(
    "/",
    responses={}
)
async def login(form_data: Annotated[OAuth2PasswordRequestForm, Depends()]):
    user = oauth2.authenticate_user(
        form_data.username,
        form_data.password
    )
    if not user:
        raise HTTPException(
            status_code=400,
            detail="Incorrect username or password"
        )
    access_token_expires = timedelta(
        minutes=security_auth_settings.access_token_expire_minutes
    )
    access_token = oauth2.create_access_token(
        data={
            "sub": user.username, "scopes": form_data.scopes
        },
        expires_delta=access_token_expires
    )
    return {
        "access_token": access_token, "token_type": "bearer"
    }


@router.get(
    "/me/",
    responses={}
)
async def get_current_user(
    current_user: Annotated[UserModel, Depends(oauth2.get_current_active_user)]
):
    return current_user


@router.get(
    "/me/status/",
    responses={}
)
async def get_current_user_status(
    current_user: Annotated[UserModel, Depends(oauth2.get_current_user)]
):
    return {
        "status": "ok"
    }
