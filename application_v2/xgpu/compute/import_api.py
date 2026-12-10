"""Versioned Core Inventory Import API for external infra plugins such as xgpu-infra (INF01, ADR A05/A07).

Plugins NEVER write directly to Core PostgreSQL tables. Instead, ``xgpu-infra`` imports/syncs
discovered local VMs and bare-metal hosts through ``POST /compute/v1/import-host`` using external
provenance keys ``(external_plugin_id, external_uid)``:
- Idempotent upsert: re-syncing the same host updates freshness/hardware without creating duplicates.
- ``observe-only`` mode never installs an agent, never issues a new agent token on re-sync, and
  defaults to ``CORDONED`` unless explicitly promoted to ``execution`` or ``managed``.
- Offline never destroys the machine row.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from xgpu.audit.service import record_audit
from xgpu.auth.deps import require_principal
from xgpu.auth.principal import Principal
from xgpu.compute.lifecycle import NodeLifecycleState
from xgpu.compute.models import ComputePool, Server, ServerStatus, ServerType, WorkerType
from xgpu.compute.schemas import ServerResponseSchema
from xgpu.db import get_db
from xgpu.events.outbox import emit, server_topic
from xgpu.tenancy.service import require_project_access

router = APIRouter(prefix="/compute/v1", tags=["compute-import"])


class ExternalHostImportSchema(BaseModel):
    external_plugin_id: str = Field(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9-]{1,47}$")
    external_uid: str = Field(min_length=1, max_length=128)
    external_resource_version: str = Field(default="1", min_length=1, max_length=64)
    name: str = Field(min_length=1, max_length=200)
    site: str = Field(default="local-lab", min_length=1, max_length=128)
    region: str | None = Field(default=None, max_length=64)
    description: str = Field(default="Imported by xgpu-infra", max_length=500)
    management_mode: Literal["observe-only", "execution", "managed"] = "observe-only"
    server_type: ServerType = ServerType.AI
    worker_type: WorkerType | None = WorkerType.SLAVE
    project_id: int | None = None
    pool_id: int | None = None
    is_shared: bool = False
    tasks_limit: int = Field(default=1, ge=1, le=256)
    gpu: list[dict[str, Any]] | None = None
    cpu: dict[str, Any] | None = None
    ram: str = "0"
    labels: dict[str, str] | None = None
    capabilities: list[str] | None = None
    address: str | None = Field(default=None, max_length=255)
    online: bool | None = None
    observed_at: datetime | None = None


class ExternalHostImportResponse(BaseModel):
    created: bool
    server: ServerResponseSchema
    agent_token: str | None = None  # ONLY returned when creating a non-observe-only host


@router.post("/import-host", response_model=ExternalHostImportResponse)
def import_external_host(
    data: ExternalHostImportSchema,
    principal: Principal = Depends(require_principal("servers:write")),
    db: Session = Depends(get_db),
):
    """Idempotently import or refresh a VM / bare-metal host owned by an external infra plugin (INF01)."""
    now = datetime.utcnow()
    observed_at = data.observed_at or now
    target_project_id = data.project_id if data.project_id is not None else principal.project_id
    if target_project_id is not None:
        require_project_access(db, principal, target_project_id, write=True)

    if data.pool_id is not None and db.get(ComputePool, data.pool_id) is None:
        raise HTTPException(status_code=404, detail="Compute pool not found")

    existing = (
        db.query(Server)
        .filter(
            Server.external_plugin_id == data.external_plugin_id,
            Server.external_uid == data.external_uid,
        )
        .with_for_update()
        .first()
    )

    owner_user_id = principal.user_id
    if existing is None:
        # observe-only hosts stay CORDONED (visible for inventory/telemetry, never executing jobs)
        initial_lifecycle = (
            NodeLifecycleState.CORDONED
            if data.management_mode == "observe-only"
            else NodeLifecycleState.SCHEDULABLE
        )
        initial_status = ServerStatus.ONLINE if data.online else ServerStatus.OFFLINE
        server = Server(
            user_id=owner_user_id,
            project_id=target_project_id,
            name=data.name,
            description=data.description,
            type=data.server_type,
            worker_type=data.worker_type if data.server_type == ServerType.AI else None,
            status=initial_status,
            lifecycle_state=initial_lifecycle,
            lifecycle_reason=(
                "observe-only import (non-schedulable)" if data.management_mode == "observe-only" else None
            ),
            lifecycle_updated_at=now,
            is_shared=data.is_shared,
            tasks_limit=data.tasks_limit,
            site=data.site,
            region=data.region,
            pool_id=data.pool_id,
            gpu=data.gpu,
            cpu=data.cpu,
            ram=data.ram,
            labels=data.labels,
            capabilities=data.capabilities,
            address=data.address,
            external_plugin_id=data.external_plugin_id,
            external_uid=data.external_uid,
            external_resource_version=data.external_resource_version,
            management_mode=data.management_mode,
            last_observed_at=observed_at,
        )
        token = server.issue_token()
        db.add(server)
        db.flush()
        emit(
            db,
            server_topic(server.id),
            "server.imported",
            server_id=server.id,
            external_plugin_id=data.external_plugin_id,
            external_uid=data.external_uid,
            management_mode=data.management_mode,
        )
        record_audit(
            db,
            actor=(principal.kind.value, str(principal.actor_id)),
            action="server.imported",
            resource_type="server",
            resource_id=server.id,
            project_id=target_project_id,
            after={
                "external_plugin_id": data.external_plugin_id,
                "external_uid": data.external_uid,
                "management_mode": data.management_mode,
                "site": data.site,
            },
            now=now,
        )
        db.commit()
        db.refresh(server)
        return ExternalHostImportResponse(
            created=True,
            server=ServerResponseSchema.model_validate(server),
            agent_token=None if data.management_mode == "observe-only" else token,
        )

    # Idempotent update of existing imported machine (offline never destroys the row!)
    existing.name = data.name
    existing.site = data.site
    if data.region is not None:
        existing.region = data.region
    if data.pool_id is not None:
        existing.pool_id = data.pool_id
    if data.gpu is not None:
        existing.gpu = data.gpu
    if data.cpu is not None:
        existing.cpu = data.cpu
    if data.ram:
        existing.ram = data.ram
    if data.labels is not None:
        existing.labels = data.labels
    if data.capabilities is not None:
        existing.capabilities = data.capabilities
    if data.address is not None:
        existing.address = data.address
    if data.online is not None:
        existing.status = ServerStatus.ONLINE if data.online else ServerStatus.OFFLINE
    existing.external_resource_version = data.external_resource_version
    existing.management_mode = data.management_mode
    existing.last_observed_at = observed_at
    if data.management_mode == "observe-only" and existing.lifecycle_state == NodeLifecycleState.SCHEDULABLE:
        existing.lifecycle_state = NodeLifecycleState.CORDONED
        existing.lifecycle_reason = "observe-only import (non-schedulable)"
        existing.lifecycle_updated_at = now
    db.commit()
    db.refresh(existing)
    return ExternalHostImportResponse(
        created=False,
        server=ServerResponseSchema.model_validate(existing),
        agent_token=None,
    )
