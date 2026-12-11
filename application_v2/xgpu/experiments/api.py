"""REST API for Experiments, Runs, Structured Training Metrics, RunManifest Clone & Model Version Registry (Stage T1: M01-M04, D02)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from xgpu.audit.service import record_audit
from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
from xgpu.db import get_db
from xgpu.experiments.metrics_sink import MetricPoint, PostgresMetricSink
from xgpu.experiments.models import Experiment, ExperimentRun, ModelFamily, ModelStage, ModelVersion
from xgpu.experiments.reproducibility import ArtifactUnavailableError, RunManifest, build_clone_spec
from xgpu.tenancy.service import require_project_access

router = APIRouter(tags=["experiments"])
_metric_sink = PostgresMetricSink()


class ExperimentCreateIn(BaseModel):
    project_id: int
    name: str = Field(min_length=1, max_length=128)
    description: str | None = None
    tags: list[str] = Field(default_factory=list)


class RunCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    job_id: str | None = None
    tags: list[str] = Field(default_factory=list)
    notes: str | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    dataset_version_id: str | None = None
    base_model_version_id: str | None = None
    manifest: dict[str, Any] | None = None


class MetricPointIn(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    step: int = Field(ge=0)
    value: float
    rank: int = Field(default=0, ge=0)


class MetricBatchIn(BaseModel):
    points: list[MetricPointIn] = Field(min_length=1, max_length=20_000)


class ModelFamilyCreateIn(BaseModel):
    project_id: int
    name: str = Field(min_length=1, max_length=128)
    framework: str = Field(default="pytorch", max_length=64)
    license: str | None = Field(default=None, max_length=128)
    model_card: str | None = None


class ModelVersionCreateIn(BaseModel):
    artifact_uri: str = Field(min_length=1, max_length=512)
    artifact_digest: str = Field(min_length=10, max_length=128)
    io_signature: dict[str, Any] = Field(default_factory=dict)
    source_run_id: str | None = None
    base_version_id: str | None = None
    aliases: list[str] = Field(default_factory=list)


class ModelPromoteIn(BaseModel):
    stage: ModelStage
    alias: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=500)


# --- Experiments & Runs (M01, M02, M04) ---------------------------------------------------------


@router.post("/experiments/v1/experiments", status_code=201)
def create_experiment(
    data: ExperimentCreateIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    require_project_access(db, principal, data.project_id, write=True)
    exp = Experiment(
        project_id=data.project_id,
        user_id=principal.user_id,
        name=data.name,
        description=data.description,
        tags=list(dict.fromkeys(data.tags)),
    )
    db.add(exp)
    db.commit()
    db.refresh(exp)
    return {
        "id": exp.id,
        "project_id": exp.project_id,
        "name": exp.name,
        "description": exp.description,
        "tags": exp.tags,
        "created_at": exp.created_at.isoformat(),
    }


@router.post("/experiments/v1/experiments/{experiment_id}/runs", status_code=201)
def create_run(
    experiment_id: str,
    data: RunCreateIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    exp = db.get(Experiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="Experiment not found")
    require_project_access(db, principal, exp.project_id, write=True)

    manifest_dict = None
    if data.manifest is not None:
        try:
            manifest_dict = RunManifest.from_dict(data.manifest).to_dict()
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=422, detail=f"Invalid RunManifest: {exc}") from exc

    run = ExperimentRun(
        experiment_id=exp.id,
        project_id=exp.project_id,
        user_id=principal.user_id,
        job_id=data.job_id,
        name=data.name,
        tags=list(dict.fromkeys(data.tags)),
        notes=data.notes,
        params=dict(data.params),
        dataset_version_id=data.dataset_version_id,
        base_model_version_id=data.base_model_version_id,
        manifest=manifest_dict,
    )
    db.add(run)
    db.commit()
    db.refresh(run)
    return {
        "id": run.id,
        "experiment_id": run.experiment_id,
        "project_id": run.project_id,
        "job_id": run.job_id,
        "name": run.name,
        "status": run.status,
        "tags": run.tags,
        "params": run.params,
        "summary_metrics": run.summary_metrics,
        "dataset_version_id": run.dataset_version_id,
        "base_model_version_id": run.base_model_version_id,
        "manifest": run.manifest,
    }


@router.get("/experiments/v1/experiments/{experiment_id}/compare")
def compare_experiment_runs(
    experiment_id: str,
    tag: str | None = None,
    dataset_version_id: str | None = None,
    base_model_version_id: str | None = None,
    param_key: str | None = None,
    param_value: str | None = None,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    """Filter and compare logical Runs within an Experiment by tags, dataset, model & params (M01)."""
    exp = db.get(Experiment, experiment_id)
    if exp is None:
        raise HTTPException(status_code=404, detail="Experiment not found")
    require_project_access(db, principal, exp.project_id, write=False)

    q = db.query(ExperimentRun).filter(ExperimentRun.experiment_id == exp.id)
    if dataset_version_id is not None:
        q = q.filter(ExperimentRun.dataset_version_id == dataset_version_id)
    if base_model_version_id is not None:
        q = q.filter(ExperimentRun.base_model_version_id == base_model_version_id)
    runs = q.order_by(ExperimentRun.created_at.asc()).all()

    matched = []
    for r in runs:
        if tag is not None and tag not in (r.tags or []):
            continue
        if param_key is not None and str((r.params or {}).get(param_key)) != str(param_value):
            continue
        matched.append(
            {
                "id": r.id,
                "name": r.name,
                "status": r.status,
                "job_id": r.job_id,
                "tags": r.tags,
                "params": r.params,
                "summary_metrics": r.summary_metrics,
                "dataset_version_id": r.dataset_version_id,
                "base_model_version_id": r.base_model_version_id,
            }
        )
    return {"experiment_id": exp.id, "runs": matched}


@router.post("/experiments/v1/runs/{run_id}/metrics", status_code=201)
def ingest_run_metrics(
    run_id: str,
    data: MetricBatchIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    """Idempotent batched training metric ingestion keyed by (run_id, name, step, rank) (M02)."""
    run = db.get(ExperimentRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    require_project_access(db, principal, run.project_id, write=True)

    inserted = _metric_sink.ingest_batch(
        db,
        run_id=run.id,
        points=[MetricPoint(name=p.name, step=p.step, value=p.value, rank=p.rank) for p in data.points],
    )
    db.commit()
    return {"run_id": run.id, "received": len(data.points), "inserted": inserted}


@router.get("/experiments/v1/runs/{run_id}/metrics/{metric_name}")
def query_run_metric_series(
    run_id: str,
    metric_name: str,
    rank: int | None = None,
    max_points: int | None = 500,
    export_full: bool = False,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    """Read downsampled curve or export full training metric series per rank (M02)."""
    run = db.get(ExperimentRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    require_project_access(db, principal, run.project_id, write=False)
    return _metric_sink.query_series(
        db,
        run_id=run.id,
        name=metric_name,
        rank=rank,
        max_points=None if export_full else max_points,
    )


@router.get("/experiments/v1/runs/{run_id}/manifest")
def export_run_manifest(
    run_id: str,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    """Export the immutable RunManifest for reproducible re-execution / CLI export-manifest (M04 + X01)."""
    run = db.get(ExperimentRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    require_project_access(db, principal, run.project_id, write=False)
    if not run.manifest:
        raise HTTPException(status_code=404, detail="Run does not have a recorded RunManifest")
    return {
        "run_id": run.id,
        "experiment_id": run.experiment_id,
        "project_id": run.project_id,
        "manifest": run.manifest,
    }


@router.post("/experiments/v1/runs/{run_id}/clone")
def clone_run_reproducible(
    run_id: str,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    """Clone-and-rerun using exact pinned digests from RunManifest; errors if a pinned artifact was deleted (M04)."""
    run = db.get(ExperimentRun, run_id)
    if run is None:
        raise HTTPException(status_code=404, detail="Run not found")
    require_project_access(db, principal, run.project_id, write=True)
    if not run.manifest:
        raise HTTPException(status_code=422, detail="Run does not have an immutable RunManifest")

    manifest = RunManifest.from_dict(run.manifest)
    available_models = {
        row[0]
        for row in db.query(ModelVersion.id)
        .join(ModelFamily, ModelFamily.id == ModelVersion.family_id)
        .filter(ModelFamily.project_id == run.project_id)
        .all()
    }
    from xgpu.catalog.models import DatasetVersion

    available_datasets = {str(row[0]) for row in db.query(DatasetVersion.id).all()}
    try:
        clone_spec = build_clone_spec(
            manifest,
            available_model_versions=available_models,
            available_dataset_versions=available_datasets,
        )
    except ArtifactUnavailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    cloned = ExperimentRun(
        experiment_id=run.experiment_id,
        project_id=run.project_id,
        user_id=principal.user_id,
        name=f"{run.name}-clone",
        tags=list(run.tags or []),
        params=dict(manifest.params),
        dataset_version_id=run.dataset_version_id,
        base_model_version_id=run.base_model_version_id,
        manifest=manifest.to_dict(),
    )
    db.add(cloned)
    db.commit()
    db.refresh(cloned)
    return {"cloned_from_run_id": run.id, "run_id": cloned.id, "clone_spec": clone_spec}


# --- Immutable Model Version Registry & Lineage (D02) -------------------------------------------


@router.post("/models/v1/families", status_code=201)
def create_model_family(
    data: ModelFamilyCreateIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    require_project_access(db, principal, data.project_id, write=True)
    fam = ModelFamily(
        project_id=data.project_id,
        user_id=principal.user_id,
        name=data.name,
        framework=data.framework,
        license=data.license,
        model_card=data.model_card,
    )
    db.add(fam)
    db.commit()
    db.refresh(fam)
    return {
        "id": fam.id,
        "project_id": fam.project_id,
        "name": fam.name,
        "framework": fam.framework,
        "license": fam.license,
        "model_card": fam.model_card,
    }


@router.post("/models/v1/families/{family_id}/versions", status_code=201)
def register_model_version(
    family_id: str,
    data: ModelVersionCreateIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    """Register a new immutable ModelVersion (never overwrites prior weights, D02)."""
    fam = db.get(ModelFamily, family_id)
    if fam is None:
        raise HTTPException(status_code=404, detail="ModelFamily not found")
    require_project_access(db, principal, fam.project_id, write=True)

    prev = db.query(func.max(ModelVersion.version)).filter(ModelVersion.family_id == fam.id).scalar() or 0
    mv = ModelVersion(
        family_id=fam.id,
        version=prev + 1,
        artifact_uri=data.artifact_uri,
        artifact_digest=data.artifact_digest,
        io_signature=dict(data.io_signature),
        source_run_id=data.source_run_id,
        base_version_id=data.base_version_id,
        stage=ModelStage.STAGING,
        aliases=list(dict.fromkeys(data.aliases)),
        promotion_history=[],
    )
    db.add(mv)
    db.flush()
    record_audit(
        db,
        actor=(principal.kind.value, str(principal.actor_id)),
        action="model_version.created",
        resource_type="model_version",
        resource_id=mv.id,
        project_id=fam.project_id,
        after={"family_id": fam.id, "version": mv.version, "artifact_digest": mv.artifact_digest},
    )
    db.commit()
    db.refresh(mv)
    return {
        "id": mv.id,
        "family_id": mv.family_id,
        "version": mv.version,
        "artifact_uri": mv.artifact_uri,
        "artifact_digest": mv.artifact_digest,
        "source_run_id": mv.source_run_id,
        "base_version_id": mv.base_version_id,
        "stage": mv.stage.value,
        "aliases": mv.aliases,
    }


@router.post("/models/v1/versions/{version_id}/promote")
def promote_model_version(
    version_id: str,
    data: ModelPromoteIn,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    mv = db.get(ModelVersion, version_id)
    if mv is None:
        raise HTTPException(status_code=404, detail="ModelVersion not found")
    fam = db.get(ModelFamily, mv.family_id)
    assert fam is not None
    require_project_access(db, principal, fam.project_id, write=True)

    now = datetime.utcnow()
    prev_stage = mv.stage.value
    mv.stage = data.stage
    aliases = list(mv.aliases or [])
    if data.alias and data.alias not in aliases:
        aliases.append(data.alias)
    mv.aliases = aliases
    history = list(mv.promotion_history or [])
    history.append(
        {
            "from_stage": prev_stage,
            "to_stage": data.stage.value,
            "alias": data.alias,
            "note": data.note,
            "by": f"{principal.kind.value}:{principal.actor_id}",
            "at": now.isoformat(),
        }
    )
    mv.promotion_history = history
    db.commit()
    return {
        "id": mv.id,
        "version": mv.version,
        "stage": mv.stage.value,
        "aliases": mv.aliases,
        "promotion_history": mv.promotion_history,
    }


@router.get("/models/v1/versions/{version_id}/lineage")
def get_model_version_lineage(
    version_id: str,
    principal: Principal = Depends(require_principal()),
    db: Session = Depends(get_db),
):
    """Return full immutable lineage: dataset -> source_run -> base_version -> model_version (D02)."""
    mv = db.get(ModelVersion, version_id)
    if mv is None:
        raise HTTPException(status_code=404, detail="ModelVersion not found")
    fam = db.get(ModelFamily, mv.family_id)
    assert fam is not None
    require_project_access(db, principal, fam.project_id, write=False)

    run = db.get(ExperimentRun, mv.source_run_id) if mv.source_run_id else None
    base_mv = db.get(ModelVersion, mv.base_version_id) if mv.base_version_id else None
    return {
        "model_version": {
            "id": mv.id,
            "family_name": fam.name,
            "version": mv.version,
            "artifact_uri": mv.artifact_uri,
            "artifact_digest": mv.artifact_digest,
            "stage": mv.stage.value,
            "aliases": mv.aliases,
        },
        "source_run": (
            {
                "id": run.id,
                "experiment_id": run.experiment_id,
                "dataset_version_id": run.dataset_version_id,
                "params": run.params,
                "summary_metrics": run.summary_metrics,
            }
            if run is not None
            else None
        ),
        "base_model_version": (
            {"id": base_mv.id, "version": base_mv.version, "artifact_digest": base_mv.artifact_digest}
            if base_mv is not None
            else None
        ),
    }
