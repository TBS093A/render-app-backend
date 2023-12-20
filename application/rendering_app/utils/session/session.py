import requests
import base64
import json

from fastapi import status
from utils.exceptions.exceptions import SessionException


class Session:
    def verify(token: str) -> True:
        try:
            response = {"status": 200, "info": "Session Verified"}
            if int(response["status"]) != 200:
                raise SessionException(
                    status_code = response["status"],
                    type = response["error"],
                    error = Exception(response["error"]),
                )
            else:
                return True
        except Exception as error:
            raise SessionException(
                status_code = status.HTTP_401_UNAUTHORIZED,
                type = "Unauthorized Token",
                error = error,
            )

    def get_user_data(token: str) -> dict:
        try:
            convert_bytes = token.encode("ascii")
            converted_bytes = base64.b64decode(convert_bytes)
            decoded_token = converted_bytes.decode("ascii")
            return json.loads(decoded_token)
        except Exception as error:
            raise SessionException(
                status_code = status.HTTP_401_UNAUTHORIZED,
                type = "Invalid Token",
                error = error,
            )
