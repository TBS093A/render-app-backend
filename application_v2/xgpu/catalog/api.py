"""3D models, AI models, renders and datasets.

Access rules come from ``xgpu.authz`` (one policy for every shared / project-scoped resource);
files are moved by clients and agents through presigned URLs from the ``Storage`` port, never
through the backend.
"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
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
from xgpu.pagination import Page, PageParams, paginate
from xgpu.storage.base import Storage
from xgpu.storage.deps import get_storage
from xgpu.storage.files import FileSchema, file_page, folder_query
from xgpu.tenancy.service import require_project_access

router = APIRouter(tags=["catalog"])


def next_version(version: str) -> str:
    """``"1.9"`` -> ``"1.10"``: versions are major.minor counters, not floats."""
    major, _, minor = (version or "1.0").partition(".")
    return f"{major}.{int(minor or 0) + 1}"


def _files(storage: Storage, prefix: str) -> list[StoredFile]:
    return [StoredFile(key=key, url=storage.presign_get(key)) for key in storage.list(prefix)]


def _list(
    db: Session,
    principal: Principal,
    resource: SharedResource,
    params: PageParams,
    schema,
    project_id: int | None = None,
) -> dict:
    if project_id is not None:
        require_project_access(db, principal, project_id, write=False)
    return paginate(
        visible(db, principal, resource, project_id=project_id),
        params,
        resource.model.id,
        schema.model_validate,
    )


def _owner_user_id(principal: Principal) -> int:
    if principal.user_id is None:
        raise HTTPException(status_code=403, detail="Service account has no backing user owner")
    return principal.user_id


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
    project_id: int | None = None,
    principal: Principal = Depends(require_principal("models:read")),
    db: Session = Depends(get_db),
):
    return _list(db, principal, THREE_D_MODELS, params, ThreeDModelResponseSchema, project_id=project_id)


@router.get("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def get_model(
    model_id: int,
    principal: Principal = Depends(require_principal("models:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    return _three_d_model(load_readable(db, principal, THREE_D_MODELS, model_id), storage)


@router.post("/3d/models", response_model=ThreeDModelResponseSchema)
def create_model(
    data: ThreeDModelCreateSchema,
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    target_project_id = data.project_id if data.project_id is not None else principal.project_id
    require_project_access(db, principal, target_project_id, write=True)
    payload = data.model_dump(exclude={"project_id"})
    model = _save(
        db,
        ThreeDModel(user_id=_owner_user_id(principal), project_id=target_project_id, version="1.0", **payload),
    )
    return _three_d_model(model, storage, upload=True)


@router.post("/3d/models/{model_id}/versions", response_model=ThreeDModelResponseSchema)
def create_model_version(
    model_id: int,
    data: ThreeDModelVersionCreateSchema,
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    current = load_editable(db, principal, THREE_D_MODELS, model_id)
    model = _save(
        db,
        ThreeDModel(
            user_id=current.user_id,
            project_id=current.project_id,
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
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = load_editable(db, principal, THREE_D_MODELS, model_id)
    model.name = data.name
    db.commit()
    return _three_d_model(model, storage)


@router.delete("/3d/models/{model_id}", response_model=ThreeDModelResponseSchema)
def delete_model(
    model_id: int,
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = load_removable(db, principal, THREE_D_MODELS, model_id)
    response = ThreeDModelResponseSchema.model_validate(model)
    _remove(db, storage, model)
    return response


# --- renders (created by blender-render jobs) ---------------------------------------------------


@router.get("/3d/renders", response_model=Page[ThreeDRenderResponseSchema])
def get_renders(
    params: PageParams = Depends(),
    project_id: int | None = None,
    principal: Principal = Depends(require_principal("models:read")),
    db: Session = Depends(get_db),
):
    return _list(db, principal, RENDERS, params, ThreeDRenderResponseSchema, project_id=project_id)


@router.get("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def get_render(
    render_id: int,
    principal: Principal = Depends(require_principal("models:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    render = load_readable(db, principal, RENDERS, render_id)
    data = ThreeDRenderResponseSchema.model_validate(render)
    data.files = _files(storage, render.storage_prefix)
    return data


@router.put("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def update_render(
    render_id: int,
    data: ThreeDRenderUpdateSchema,
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
):
    render = load_editable(db, principal, RENDERS, render_id)
    render.name = data.name
    db.commit()
    return ThreeDRenderResponseSchema.model_validate(render)


@router.delete("/3d/renders/{render_id}", response_model=ThreeDRenderResponseSchema)
def delete_render(
    render_id: int,
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    render = load_removable(db, principal, RENDERS, render_id)
    response = ThreeDRenderResponseSchema.model_validate(render)
    _remove(db, storage, render)
    return response


# --- AI models ----------------------------------------------------------------------------------


def _ai_model(model: AiModel, principal: Principal, storage: Storage, db: Session) -> AiModelResponseSchema:
    data = AiModelResponseSchema.model_validate(model)
    data.files = _files(storage, model.storage_prefix)
    if can_edit(principal, model, db=db):
        data.upload = UploadPolicy(**storage.presign_post(model.storage_prefix))
    return data


@router.get("/ai/models", response_model=Page[AiModelResponseSchema])
def get_ai_models(
    params: PageParams = Depends(),
    project_id: int | None = None,
    principal: Principal = Depends(require_principal("models:read")),
    db: Session = Depends(get_db),
):
    return _list(db, principal, AI_MODELS, params, AiModelResponseSchema, project_id=project_id)


@router.get("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def get_ai_model(
    model_id: int,
    principal: Principal = Depends(require_principal("models:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    return _ai_model(load_readable(db, principal, AI_MODELS, model_id), principal, storage, db)


@router.post("/ai/models", response_model=AiModelResponseSchema)
def create_ai_model(
    data: AiModelCreateSchema,
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    target_project_id = data.project_id if data.project_id is not None else principal.project_id
    require_project_access(db, principal, target_project_id, write=True)
    payload = data.model_dump(exclude={"project_id"})
    model = _save(db, AiModel(user_id=_owner_user_id(principal), project_id=target_project_id, **payload))
    return _ai_model(model, principal, storage, db)


@router.put("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def update_ai_model(
    model_id: int,
    data: AiModelUpdateSchema,
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = load_editable(db, principal, AI_MODELS, model_id)
    for field, value in data.model_dump(exclude_unset=True, exclude_none=True).items():
        setattr(model, field, value)
    db.commit()
    return _ai_model(model, principal, storage, db)


@router.delete("/ai/models/{model_id}", response_model=AiModelResponseSchema)
def delete_ai_model(
    model_id: int,
    principal: Principal = Depends(require_principal("models:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    model = load_removable(db, principal, AI_MODELS, model_id)
    response = AiModelResponseSchema.model_validate(model)
    _remove(db, storage, model)
    return response


# --- datasets -----------------------------------------------------------------------------------


def _dataset(dataset: Dataset, principal: Principal, storage: Storage, db: Session) -> DatasetResponseSchema:
    data = DatasetResponseSchema.model_validate(dataset)
    if not dataset.sealed and can_edit(principal, dataset, db=db):
        data.upload = UploadPolicy(**storage.presign_post(dataset.storage_prefix))
    return data


@router.get("/datasets", response_model=Page[DatasetResponseSchema])
def get_datasets(
    params: PageParams = Depends(),
    project_id: int | None = None,
    principal: Principal = Depends(require_principal("datasets:read")),
    db: Session = Depends(get_db),
):
    return _list(db, principal, DATASETS, params, DatasetResponseSchema, project_id=project_id)


@router.get("/datasets/{dataset_id}", response_model=DatasetResponseSchema)
def get_dataset(
    dataset_id: int,
    principal: Principal = Depends(require_principal("datasets:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    return _dataset(load_readable(db, principal, DATASETS, dataset_id), principal, storage, db)


@router.get("/datasets/{dataset_id}/files", response_model=Page[FileSchema])
def get_dataset_files(
    dataset_id: int,
    params: PageParams = Depends(),
    folder: str = folder_query(),
    principal: Principal = Depends(require_principal("datasets:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    dataset = load_readable(db, principal, DATASETS, dataset_id)
    return file_page(storage, dataset.storage_prefix, folder, params)


@router.post("/datasets", response_model=DatasetResponseSchema)
def create_dataset(
    data: DatasetCreateSchema,
    principal: Principal = Depends(require_principal("datasets:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """An open dataset: upload its files with the returned policy, then seal it."""
    target_project_id = data.project_id if data.project_id is not None else principal.project_id
    require_project_access(db, principal, target_project_id, write=True)
    payload = data.model_dump(exclude={"project_id"})
    dataset = _save(db, Dataset(user_id=_owner_user_id(principal), project_id=target_project_id, **payload))
    return _dataset(dataset, principal, storage, db)


def _active_jobs_using_dataset(db: Session, dataset_id: int) -> list[str]:
    from xgpu.jobs.domain import JobStatus
    from xgpu.jobs.models import Job

    active_jobs = (
        db.query(Job)
        .filter(Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]))
        .all()
    )
    in_use: list[str] = []
    for job in active_jobs:
        pinned = job.dataset_refs or []
        if any(isinstance(ref, dict) and ref.get("dataset_id") == dataset_id for ref in pinned):
            in_use.append(job.id)
            continue
        params = job.params or {}
        if any(
            (key == "dataset_id" or key.endswith("_dataset_id")) and value == dataset_id
            for key, value in params.items()
        ):
            in_use.append(job.id)
    return in_use


def _publish_dataset_version(db: Session, storage: Storage, dataset: Dataset):
    from xgpu.catalog.models import DatasetVersion
    from xgpu.catalog.versioning import ArtifactManifest, publish_staged_version

    next_ver = (dataset.active_version or 0) + 1
    parent_row = (
        db.query(DatasetVersion)
        .filter(DatasetVersion.dataset_id == dataset.id, DatasetVersion.version == dataset.active_version)
        .first()
        if dataset.active_version
        else None
    )
    parent_manifest = ArtifactManifest.from_dict(parent_row.manifest) if parent_row is not None else None
    manifest = publish_staged_version(
        storage,
        dataset_id=dataset.id,
        user_id=dataset.user_id,
        version=next_ver,
        staging_prefix=dataset.staging_prefix,
    )
    if manifest.file_count == 0:
        raise HTTPException(status_code=422, detail="Upload files before sealing the dataset")
    diff_summary = manifest.diff(parent_manifest)
    ver_row = DatasetVersion(
        dataset_id=dataset.id,
        version=next_ver,
        parent_version_id=parent_row.id if parent_row else None,
        published_prefix=manifest.prefix,
        manifest=manifest.to_dict(),
        manifest_sha256=manifest.manifest_sha256,
        file_count=manifest.file_count,
        size_bytes=manifest.size_bytes,
        diff_summary=diff_summary,
    )
    db.add(ver_row)
    db.flush()
    dataset.seal(
        manifest.file_count,
        manifest.size_bytes,
        published_prefix=manifest.prefix,
        version=next_ver,
        manifest_sha256=manifest.manifest_sha256,
    )
    return ver_row


@router.post("/datasets/{dataset_id}/seal", response_model=DatasetResponseSchema)
def seal_dataset(
    dataset_id: int,
    principal: Principal = Depends(require_principal("datasets:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Publish staged files into an immutable DatasetVersion namespace with SHA-256 manifest (D01)."""
    dataset = load_editable(db, principal, DATASETS, dataset_id)
    if dataset.sealed:
        raise HTTPException(status_code=409, detail="The dataset is already sealed")
    _publish_dataset_version(db, storage, dataset)
    db.commit()
    db.refresh(dataset)
    return _dataset(dataset, principal, storage, db)


