"""Resource-Measured Project Quotas & Atomic Gang Reservation (Stage F1: S02).

Design invariants (per S02):
- Quotas are measured in concrete compute resources (``max_gpus``, ``max_cpu_cores``, ``max_ram_mb``,
  ``max_concurrent_jobs``, ``max_gpu_hours``) per Project, strictly separated from monetary credits
  and from guaranteed resource minimums (``guaranteed_min_gpus``), and NOT bolted onto ``max_guest_tasks``.
- Reservation is atomic inside a row-locked transaction (``SELECT ... FOR UPDATE`` on the project's
  ``ProjectResourceQuota`` row), guaranteeing that concurrent submits NEVER exceed quota and that
  multi-task gangs atomically reserve the sum of all gang member resources.
- Lowering a project's quota limit follows an explicit ``LimitReductionPolicy``:
  ``ALLOW_EXISTING_BLOCK_NEW`` (existing jobs continue, new submits blocked until under limit) or
  ``PREEMPT_EXCESS`` (flags newest excess active reservations for preemption).
- REST API ``GET/PUT /projects/{project_id}/quotas`` exposes ``used``, ``reserved``, ``limit``,
  and ``available`` per resource dimension.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import Boolean, Column, DateTime, Enum, Float, ForeignKey, Integer, String, func
from sqlalchemy.orm import Session

from xgpu.auth.deps import get_current_principal
from xgpu.auth.principal import Principal
from xgpu.db import Base, get_db
from xgpu.tenancy.models import Project
from xgpu.tenancy.service import can_manage_project, require_project_access

router = APIRouter(tags=["quotas"])


class LimitReductionPolicy(str, enum.Enum):
    ALLOW_EXISTING_BLOCK_NEW = "ALLOW_EXISTING_BLOCK_NEW"
    PREEMPT_EXCESS = "PREEMPT_EXCESS"


class ProjectResourceQuota(Base):
    """Per-project resource quota limits separated from billing credits and guaranteed minimums (S02)."""

    __tablename__ = "project_resource_quotas"

    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), primary_key=True)
    max_gpus = Column(Integer, nullable=False, default=8)
    max_cpu_cores = Column(Float, nullable=False, default=64.0)
    max_ram_mb = Column(Integer, nullable=False, default=262144)
    max_concurrent_jobs = Column(Integer, nullable=False, default=16)
    max_gpu_hours = Column(Float, nullable=False, default=1000.0)
    used_gpu_hours = Column(Float, nullable=False, default=0.0)
    guaranteed_min_gpus = Column(Integer, nullable=False, default=0)
    limit_reduction_policy = Column(
        Enum(LimitReductionPolicy, name="limit_reduction_policy"),
        nullable=False,
        default=LimitReductionPolicy.ALLOW_EXISTING_BLOCK_NEW,
    )
    updated_at = Column(DateTime, nullable=False, default=datetime.utcnow)


class ProjectQuotaReservation(Base):
    """Active resource reservation held by a submitted/running job (gang = sum of tasks) (S02)."""

    __tablename__ = "project_quota_reservations"

    id = Column(Integer, primary_key=True, autoincrement=True)
    project_id = Column(Integer, ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    job_id = Column(String(64), nullable=False, unique=True, index=True)
    gpus = Column(Integer, nullable=False, default=0)
    cpu_cores = Column(Float, nullable=False, default=0.0)
    ram_mb = Column(Integer, nullable=False, default=0)
    is_running = Column(Boolean, nullable=False, default=False)
    active = Column(Boolean, nullable=False, default=True, index=True)
    created_at = Column(DateTime, nullable=False, default=datetime.utcnow)
    released_at = Column(DateTime, nullable=True)


class QuotaExceededError(RuntimeError):
    """Raised when an atomic resource reservation would exceed the project's quota."""

    def __init__(self, message: str, *, resource: str) -> None:
        super().__init__(message)
        self.status_code = 429
        self.resource = resource


