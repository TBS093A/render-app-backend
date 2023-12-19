from utils.session.session import Session


class ResponseProcessValiation:
    def invoke(
        token: str, class_func, func_args: tuple = (), func_kwargs: dict = {}
    ):
        response = {}
        try:
            if Session.verify(token):
                class_instance = class_func(token)
                operation_result = class_instance.invoke(
                    *func_args, **func_kwargs
                )
                return {
                    "status": 200,
                    "info": class_instance.operation_name,
                    "data": operation_result,
                }
        except Exception as error:
            return {
                "status": 500,
                "error": "Internal Server Error",
                "traceback": str(error),
            }