@router.post("/datasets/{dataset_id}/staging-upload", response_model=UploadPolicy)
def create_dataset_staging_upload(
    dataset_id: int,
    principal: Principal = Depends(require_principal("datasets:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Issue a staging-only upload policy to prepare files for a future DatasetVersion (D01).

    The policy is strictly restricted to ``dataset.staging_prefix``, which is disjoint from every
    published ``DatasetVersion`` prefix, so already-published versions remain immutable.
    """
    dataset = load_editable(db, principal, DATASETS, dataset_id)
    return UploadPolicy(**storage.presign_post(dataset.staging_prefix))


@router.post("/datasets/{dataset_id}/versions")
def publish_new_dataset_version(
    dataset_id: int,
    principal: Principal = Depends(require_principal("datasets:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Publish a new immutable version from staged files, computing lineage diff against the previous version (D01)."""
    from xgpu.catalog.schemas import DatasetVersionResponseSchema

    dataset = load_editable(db, principal, DATASETS, dataset_id)
    ver_row = _publish_dataset_version(db, storage, dataset)
    db.commit()
    db.refresh(ver_row)
    return DatasetVersionResponseSchema.model_validate(ver_row)


@router.get("/datasets/{dataset_id}/versions")
def list_dataset_versions(
    dataset_id: int,
    principal: Principal = Depends(require_principal("datasets:read")),
    db: Session = Depends(get_db),
):
    from xgpu.catalog.models import DatasetVersion
    from xgpu.catalog.schemas import DatasetVersionResponseSchema

    dataset = load_readable(db, principal, DATASETS, dataset_id)
    rows = (
        db.query(DatasetVersion)
        .filter(DatasetVersion.dataset_id == dataset.id)
        .order_by(DatasetVersion.version.desc())
        .all()
    )
    return [DatasetVersionResponseSchema.model_validate(r) for r in rows]


@router.get("/datasets/{dataset_id}/versions/{version}/verify")
def verify_dataset_version(
    dataset_id: int,
    version: int,
    principal: Principal = Depends(require_principal("datasets:read")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    """Verify every file in a published DatasetVersion still matches its recorded SHA-256 hash (D01)."""
    from xgpu.catalog.models import DatasetVersion
    from xgpu.catalog.versioning import ArtifactManifest

    dataset = load_readable(db, principal, DATASETS, dataset_id)
    ver_row = (
        db.query(DatasetVersion)
        .filter(DatasetVersion.dataset_id == dataset.id, DatasetVersion.version == version)
        .first()
    )
    if ver_row is None:
        raise HTTPException(status_code=404, detail="Dataset version not found")
    manifest = ArtifactManifest.from_dict(ver_row.manifest)
    mismatches = manifest.verify(storage)
    return {
        "dataset_id": dataset.id,
        "version": version,
        "manifest_sha256": ver_row.manifest_sha256,
        "valid": len(mismatches) == 0,
        "mismatches": mismatches,
    }


@router.put("/datasets/{dataset_id}", response_model=DatasetResponseSchema)
def update_dataset(
    dataset_id: int,
    data: DatasetUpdateSchema,
    principal: Principal = Depends(require_principal("datasets:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    dataset = load_editable(db, principal, DATASETS, dataset_id)
    for field, value in data.model_dump(exclude_unset=True).items():
        if value is not None or field == "description":
            setattr(dataset, field, value)
    db.commit()
    return _dataset(dataset, principal, storage, db)


@router.delete("/datasets/{dataset_id}", response_model=DatasetResponseSchema)
def delete_dataset(
    dataset_id: int,
    principal: Principal = Depends(require_principal("datasets:write")),
    db: Session = Depends(get_db),
    storage: Storage = Depends(get_storage),
):
    from xgpu.catalog.versioning import published_root_prefix

    dataset = load_removable(db, principal, DATASETS, dataset_id)
    in_use = _active_jobs_using_dataset(db, dataset.id)
    if in_use:
        raise HTTPException(
            status_code=409,
            detail=f"Dataset is in use by active job(s): {', '.join(in_use[:5])}",
        )
    response = DatasetResponseSchema.model_validate(dataset)
    staging = dataset.staging_prefix
    pub_root = published_root_prefix(dataset.user_id, dataset.id)
    db.delete(dataset)
    db.commit()
    storage.delete_prefix(staging)
    storage.delete_prefix(pub_root)
    return response