@dataclass(frozen=True)
class QuotaDemand:
    """Resource demand for a job; for a gang of N tasks, supply per-task * N (gang sum)."""

    gpus: int
    cpu_cores: float
    ram_mb: int
    estimated_gpu_hours: float = 0.0

    @classmethod
    def for_gang(
        cls,
        *,
        gang_size: int,
        gpus_per_task: int,
        cpu_per_task: float,
        ram_mb_per_task: int,
        estimated_hours: float = 0.0,
    ) -> QuotaDemand:
        size = max(1, int(gang_size))
        total_gpus = max(0, int(gpus_per_task)) * size
        return cls(
            gpus=total_gpus,
            cpu_cores=max(0.0, float(cpu_per_task)) * size,
            ram_mb=max(0, int(ram_mb_per_task)) * size,
            estimated_gpu_hours=total_gpus * max(0.0, float(estimated_hours)),
        )


def _get_or_create_quota_locked(db: Session, project_id: int) -> ProjectResourceQuota:
    quota = (
        db.query(ProjectResourceQuota)
        .filter(ProjectResourceQuota.project_id == project_id)
        .with_for_update()
        .first()
    )
    if quota is None:
        quota = ProjectResourceQuota(project_id=project_id, updated_at=datetime.utcnow())
        db.add(quota)
        db.flush()
        quota = (
            db.query(ProjectResourceQuota)
            .filter(ProjectResourceQuota.project_id == project_id)
            .with_for_update()
            .one()
        )
    return quota


def _aggregate_reservations(db: Session, project_id: int) -> dict[str, dict[str, float | int]]:
    rows = (
        db.query(
            ProjectQuotaReservation.is_running,
            func.count(ProjectQuotaReservation.id),
            func.coalesce(func.sum(ProjectQuotaReservation.gpus), 0),
            func.coalesce(func.sum(ProjectQuotaReservation.cpu_cores), 0.0),
            func.coalesce(func.sum(ProjectQuotaReservation.ram_mb), 0),
        )
        .filter(
            ProjectQuotaReservation.project_id == project_id,
            ProjectQuotaReservation.active.is_(True),
        )
        .group_by(ProjectQuotaReservation.is_running)
        .all()
    )
    used = {"jobs": 0, "gpus": 0, "cpu_cores": 0.0, "ram_mb": 0}
    reserved = {"jobs": 0, "gpus": 0, "cpu_cores": 0.0, "ram_mb": 0}
    for is_running, cnt, gpus, cpu, ram in rows:
        target = used if is_running else reserved
        target["jobs"] += int(cnt)
        target["gpus"] += int(gpus)
        target["cpu_cores"] += float(cpu)
        target["ram_mb"] += int(ram)
    return {"used": used, "reserved": reserved}


def reserve_project_quota(
    db: Session,
    *,
    project_id: int,
    job_id: str,
    demand: QuotaDemand,
    is_running: bool = False,
) -> ProjectQuotaReservation:
    """Atomically validate and reserve project quota under row lock (S02)."""
    quota = _get_or_create_quota_locked(db, project_id)
    existing = (
        db.query(ProjectQuotaReservation)
        .filter(ProjectQuotaReservation.job_id == job_id, ProjectQuotaReservation.active.is_(True))
        .first()
    )
    if existing is not None:
        return existing

    agg = _aggregate_reservations(db, project_id)
    total_jobs = int(agg["used"]["jobs"]) + int(agg["reserved"]["jobs"])
    total_gpus = int(agg["used"]["gpus"]) + int(agg["reserved"]["gpus"])
    total_cpu = float(agg["used"]["cpu_cores"]) + float(agg["reserved"]["cpu_cores"])
    total_ram = int(agg["used"]["ram_mb"]) + int(agg["reserved"]["ram_mb"])

    if total_jobs + 1 > quota.max_concurrent_jobs:
        raise QuotaExceededError(
            f"Project {project_id} concurrent jobs quota exceeded ({total_jobs + 1} > {quota.max_concurrent_jobs})",
            resource="concurrent_jobs",
        )
    if total_gpus + demand.gpus > quota.max_gpus:
        raise QuotaExceededError(
            f"Project {project_id} GPU quota exceeded ({total_gpus + demand.gpus} > {quota.max_gpus})",
            resource="gpus",
        )
    if total_cpu + demand.cpu_cores > quota.max_cpu_cores:
        raise QuotaExceededError(
            f"Project {project_id} CPU quota exceeded ({total_cpu + demand.cpu_cores:.1f} > {quota.max_cpu_cores:.1f})",
            resource="cpu_cores",
        )
    if total_ram + demand.ram_mb > quota.max_ram_mb:
        raise QuotaExceededError(
            f"Project {project_id} RAM quota exceeded ({total_ram + demand.ram_mb} > {quota.max_ram_mb} MiB)",
            resource="ram_mb",
        )
    if quota.used_gpu_hours + demand.estimated_gpu_hours > quota.max_gpu_hours:
        raise QuotaExceededError(
            f"Project {project_id} GPU-hours quota exceeded "
            f"({quota.used_gpu_hours + demand.estimated_gpu_hours:.2f} > {quota.max_gpu_hours:.2f})",
            resource="gpu_hours",
        )

    res = ProjectQuotaReservation(
        project_id=project_id,
        job_id=job_id,
        gpus=demand.gpus,
        cpu_cores=demand.cpu_cores,
        ram_mb=demand.ram_mb,
        is_running=is_running,
        active=True,
        created_at=datetime.utcnow(),
    )
    db.add(res)
    db.flush()
    return res


