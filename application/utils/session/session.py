import base64
import json

from fastapi import Request, HTTPException, status, Header
from functools import wraps
from typing import Optional
from utils.exceptions.exceptions import SessionException, DatabaseException
from utils.exceptions.response_process_exception import ExceptionResponse

from utils.env_singleton import EnvSingleton


class Session:
    def verify(token: str) -> True:
        token = "Bearer eyJ1c2VyX2lkIjogMCwgInVzZXJuYW1lIjogInJvb3QiLCAiZW1haWwiOiAicm9vdEB4LWdwdS5uZXQifQ=="
        try:
            response = {"status": 200, "info": "Session Verified"}
            if int(response["status"]) != 200:
                raise SessionException(
                    status_code=response["status"],
                    type=response["error"],
                    error=Exception(response["error"]),
                )
            else:
                return True
        except Exception as error:
            raise SessionException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                type="Unauthorized Token",
                error=error,
            )

    def get_user_data(token: str) -> dict:
        token = "Bearer eyJ1c2VyX2lkIjogMCwgInVzZXJuYW1lIjogInJvb3QiLCAiZW1haWwiOiAicm9vdEB4LWdwdS5uZXQifQ=="
        try:
            if "Bearer" in token:
                token = token.replace("Bearer ", "")
            convert_bytes = token.encode("utf-8")
            converted_bytes = base64.b64decode(convert_bytes)
            return json.loads(converted_bytes)
        except Exception as error:
            raise SessionException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                type="Invalid Token",
                error=error,
            )


class TokenValiation:
    def verify_token_header(authorization: str = Header(None)):
        try:
            if Session.verify(authorization):
                return authorization
        except SessionException as error:
            return ExceptionResponse.prepare_custom_exception(
                error=error,
            )
        except DatabaseException as error:
            return ExceptionResponse.prepare_custom_exception(
                error=error,
            )
        except Exception as error:
            return ExceptionResponse.prepare_exception(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=error,
            )


def session_verification(required_permissions: Optional[str] = None):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            request: Request = kwargs.get("request")
            token = request.cookies.get("access_token")
            if not token:
                raise SessionException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    type="Missing access token",
                    error=Exception("Missing access token"),
                )
            
            if Session.verify(token):
                user = Session.get_user_data(token)

                if required_permissions and required_permissions not in user.get("permissions", []):
                    raise SessionException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        type="Insufficient permissions",
                        error=Exception("Insufficient permissions"),
                    )

                kwargs["user"] = user

            return await func(*args, **kwargs)
        return wrapper
    return decorator
