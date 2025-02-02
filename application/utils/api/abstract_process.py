from utils.session.session import Session
from pydantic import BaseModel


# Serializers


class ErrorResponseSerializer(BaseModel):
    status: int
    error: str
    traceback: str


# API


class AbstractProcess:

    operation_name: str = ""

    def __init__(self, token: str):
        self.user_metadata: dict[str, str] = Session.get_user_data(token)

    def invoke(self, *args, **kwargs) -> str:
        pass