def mark_reservation_running(db: Session, job_id: str) -> None:
    res = (
        db.query(ProjectQuotaReservation)
        .filter(ProjectQuotaReservation.job_id == job_id, ProjectQuotaReservation.active.is_(True))
        .first()
    )
    if res is not None:
        res.is_running = True


def release_project_quota(db: Session, *, job_id: str, gpu_hours_consumed: float = 0.0) -> None:
    res = (
        db.query(ProjectQuotaReservation)
        .filter(ProjectQuotaReservation.job_id == job_id, ProjectQuotaReservation.active.is_(True))
        .with_for_update()
        .first()
    )
    if res is None:
        return
    quota = _get_or_create_quota_locked(db, res.project_id)
    res.active = False
    res.released_at = datetime.utcnow()
    if gpu_hours_consumed > 0:
        quota.used_gpu_hours = float(quota.used_gpu_hours) + float(gpu_hours_consumed)
    db.flush()


def update_project_quota(
    db: Session,
    *,
    project_id: int,
    max_gpus: int | None = None,
    max_cpu_cores: float | None = None,
    max_ram_mb: int | None = None,
    max_concurrent_jobs: int | None = None,
    max_gpu_hours: float | None = None,
    guaranteed_min_gpus: int | None = None,
    limit_reduction_policy: LimitReductionPolicy | None = None,
) -> tuple[ProjectResourceQuota, list[str]]:
    """Update quota limits and apply explicit LimitReductionPolicy to existing active jobs (S02)."""
    quota = _get_or_create_quota_locked(db, project_id)
    if max_gpus is not None:
        quota.max_gpus = max_gpus
    if max_cpu_cores is not None:
        quota.max_cpu_cores = max_cpu_cores
    if max_ram_mb is not None:
        quota.max_ram_mb = max_ram_mb
    if max_concurrent_jobs is not None:
        quota.max_concurrent_jobs = max_concurrent_jobs
    if max_gpu_hours is not None:
        quota.max_gpu_hours = max_gpu_hours
    if guaranteed_min_gpus is not None:
        if guaranteed_min_gpus > quota.max_gpus:
            raise ValueError("guaranteed_min_gpus cannot exceed max_gpus")
        quota.guaranteed_min_gpus = guaranteed_min_gpus
    if limit_reduction_policy is not None:
        quota.limit_reduction_policy = limit_reduction_policy
    quota.updated_at = datetime.utcnow()
    db.flush()

    preempt_candidates: list[str] = []
    if quota.limit_reduction_policy == LimitReductionPolicy.PREEMPT_EXCESS:
        active_rows = (
            db.query(ProjectQuotaReservation)
            .filter(
                ProjectQuotaReservation.project_id == project_id,
                ProjectQuotaReservation.active.is_(True),
            )
            .order_by(ProjectQuotaReservation.created_at.desc(), ProjectQuotaReservation.id.desc())
            .all()
        )
        total_gpus = sum(r.gpus for r in active_rows)
        total_jobs = len(active_rows)
        for row in active_rows:
            if total_gpus <= quota.max_gpus and total_jobs <= quota.max_concurrent_jobs:
                break
            preempt_candidates.append(row.job_id)
            total_gpus -= row.gpus
            total_jobs -= 1
    return quota, preempt_candidates


