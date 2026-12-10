from datetime import datetime

from pydantic import BaseModel, Field, model_validator

_ORM = {"protected_namespaces": (), "from_attributes": True}


class StoredFile(BaseModel):
    key: str
    url: str


class UploadPolicy(BaseModel):
    """Browser form upload (POST multipart) for any file under the object's prefix."""

    url: str
    fields: dict


# --- 3D models ----------------------------------------------------------------------------------


class ThreeDModelCreateSchema(BaseModel):
    name: str = Field(min_length=1)
    extension: str = Field(min_length=1, pattern=r"^[A-Za-z0-9]+$")
    size: str
    project_id: int | None = None


class ThreeDModelVersionCreateSchema(BaseModel):
    """A new file for an existing model; omitted fields are taken from the current version."""

    version: str | None = Field(default=None, pattern=r"^\d+\.\d+$")
    extension: str | None = Field(default=None, pattern=r"^[A-Za-z0-9]+$")
    size: str | None = None


class ThreeDModelUpdateSchema(BaseModel):
    name: str = Field(min_length=1)


class ThreeDModelResponseSchema(BaseModel):
    id: int
    user_id: int
    project_id: int | None = None
    name: str
    extension: str
    size: str
    path: str
    version: str
    download_url: str | None = None
    upload_url: str | None = None  # presigned PUT, only right after the row is created

    model_config = _ORM


# --- AI models ----------------------------------------------------------------------------------


class AiModelCreateSchema(BaseModel):
    name: str = Field(min_length=1)
    is_public: bool = False
    project_id: int | None = None


class AiModelUpdateSchema(BaseModel):
    name: str | None = Field(default=None, min_length=1)
    is_public: bool | None = None


class AiModelResponseSchema(BaseModel):
    id: int
    user_id: int
    project_id: int | None = None
    name: str
    path: str
    is_public: bool
    files: list[StoredFile] | None = None
    upload: UploadPolicy | None = None  # only for the owner / project writer

    model_config = _ORM


# --- renders ------------------------------------------------------------------------------------


class ThreeDRenderUpdateSchema(BaseModel):
    name: str = Field(min_length=1)


class ThreeDRenderResponseSchema(BaseModel):
    id: int
    user_id: int
    project_id: int | None = None
    model_id: int | None
    job_id: str | None = None
    name: str
    path: str
    files: list[StoredFile] | None = None

    model_config = _ORM


# --- datasets -----------------------------------------------------------------------------------


class DatasetCreateSchema(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2_000)
    is_public: bool = False
    project_id: int | None = None


class DatasetUpdateSchema(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2_000)
    is_public: bool | None = None


class DatasetResponseSchema(BaseModel):
    id: int
    user_id: int
    project_id: int | None = None
    name: str
    description: str | None = None
    path: str
    published_prefix: str | None = None
    active_version: int = 0
    manifest_sha256: str | None = None
    is_public: bool
    sealed: bool
    sealed_at: datetime | None = None
    file_count: int = 0
    size_bytes: int | None = None
    job_id: str | None = None
    created_at: datetime
    upload: UploadPolicy | None = None  # only while open, for the owner / project writer

    model_config = _ORM

    @model_validator(mode="after")
    def _use_published_prefix_as_path(self) -> "DatasetResponseSchema":
        if self.published_prefix:
            self.path = self.published_prefix
        return self


class DatasetVersionResponseSchema(BaseModel):
    id: int
    dataset_id: int
    version: int
    parent_version_id: int | None = None
    published_prefix: str
    manifest_sha256: str
    file_count: int
    size_bytes: int
    diff_summary: dict | None = None
    published_at: datetime

    model_config = _ORM
