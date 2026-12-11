"""Authentication dependencies & central Principal resolution (G03).

One scheme for everybody: ``Authorization: Bearer <token>``.
- interactive user sessions resolve against ``tokens`` (full human scopes ``*``),
- scoped Personal Access Tokens (PATs) and ServiceAccount tokens resolve against
  ``access_tokens`` (hash-at-rest, TTL, immediate revocation, ``last_used_at``),
- agent endpoints (``/agent/v1/*``) resolve against ``servers.token_hash``.

Using one ``Principal`` context avoids scattering credential-type special cases across endpoints.
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from xgpu.auth.principal import Principal
from xgpu.auth.tokens import hash_token
from xgpu.compute.models import Server
from xgpu.db import get_db
from xgpu.identity.models import User
from xgpu.identity.service import verify_token
from xgpu.tenancy.models import PrincipalKind
from xgpu.tenancy.service import verify_access_token

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/token")

_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}


def resolve_principal(token: str | None, db: Session) -> Principal | None:
    """Resolve any user session token, PAT, or ServiceAccount token into a Principal."""
    if not token:
        return None
    user = verify_token(token, db)
    if user is not None:
        if not user.is_active or user.is_banned:
            return None
        return Principal(
            kind=PrincipalKind.USER,
            actor_id=f"user:{user.id}",
            scopes=frozenset({"*"}),
            user=user,
        )
    return verify_access_token(token, db)


def get_current_principal(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> Principal:
    principal = resolve_principal(token, db)
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token", headers=_UNAUTHORIZED)
    return principal


def require_principal(*required_scopes: str) -> Callable[..., Principal]:
    """Dependency factory requiring an authenticated Principal with all ``required_scopes``."""

    def _dependency(principal: Principal = Depends(get_current_principal)) -> Principal:
        for scope in required_scopes:
            principal.require_scope(scope)
        return principal

    return _dependency


def principal_user(principal: Principal) -> User:
    """The user that owns what a principal creates (the human, or a service account's backing user)."""
    if principal.user is None:
        raise HTTPException(status_code=403, detail="Service account has no backing user owner")
    return principal.user


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    user = verify_token(token, db)
    if user is not None:
        return user
    principal = verify_access_token(token, db)
    if principal is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token", headers=_UNAUTHORIZED)
    if principal.is_service_account:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Service accounts cannot access human-only endpoints")
    # Narrow PATs must not silently bypass scope checks on legacy user endpoints
    raise HTTPException(
        status.HTTP_403_FORBIDDEN,
        "Scoped access tokens require a scope-aware endpoint or full interactive session",
    )


def get_current_active_user(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    if current_user.is_banned:
        raise HTTPException(status_code=400, detail="User is banned")
    return current_user


def get_current_admin_user(principal: Principal = Depends(get_current_principal)) -> User:
    """Only human admins (or an admin PAT explicitly granted ``admin:users``) may manage users."""
    if not principal.is_admin or principal.user is None:
        raise HTTPException(status_code=403, detail="Not enough permissions")
    if not principal.user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    if principal.user.is_banned:
        raise HTTPException(status_code=400, detail="User is banned")
    return principal.user


def verify_server_token(token: str | None, db: Session) -> Server | None:
    if not token:
        return None
    return db.query(Server).filter(Server.token_hash == hash_token(token)).first()


def get_current_server(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> Server:
    server = verify_server_token(token, db)
    if not server:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid server token", headers=_UNAUTHORIZED)
    return server
