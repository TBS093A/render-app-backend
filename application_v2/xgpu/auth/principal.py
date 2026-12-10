"""Unified Principal context for humans, scoped PATs and ServiceAccounts (G03).

Replaces ad-hoc per-endpoint exceptions with one immutable identity/capability object checked by
central auth/authz guards across HTTP, WebSocket and transfer-refresh flows.
"""

from __future__ import annotations

from dataclasses import dataclass

from fastapi import HTTPException

from xgpu.identity.models import User
from xgpu.tenancy.models import PrincipalKind


@dataclass(frozen=True)
class Principal:
    """Resolved authenticated caller (interactive user, scoped PAT, or project ServiceAccount)."""

    kind: PrincipalKind
    actor_id: str  # e.g. "user:1", "pat:7", "sa:3"
    scopes: frozenset[str]
    user: User | None = None
    service_account_id: int | None = None
    token_id: int | None = None
    project_id: int | None = None  # when set, caller is strictly pinned to this single project

    @property
    def is_human_session(self) -> bool:
        return self.kind == PrincipalKind.USER

    @property
    def is_service_account(self) -> bool:
        return self.kind == PrincipalKind.SERVICE_ACCOUNT

    @property
    def is_admin(self) -> bool:
        """Service accounts are NEVER global admins; PATs only act as admin if granted admin:users."""
        if self.kind == PrincipalKind.SERVICE_ACCOUNT:
            return False
        if self.user is None or not self.user.is_admin:
            return False
        return self.kind == PrincipalKind.USER or self.has_scope("admin:users")

    @property
    def user_id(self) -> int | None:
        return self.user.id if self.user is not None else None

    def has_scope(self, scope: str) -> bool:
        if "*" in self.scopes:
            return True
        if scope in self.scopes:
            return True
        namespace, _, _action = scope.partition(":")
        return f"{namespace}:*" in self.scopes

    def require_scope(self, scope: str) -> None:
        if not self.has_scope(scope):
            raise HTTPException(
                status_code=403,
                detail=f"Credential lacks required scope '{scope}'",
            )

    def require_project_scope(self, target_project_id: int | None) -> None:
        """Enforce that a project-pinned token/SA cannot touch resources outside its project."""
        if self.project_id is None:
            return
        if target_project_id != self.project_id:
            raise HTTPException(
                status_code=403,
                detail="Credential is scoped to a different project",
            )
