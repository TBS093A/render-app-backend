from pydantic import BaseModel

from xgpu.catalog.models import StorageType

_ORM = {"protected_namespaces": (), "from_attributes": True}


class ThreeDModelCreateSchema(BaseModel):
    name: str
    extension: str
    size: str
    storage_type: StorageType = StorageType.MINIO


class ThreeDModelUpdateSchema(BaseModel):
    name: str | None = None
    version: str | None = None
    extension: str | None = None
    is_upgrade_file: bool = False


class ThreeDModelResponseSchema(BaseModel):
    id: int
    user_id: int
    name: str
    extension: str
    size: str
    storage_type: StorageType
    path: str
    version: str
    access_key: str | None = None
    secret_key: str | None = None

    model_config = _ORM


class ThreeDModelListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: list[ThreeDModelResponseSchema]


class AiModelCreateSchema(BaseModel):
    name: str
    storage_type: StorageType = StorageType.MINIO
    is_public: bool = False


class AiModelUpdateSchema(BaseModel):
    name: str | None = None
    is_public: bool | None = None


class AiModelResponseSchema(BaseModel):
    id: int
    user_id: int
    name: str
    storage_type: StorageType
    path: str
    is_public: bool
    access_key: str | None = None
    secret_key: str | None = None

    model_config = _ORM


class AiModelListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: list[AiModelResponseSchema]


class ThreeDRenderCreateSchema(BaseModel):
    name: str
    model_id: int
    storage_type: StorageType = StorageType.MINIO

    model_config = _ORM


class ThreeDRenderUpdateSchema(BaseModel):
    name: str | None = None


class ThreeDRenderResponseSchema(BaseModel):
    id: int
    user_id: int
    model_id: int
    job_id: str | None = None
    name: str
    storage_type: StorageType
    path: str
    access_key: str | None = None
    secret_key: str | None = None

    model_config = _ORM


class ThreeDRenderListResponseSchema(BaseModel):
    page: int
    limit: int
    total_count: int
    items: list[ThreeDRenderResponseSchema]
