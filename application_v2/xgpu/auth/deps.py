"""Authentication dependencies.

One scheme for everybody: ``Authorization: Bearer <token>``.
- user endpoints resolve the token against the ``tokens`` table (``get_current_*_user``),
- agent endpoints (``/agent/v1/*``) resolve it against ``servers.token_hash`` (``get_current_server``).

Tokens are stored only as hashes (``xgpu.auth.tokens``).

This replaces the path-list middleware of the previous monolith.
"""

from fastapi import Depends, HTTPException, status
from fastapi.security import OAuth2PasswordBearer
from sqlalchemy.orm import Session

from xgpu.auth.tokens import hash_token
from xgpu.compute.models import Server
from xgpu.db import get_db
from xgpu.identity.models import User
from xgpu.identity.service import verify_token

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/token")

_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}


def get_current_user(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> User:
    user = verify_token(token, db)
    if not user:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid or expired token", headers=_UNAUTHORIZED)
    return user


def get_current_active_user(current_user: User = Depends(get_current_user)) -> User:
    if not current_user.is_active:
        raise HTTPException(status_code=400, detail="Inactive user")
    if current_user.is_banned:
        raise HTTPException(status_code=400, detail="User is banned")
    return current_user


def get_current_admin_user(current_user: User = Depends(get_current_active_user)) -> User:
    if not current_user.is_admin:
        raise HTTPException(status_code=403, detail="Not enough permissions")
    return current_user


def verify_server_token(token: str | None, db: Session) -> Server | None:
    if not token:
        return None
    return db.query(Server).filter(Server.token_hash == hash_token(token)).first()


def get_current_server(token: str = Depends(oauth2_scheme), db: Session = Depends(get_db)) -> Server:
    server = verify_server_token(token, db)
    if not server:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid server token", headers=_UNAUTHORIZED)
    return server
