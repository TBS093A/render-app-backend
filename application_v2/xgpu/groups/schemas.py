from pydantic import BaseModel

from xgpu.identity.models import UserRole

_ORM = {"protected_namespaces": (), "from_attributes": True}


class GroupCreateSchema(BaseModel):
    name: str
    description: str
    moderator_write_allowed: bool = False
    user_write_allowed: bool = False
    moderator_remove_allowed: bool = False
    user_remove_allowed: bool = False
    user_read_allowed: bool = True
    moderator_read_allowed: bool = True


class GroupUpdateSchema(BaseModel):
    name: str | None = None
    description: str | None = None
    moderator_write_allowed: bool | None = None
    user_write_allowed: bool | None = None
    moderator_remove_allowed: bool | None = None
    user_remove_allowed: bool | None = None
    user_read_allowed: bool | None = None
    moderator_read_allowed: bool | None = None


class GroupMemberAddSchema(BaseModel):
    user_id: int
    role: UserRole = UserRole.USER


class GroupMemberUpdateSchema(BaseModel):
    role: UserRole | None = None


class GroupMemberResponseSchema(BaseModel):
    id: int
    group_id: int
    user_id: int
    role: UserRole

    model_config = _ORM


class GroupThreeDModelResponseSchema(BaseModel):
    id: int
    group_id: int
    model_id: int

    model_config = _ORM


class GroupAiModelResponseSchema(BaseModel):
    id: int
    group_id: int
    model_id: int

    model_config = _ORM


class GroupDatasetResponseSchema(BaseModel):
    id: int
    group_id: int
    dataset_id: int

    model_config = _ORM


class GroupServerResponseSchema(BaseModel):
    id: int
    group_id: int
    server_id: int

    model_config = _ORM


class GroupRenderResponseSchema(BaseModel):
    id: int
    group_id: int
    render_id: int

    model_config = _ORM


class GroupJobResponseSchema(BaseModel):
    id: int
    group_id: int
    job_id: str

    model_config = _ORM


class GroupResponseSchema(BaseModel):
    id: int
    name: str
    description: str
    admin_id: int
    moderator_write_allowed: bool
    user_write_allowed: bool
    members: list[GroupMemberResponseSchema]
    three_d_models: list[GroupThreeDModelResponseSchema]
    ai_models: list[GroupAiModelResponseSchema]
    servers: list[GroupServerResponseSchema]
    renders: list[GroupRenderResponseSchema]
    datasets: list[GroupDatasetResponseSchema]
    jobs: list[GroupJobResponseSchema]

    model_config = _ORM
