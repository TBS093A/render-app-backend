import requests
import base64
import json


class Session:
    def verify(token: str) -> True:
        try:
            response = {"status": 200, "info": "Session Verified"}
            if int(response["status"]) != 200:
                raise Exception(response["info"])
            else:
                return True
        except Exception as error:
            raise error

    def get_user_data(token: str) -> dict:
        try:
            convert_bytes = token.encode("ascii")
            converted_bytes = base64.b64decode(convert_bytes)
            decoded_token = converted_bytes.decode("ascii")
            return json.loads(decoded_token)
        except Exception as error:
            raise error
