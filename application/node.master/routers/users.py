from fastapi import APIRouter

from ..config import (
    pagination_settings
)


router = APIRouter(
    prefix="/users",
    tags=["users"]
    responses={}
)


@router.get("/")
async def get_all_users(
    user_id: int, 
    elements_per_page: int = pagination_settings.elements_per_page
):
    # make gRPC request to DB Engine nodes instances
    return


@router.get("/{user_id}")
async def get_single_user(user_id: int):
    # make gRPC request to DB Engine nodes instances
    return


@router.delete("/{user_id}")
async def delete_single_user(user_id: int):
    # make gRPC request to DB Engine nodes instances
    return


@router.put("/{user_id}")
async def update_single_user(
    user_id: int,
    username: str = None,
    password: str = None,
    email: str = None
):
    # make gRPC request to DB Engine nodes instances
    return


