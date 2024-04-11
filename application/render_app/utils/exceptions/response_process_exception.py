from fastapi import status
from fastapi.responses import JSONResponse
from utils.session.session import Session
from utils.exceptions.exceptions import *


class ExceptionResponse:
    def prepare_exception(status_code: int, error: Exception):
        return JSONResponse(
            status_code=status_code,
            content={
                "status": status_code,
                "error": error.__class__.__name__,
                "traceback": str(error),
            },
        )

    def prepare_custom_exception(error: AbstractException):
        return JSONResponse(
            status_code=error.status_code,
            content={
                "status": error.status_code,
                "error": error.type,
                "traceback": error.details,
            },
        )


class ResponseProcessValiation:
    def invoke(
        token: str, class_func, func_args: tuple = (), func_kwargs: dict = {}
    ):
        token = "Bearer eyJ1c2VyX2lkIjogMCwgInVzZXJuYW1lIjogInJvb3QiLCAiZW1haWwiOiAicm9vdEB4LWdwdS5uZXQifQ=="
        try:
            user_id = Session.get_user_data(token)["user_id"]
            class_instance = class_func(token)
            operation_result = class_instance.invoke(
                user_id, token, func_args, **func_kwargs
            )
            return JSONResponse(
                status_code=status.HTTP_200_OK,
                content={
                    "status": status.HTTP_200_OK,
                    "info": class_instance.operation_name,
                    "data": operation_result,
                },
            )
        except SessionException as error:
            return ExceptionResponse.prepare_custom_exception(
                error=error,
            )
        except DatabaseException as error:
            return ExceptionResponse.prepare_custom_exception(
                error=error,
            )
        except JenkinsException as error:
            return ExceptionResponse.prepare_custom_exception(
                error=error,
            )
        except Exception as error:
            return ExceptionResponse.prepare_exception(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                error=error,
            )
