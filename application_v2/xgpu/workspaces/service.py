"""Interactive GPU Workspaces: Jupyter, VS Code & SSH via Authenticated Proxy (Stage F1: X02).

Design invariants (per X02):
- Each ``WorkspaceSession`` binds an individual owner, project, persistent home volume (D04),
  and GPU allocation.
- Network exposure is strictly via an authenticated per-session proxy token — raw public
  unauthenticated port exposure is forbidden (``allow_public_port=True`` is rejected!).
- Idle timeout policy automatically stops inactive workspaces and reclaims GPUs while preserving
  the persistent home volume so reconnecting restores all user files cleanly.
"""

from __future__ import annotations

import enum
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any


class WorkspaceKind(str, enum.Enum):
    JUPYTER = "jupyter"
    VSCODE = "vscode"
    SSH = "ssh"


class WorkspaceState(str, enum.Enum):
    RUNNING = "RUNNING"
    STOPPED_IDLE = "STOPPED_IDLE"
    TERMINATED = "TERMINATED"


@dataclass
class WorkspaceSession:
    workspace_id: str
    project_id: int
    owner_user_id: int
    kind: WorkspaceKind
    gpu_count: int
    home_volume_id: str
    proxy_path: str
    proxy_auth_token: str
    idle_timeout_seconds: int = 1800
    state: WorkspaceState = WorkspaceState.RUNNING
    last_activity_at: datetime = field(default_factory=datetime.utcnow)
    gpu_allocated: bool = True


class WorkspaceSecurityError(PermissionError):
    """Raised when an unauthenticated or unauthorized workspace proxy access is attempted."""


class WorkspaceManager:
    """Manages interactive GPU workspaces with authenticated proxy, persistent home & idle shutdown (X02)."""

    def __init__(self) -> None:
        self._sessions: dict[str, WorkspaceSession] = {}
        self._volume_files: dict[str, dict[str, str]] = {}  # home_volume_id -> persisted files

    def launch_workspace(
        self,
        *,
        project_id: int,
        owner_user_id: int,
        kind: WorkspaceKind,
        gpu_count: int = 1,
        home_volume_id: str | None = None,
        idle_timeout_seconds: int = 1800,
        expose_public_port: bool = False,
        now: datetime | None = None,
    ) -> WorkspaceSession:
        if expose_public_port:
            raise WorkspaceSecurityError(
                "Direct public port exposure is forbidden for GPU workspaces; use authenticated proxy"
            )
        wid = f"ws-{uuid.uuid4().hex[:10]}"
        vol_id = home_volume_id or f"vol-home-{owner_user_id}-{project_id}"
        self._volume_files.setdefault(vol_id, {})
        sess = WorkspaceSession(
            workspace_id=wid,
            project_id=project_id,
            owner_user_id=owner_user_id,
            kind=kind,
            gpu_count=max(0, int(gpu_count)),
            home_volume_id=vol_id,
            proxy_path=f"/workspaces/{wid}/proxy",
            proxy_auth_token=f"ws_tok_{secrets.token_urlsafe(24)}",
            idle_timeout_seconds=max(60, int(idle_timeout_seconds)),
            state=WorkspaceState.RUNNING,
            last_activity_at=now or datetime.utcnow(),
            gpu_allocated=(gpu_count > 0),
        )
        self._sessions[wid] = sess
        return sess

    def access_via_proxy(
        self,
        *,
        workspace_id: str,
        actor_user_id: int,
        proxy_token: str,
        now: datetime | None = None,
    ) -> WorkspaceSession:
        sess = self._sessions[workspace_id]
        if sess.state != WorkspaceState.RUNNING:
            raise RuntimeError(f"Workspace {workspace_id!r} is not RUNNING (state={sess.state.value})")
        if actor_user_id != sess.owner_user_id:
            raise WorkspaceSecurityError("Workspace session is restricted to its individual owner")
        if not secrets.compare_digest(proxy_token, sess.proxy_auth_token):
            raise WorkspaceSecurityError("Invalid workspace proxy authentication token")
        sess.last_activity_at = now or datetime.utcnow()
        return sess

    def save_file(self, *, workspace_id: str, path: str, content: str) -> None:
        sess = self._sessions[workspace_id]
        self._volume_files[sess.home_volume_id][path] = content

    def read_file(self, *, workspace_id: str, path: str) -> str:
        sess = self._sessions[workspace_id]
        return self._volume_files[sess.home_volume_id][path]

    def reclaim_idle(self, now: datetime) -> list[str]:
        """Stop idle workspaces and release their GPUs while preserving persistent home volumes (X02)."""
        reclaimed: list[str] = []
        for sess in self._sessions.values():
            if sess.state != WorkspaceState.RUNNING:
                continue
            if (now - sess.last_activity_at) >= timedelta(seconds=sess.idle_timeout_seconds):
                sess.state = WorkspaceState.STOPPED_IDLE
                sess.gpu_allocated = False
                reclaimed.append(sess.workspace_id)
        return reclaimed

    def reconnect(self, *, workspace_id: str, owner_user_id: int, now: datetime | None = None) -> WorkspaceSession:
        """Re-attach to a stopped workspace, re-allocating GPU with all persistent files intact."""
        sess = self._sessions[workspace_id]
        if sess.owner_user_id != owner_user_id:
            raise WorkspaceSecurityError("Only the workspace owner may reconnect")
        if sess.state == WorkspaceState.TERMINATED:
            raise RuntimeError("Cannot reconnect to terminated workspace")
        sess.state = WorkspaceState.RUNNING
        sess.gpu_allocated = sess.gpu_count > 0
        sess.last_activity_at = now or datetime.utcnow()
        return sess
