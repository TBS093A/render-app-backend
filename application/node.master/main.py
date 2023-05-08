from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from .config import (
    general_settings,
    security_auth_settings
)


app = FastAPI()

  
class UserModel(BaseModel):
    
    username: str
    password: str
    email: str


@app.post(
    "/user/register", 
    response_model=UserModel,
    responses={
        404: {
            "description": "User already registered"
        },
        403: {
            "description": "Registration is not permitted"
        },
        200: {
            "description": "User register successful"
            "content": {
                "application/json": {
                    "example": {
                        "username": "username",
                        "password": "password",
                        "email": "email"
                    }
                }
            }
        },
    }
)
async def register(username: str, password: str, email: str):
    if security_auth_settings.allow_register:
        return JSONResponse(
            status_code=200,
            content={
                "username": username,
                "password": "***",
                "email": email
            }
        )
    else:
        return JSONResponse(
            status_code=403,
            content={
                "description": "Registration is not permitted"
            }
        )
