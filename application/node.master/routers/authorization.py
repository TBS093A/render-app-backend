from fastapi import APIRouter

router = APIRouter(
    prefix="/register",
    tags=["user", "register"]
    responses={
        404: {
            "description": "User is already registered"
        },
        403: {
            "description": "Registration is not permitted"
        },
        200: {
            "description": "User register is successful"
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


@router.post("/")
async def register(
    username: str,
    password: str,
    email: str
):
    if security_auth_settings.allow_register:
        # make gRPC request to DB Engine nodes instances 
        if user is None:
            return JSONResponse(
                status_code=200,
                content={
                    "description": "User register is successful"
                    "content": {
                        "username": username,
                        "password": "***",
                        "email": email
                    }
            )
        else:
            return JSONResponse(
                status_code=404,
                content={
                    "description": "User is already registered"
                }
            )
    else:
        return JSONResponse(
            status_code=403,
            content={
                "description": "Registration is not permitted"
            }
        )  
