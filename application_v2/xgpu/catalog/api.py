"""3D models, AI models, renders and datasets.

Access rules come from ``xgpu.authz`` (one policy for every shared resource); files are moved by
clients and agents through presigned URLs from the ``Storage`` port, never through the backend.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_active_user
from xgpu.authz.guards import load_editable, load_readable, load_removable
from xgpu.authz.policy import AI_MODELS, DATASETS, RENDERS, THREE_D_MODELS, SharedResource, can_edit, visible
from xgpu.catalog.models import AiModel, Dataset, ThreeDModel
from xgpu.catalog.schemas import (
    AiModelCreateSchema,
    AiModelResponseSchema,
    AiModelUpdateSchema,
    DatasetCreateSchema,
    DatasetResponseSchema,
    DatasetUpdateSchema,
    StoredFile,
    ThreeDModelCreateSchema,
    ThreeDModelResponseSchema,
    ThreeDModelUpdateSchema,
    ThreeDModelVersionCreateSchema,
    ThreeDRenderResponseSchema,
    ThreeDRenderUpdateSchema,
    UploadPolicy,
)
from xgpu.db import get_db
from xgpu.identity.models import User
from xgpu.pagination import Page, PageParams, paginate
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.storage.files import FileSchema, file_page, folder_query

router = APIRouter(tags=["catalog"])


def next_version(version: str) -> str:
    """``"1.9"`` -> ``"1.10"``: versions are major.minor counters, not floats."""
    major, _, minor = (version or "1.0").partition(".")
    return f"{major}.{int(minor or 0) + 1}"


def _files(storage: Storage, prefix: str) -> list[StoredFile]:
    return [StoredFile(key=key, url=storage.presign_get(key)) for key in storage.list(prefix)]


def _list(db: Session, user: User, resource: SharedResource, params: PageParams, schema) -> dict:
    return paginate(visible(db, user, resource), params, resource.model.id, schema.model_validate)


def _save(db: Session, obj):
    """Insert ``obj``, derive its storage path from the new id, commit."""
    db.add(obj)
    db.flush()
    obj.assign_path()
    db.commit()
    db.refresh(obj)
    return obj


def _remove(db: Session, storage: Storage, obj) -> None:
    """Delete the row first: if storage then fails, only orphaned files remain, never a row
    pointing at missing files."""
    prefix = obj.storage_prefix
    db.delete(obj)
    db.commit()
    storage.delete_prefix(prefix)


# --- 3D models ----------------------------------------------------------------------------------


def _three_d_model(model: ThreeDModel, storage: Storage, *, upload: bool = False) -> ThreeDModelResponseSchema:
    data = ThreeDModelResponseSchema.model_validate(model)
    data.download_url = storage.presign_get(model.path)
    if upload:
        data.upload_url = storage.presign_put(model.path)
    return data


@router.get("/3d/models", response_model=Page[ThreeDModelResponseSchema])
def get_models(
    params: PageParams = Depends(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    return _list(db, current_user, THREE_D_MODELS, params, ThreeDModelResponseSchema)


@router.get("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def get_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    return _three_d_model(load_readable(db, current_user, THREE_D_MODELS, model_id), storage)


@router.post("/3d/models", response_model=ThreeDModelResponseSchema)
def create_model(
    data: ThreeDModelCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = _save(db, ThreeDModel(user_id=current_user.id, version="1.0", **data.model_dump()))
    return _three_d_model(model, storage, upload=True)


@router.post("/3d/models/{model_id}/versions", response_model=ThreeDModelResponseSchema)
def create_model_version(
    model_id: int,
    data: ThreeDModelVersionCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    current = load_editable(db, current_user, THREE_D_MODELS, model_id)
    model = _save(
        db,
        ThreeDModel(
            user_id=current.user_id,
            name=current.name,
            version=data.version or next_version(current.version),
            extension=data.extension or current.extension,
            size=data.size or current.size,
        ),
    )
    return _three_d_model(model, storage, upload=True)


@router.put("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def update_model(
    model_id: int,
    data: ThreeDModelUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = load_editable(db, current_user, THREE_D_MODELS, model_id)
    model.name = data.name
    db.commit()
    return _three_d_model(model, storage)


@router.delete("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def delete_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = load_removable(db, current_user, THREE_D_MODELS, model_id)
    response = ThreeDModelResponseSchema.model_validate(model)
    _remove(db, storage, model)
    return response


# --- renders (created by blender-render jobs) ---------------------------------------------------


@router.get("/3d/renders", response_model=Page[ThreeDRenderResponseSchema])
def get_renders(
    params: PageParams = Depends(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    return _list(db, current_user, RENDERS, params, ThreeDRenderResponseSchema)


@router.get("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def get_render(
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    render = load_readable(db, current_user, RENDERS, render_id)
    data = ThreeDRenderResponseSchema.model_validate(render)
    data.files = _files(storage, render.storage_prefix)
    return data


@router.put("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def update_render(
    render_id: int,
    data: ThreeDRenderUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    render = load_editable(db, current_user, RENDERS, render_id)
    render.name = data.name
    db.commit()
    return ThreeDRenderResponseSchema.model_validate(render)


@router.delete("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def delete_render(
    render_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    render = load_removable(db, current_user, RENDERS, render_id)
    response = ThreeDRenderResponseSchema.model_validate(render)
    _remove(db, storage, render)
    return response


# --- AI models ----------------------------------------------------------------------------------


def _ai_model(model: AiModel, user: User, storage: Storage) -> AiModelResponseSchema:
    data = AiModelResponseSchema.model_validate(model)
    data.files = _files(storage, model.storage_prefix)
    if can_edit(user, model):
        data.upload = UploadPolicy(**storage.presign_post(model.storage_prefix))
    return data


@router.get("/ai/models", response_model=Page[AiModelResponseSchema])
def get_ai_models(
    params: PageParams = Depends(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    return _list(db, current_user, AI_MODELS, params, AiModelResponseSchema)


@router.get("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def get_ai_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    return _ai_model(load_readable(db, current_user, AI_MODELS, model_id), current_user, storage)


@router.post("/ai/models", response_model=AiModelResponseSchema)
def create_ai_model(
    data: AiModelCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = _save(db, AiModel(user_id=current_user.id, **data.model_dump()))
    return _ai_model(model, current_user, storage)


@router.put("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def update_ai_model(
    model_id: int,
    data: AiModelUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = load_editable(db, current_user, AI_MODELS, model_id)
    for field, value in data.model_dump(exclude_unset=True, exclude_none=True).items():
        setattr(model, field, value)
    db.commit()
    return _ai_model(model, current_user, storage)


@router.delete("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def delete_ai_model(
    model_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = load_removable(db, current_user, AI_MODELS, model_id)
    response = AiModelResponseSchema.model_validate(model)
    _remove(db, storage, model)
    return response


# --- datasets -----------------------------------------------------------------------------------


def _dataset(dataset: Dataset, user: User, storage: Storage) -> DatasetResponseSchema:
    data = DatasetResponseSchema.model_validate(dataset)
    if not dataset.sealed and can_edit(user, dataset):
        data.upload = UploadPolicy(**storage.presign_post(dataset.storage_prefix))
    return data


@router.get("/datasets", response_model=Page[DatasetResponseSchema])
def get_datasets(
    params: PageParams = Depends(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
):
    return _list(db, current_user, DATASETS, params, DatasetResponseSchema)


@router.get("/datasets/{dataset_id}", response_model=DatasetResponseSchema)
def get_dataset(
    dataset_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    return _dataset(load_readable(db, current_user, DATASETS, dataset_id), current_user, storage)


@router.get("/datasets/{dataset_id}/files", response_model=Page[FileSchema])
def get_dataset_files(
    dataset_id: int,
    params: PageParams = Depends(),
    folder: str = folder_query(),
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    dataset = load_readable(db, current_user, DATASETS, dataset_id)
    return file_page(storage, dataset.storage_prefix, folder, params)


@router.post("/datasets", response_model=DatasetResponseSchema)
def create_dataset(
    data: DatasetCreateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """An open dataset: upload its files with the returned policy, then seal it."""
    dataset = _save(db, Dataset(user_id=current_user.id, **data.model_dump()))
    return _dataset(dataset, current_user, storage)


@router.post("/datasets/{dataset_id}/seal", response_model=DatasetResponseSchema)
def seal_dataset(
    dataset_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Count the uploaded files and freeze the dataset: from now on it can be a job input."""
    dataset = load_editable(db, current_user, DATASETS, dataset_id)
    if dataset.sealed:
        raise HTTPException(status_code=409, detail="The dataset is already sealed")
    sizes = storage.sizes(dataset.storage_prefix)
    if not sizes:
        raise HTTPException(status_code=422, detail="Upload files before sealing the dataset")
    dataset.seal(len(sizes), sum(sizes.values()))
    db.commit()
    return _dataset(dataset, current_user, storage)


@router.put("/datasets/{dataset_id}", response_model=DatasetResponseSchema)
def update_dataset(
    dataset_id: int,
    data: DatasetUpdateSchema,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    dataset = load_editable(db, current_user, DATASETS, dataset_id)
    for field, value in data.model_dump(exclude_unset=True).items():
        if value is not None or field == "description":
            setattr(dataset, field, value)
    db.commit()
    return _dataset(dataset, current_user, storage)


@router.delete("/datasets/{dataset_id}", response_model=DatasetResponseSchema)
def delete_dataset(
    dataset_id: int,
    current_user: User = Depends(get_current_active_user),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    dataset = load_removable(db, current_user, DATASETS, dataset_id)
    response = DatasetResponseSchema.model_validate(dataset)
    _remove(db, storage, dataset)
    return response
