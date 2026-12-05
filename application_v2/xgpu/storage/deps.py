from fastapi import Request

from xgpu.storage.base import Storage


def get_storage(request: Request) -> Storage:
    return request.app.state.storage