def quota_summary(db: Session, project_id: int) -> dict[str, Any]:
    quota = db.get(ProjectResourceQuota, project_id)
    if quota is None:
        quota = ProjectResourceQuota(
            project_id=project_id,
            max_gpus=8,
            max_cpu_cores=64.0,
            max_ram_mb=262144,
            max_concurrent_jobs=16,
            max_gpu_hours=1000.0,
            used_gpu_hours=0.0,
            guaranteed_min_gpus=0,
            limit_reduction_policy=LimitReductionPolicy.ALLOW_EXISTING_BLOCK_NEW,
        )
    agg = _aggregate_reservations(db, project_id)
    used = agg["used"]
    reserved = agg["reserved"]
    committed_gpus = int(used["gpus"]) + int(reserved["gpus"])
    committed_cpu = float(used["cpu_cores"]) + float(reserved["cpu_cores"])
    committed_ram = int(used["ram_mb"]) + int(reserved["ram_mb"])
    committed_jobs = int(used["jobs"]) + int(reserved["jobs"])
    return {
        "project_id": project_id,
        "limit": {
            "gpus": quota.max_gpus,
            "cpu_cores": quota.max_cpu_cores,
            "ram_mb": quota.max_ram_mb,
            "concurrent_jobs": quota.max_concurrent_jobs,
            "gpu_hours": quota.max_gpu_hours,
        },
        "guaranteed_min_gpus": quota.guaranteed_min_gpus,
        "limit_reduction_policy": quota.limit_reduction_policy.value,
        "used": {
            "gpus": used["gpus"],
            "cpu_cores": used["cpu_cores"],
            "ram_mb": used["ram_mb"],
            "concurrent_jobs": used["jobs"],
            "gpu_hours": round(float(quota.used_gpu_hours), 4),
        },
        "reserved": {
            "gpus": reserved["gpus"],
            "cpu_cores": reserved["cpu_cores"],
            "ram_mb": reserved["ram_mb"],
            "concurrent_jobs": reserved["jobs"],
        },
        "available": {
            "gpus": max(0, quota.max_gpus - committed_gpus),
            "cpu_cores": max(0.0, quota.max_cpu_cores - committed_cpu),
            "ram_mb": max(0, quota.max_ram_mb - committed_ram),
            "concurrent_jobs": max(0, quota.max_concurrent_jobs - committed_jobs),
            "gpu_hours": max(0.0, round(float(quota.max_gpu_hours - quota.used_gpu_hours), 4)),
        },
    }


class ProjectQuotaUpdateSchema(BaseModel):
    max_gpus: int | None = Field(default=None, ge=0, le=10000)
    max_cpu_cores: float | None = Field(default=None, ge=0.0, le=1_000_000.0)
    max_ram_mb: int | None = Field(default=None, ge=0)
    max_concurrent_jobs: int | None = Field(default=None, ge=0, le=100000)
    max_gpu_hours: float | None = Field(default=None, ge=0.0)
    guaranteed_min_gpus: int | None = Field(default=None, ge=0, le=10000)
    limit_reduction_policy: LimitReductionPolicy | None = None


@router.get("/projects/{project_id}/quotas")
def get_project_quotas(
    project_id: int,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    require_project_access(db, principal, project_id, write=False)
    return quota_summary(db, project_id)


@router.put("/projects/{project_id}/quotas")
def put_project_quotas(
    project_id: int,
    body: ProjectQuotaUpdateSchema,
    principal: Principal = Depends(get_current_principal),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    if db.get(Project, project_id) is None:
        raise HTTPException(status_code=404, detail="Project not found")
    if not can_manage_project(db, principal, project_id):
        raise HTTPException(status_code=403, detail="Project admin permission required")
    try:
        _quota, preempt_jobs = update_project_quota(
            db,
            project_id=project_id,
            max_gpus=body.max_gpus,
            max_cpu_cores=body.max_cpu_cores,
            max_ram_mb=body.max_ram_mb,
            max_concurrent_jobs=body.max_concurrent_jobs,
            max_gpu_hours=body.max_gpu_hours,
            guaranteed_min_gpus=body.guaranteed_min_gpus,
            limit_reduction_policy=body.limit_reduction_policy,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    db.commit()
    summary = quota_summary(db, project_id)
    summary["preempt_excess_job_ids"] = preempt_jobs
    return summary
