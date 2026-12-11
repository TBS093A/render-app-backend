"""Tenancy & scoped credential domain operations (G01 + G03)."""

from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy.orm import Session

from xgpu.auth.principal import Principal
from xgpu.auth.tokens import hash_token, new_secret
from xgpu.identity.models import User
from xgpu.tenancy.models import (
    AccessToken,
    PrincipalKind,
    Project,
    ProjectMember,
    ProjectRole,
    ServiceAccount,
    validate_scopes,
)


def project_member(db: Session, project_id: int, user_id: int) -> ProjectMember | None:
    return (
        db.query(ProjectMember)
        .filter(ProjectMember.project_id == project_id, ProjectMember.user_id == user_id)
        .first()
    )


def readable_project_ids(db: Session, user: User) -> set[int]:
    """Project IDs where ``user`` holds any active membership."""
    if user.is_admin:
        return {row[0] for row in db.query(Project.id).all()}
    return {row[0] for row in db.query(ProjectMember.project_id).filter(ProjectMember.user_id == user.id).all()}


def can_read_project(db: Session, principal: Principal, project_id: int) -> bool:
    if principal.project_id is not None and principal.project_id != project_id:
        return False
    if principal.is_service_account:
        return principal.project_id == project_id
    if principal.is_admin:
        return True
    if principal.user is None:
        return False
    return project_member(db, project_id, principal.user.id) is not None


def can_write_project(db: Session, principal: Principal, project_id: int) -> bool:
    if principal.project_id is not None and principal.project_id != project_id:
        return False
    if principal.is_service_account:
        return principal.project_id == project_id
    if principal.is_admin:
        return True
    if principal.user is None:
        return False
    member = project_member(db, project_id, principal.user.id)
    return member is not None and member.role.can_write


def can_manage_project(db: Session, principal: Principal, project_id: int) -> bool:
    if principal.project_id is not None and principal.project_id != project_id:
        return False
    if principal.is_service_account:
        return principal.project_id == project_id and principal.has_scope("projects:manage")
    if principal.is_admin:
        return True
    if principal.user is None:
        return False
    member = project_member(db, project_id, principal.user.id)
    return member is not None and member.role.can_manage


def require_project_access(
    db: Session,
    principal: Principal,
    project_id: int | None,
    *,
    write: bool = False,
) -> Project | None:
    """Validate project existence and principal's permission to read/write in ``project_id``."""
    if project_id is None:
        if principal.project_id is not None:
            raise HTTPException(
                status_code=403,
                detail="Project-scoped credential must specify its assigned project_id",
            )
        return None
    principal.require_project_scope(project_id)
    project = db.get(Project, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail="Project not found")
    allowed = can_write_project(db, principal, project_id) if write else can_read_project(db, principal, project_id)
    if not allowed:
        raise HTTPException(status_code=403, detail="Not enough permissions for this project")
    return project


def resolve_target_project(db: Session, principal: Principal, requested: int | None) -> int | None:
    """Project a new resource lands in: the requested one, else the credential's own project.

    Checks write access, so every create path (jobs, endpoints, pipelines, sweeps) applies the same
    tenant rule; ``None`` means a personal resource of a human user.
    """
    target = requested if requested is not None else principal.project_id
    require_project_access(db, principal, target, write=True)
    return target


def _installed_plugin_scopes(db: Session) -> frozenset[str]:
    from xgpu.plugins.models import PluginInstallation

    scopes: set[str] = set()
    for (manifest,) in db.query(PluginInstallation.manifest).all():
        if isinstance(manifest, dict):
            for s in manifest.get("scopes") or ():
                if isinstance(s, str):
                    scopes.add(s)
    return frozenset(scopes)


def issue_access_token(
    db: Session,
    *,
    name: str,
    principal_kind: PrincipalKind,
    scopes: list[str],
    user_id: int | None = None,
    service_account_id: int | None = None,
    project_id: int | None = None,
    ttl_seconds: int | None = None,
    now: datetime | None = None,
) -> tuple[AccessToken, str]:
    """Mint a new scoped PAT or ServiceAccount token (secret returned once, only hash persisted)."""
    now = now or datetime.utcnow()
    normalized_scopes = validate_scopes(scopes, extra_scopes=_installed_plugin_scopes(db))
    prefix = "xgpu_sa_" if principal_kind == PrincipalKind.SERVICE_ACCOUNT else "xgpu_pat_"
    raw_secret = f"{prefix}{new_secret()}"
    expires_at = now + timedelta(seconds=ttl_seconds) if ttl_seconds is not None else None
    record = AccessToken(
        name=name,
        token_prefix=raw_secret[:14],
        token_hash=hash_token(raw_secret),
        principal_kind=principal_kind,
        user_id=user_id,
        service_account_id=service_account_id,
        project_id=project_id,
        scopes=normalized_scopes,
        expires_at=expires_at,
        created_at=now,
    )
    db.add(record)
    db.flush()
    return record, raw_secret


def verify_access_token(raw_token: str | None, db: Session, now: datetime | None = None) -> Principal | None:
    """Verify a PAT or ServiceAccount bearer token; enforces revocation, TTL & active status immediately."""
    if not raw_token:
        return None
    now = now or datetime.utcnow()
    record = db.query(AccessToken).filter(AccessToken.token_hash == hash_token(raw_token)).first()
    if record is None:
        return None
    if record.revoked_at is not None:
        return None
    if record.expires_at is not None and record.expires_at <= now:
        return None

    scopes = frozenset(record.scopes or [])
    if record.principal_kind == PrincipalKind.SERVICE_ACCOUNT:
        sa = db.get(ServiceAccount, record.service_account_id) if record.service_account_id else None
        if sa is None or not sa.is_active or sa.revoked_at is not None:
            return None
        backing_user = db.get(User, sa.created_by_user_id) if sa.created_by_user_id else None
        record.last_used_at = now
        db.commit()
        return Principal(
            kind=PrincipalKind.SERVICE_ACCOUNT,
            actor_id=f"sa:{sa.id}",
            scopes=scopes,
            user=backing_user,
            service_account_id=sa.id,
            token_id=record.id,
            project_id=sa.project_id,
        )

    user = db.get(User, record.user_id) if record.user_id else None
    if user is None or not user.is_active or user.is_banned:
        return None
    # If the PAT is project-scoped, verify live membership on every request (membership removal takes effect immediately!)
    if record.project_id is not None and not user.is_admin:
        if project_member(db, record.project_id, user.id) is None:
            return None
    record.last_used_at = now
    db.commit()
    return Principal(
        kind=PrincipalKind.PAT,
        actor_id=f"pat:{record.id}:user:{user.id}",
        scopes=scopes,
        user=user,
        token_id=record.id,
        project_id=record.project_id,
    )


def revoke_access_token(db: Session, record: AccessToken, now: datetime | None = None) -> None:
    record.revoked_at = now or datetime.utcnow()


def revoke_user_project_tokens(db: Session, *, project_id: int, user_id: int, now: datetime | None = None) -> int:
    """Immediately revoke all project-scoped PATs of ``user_id`` on ``project_id`` (G01 membership removal)."""
    now = now or datetime.utcnow()
    return int(
        db.query(AccessToken)
        .filter(
            AccessToken.user_id == user_id,
            AccessToken.project_id == project_id,
            AccessToken.revoked_at.is_(None),
        )
        .update({"revoked_at": now}, synchronize_session=False)
    )
