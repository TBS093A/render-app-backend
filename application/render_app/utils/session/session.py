import requests
import base64
import json

from fastapi import status, Header
from utils.exceptions.exceptions import SessionException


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

