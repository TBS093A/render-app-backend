"""User token issuing / verification and super admin bootstrap (moved from main.py)."""

import logging
import secrets
from datetime import datetime, timedelta

from jose import jwt
from sqlalchemy.orm import Session

from xgpu.auth.tokens import hash_token
from xgpu.config import get_settings
from xgpu.identity.models import Token, User, UserRole, get_password_hash

logger = logging.getLogger(__name__)


def create_user_token(user: User, db: Session) -> str:
    settings = get_settings()
    expiration = datetime.utcnow() + timedelta(hours=settings.user_token_hours)
    token_data = {
        "sub": user.login,
        "id": user.id,
        "email": user.email,
        "role": user.role.value if user.role else None,
        "exp": expiration,
        # unique per login: two logins within the same second would otherwise produce the same
        # token and violate the unique index on tokens.token_hash
        "jti": secrets.token_hex(8),
    }
    token_str = jwt.encode(token_data, settings.secret_key, algorithm=settings.secret_key_algorithm)
    db.add(Token(user_id=user.id, expiration=expiration, token_hash=hash_token(token_str)))
    db.commit()
    return token_str


def revoke_token(token: str, db: Session) -> None:
    db.query(Token).filter(Token.token_hash == hash_token(token)).delete()


def verify_token(token: str | None, db: Session) -> User | None:
    """A token is valid when its hash is stored in the tokens table and it has not expired."""
    if not token:
        return None
    db_token = db.query(Token).filter(Token.token_hash == hash_token(token)).first()
    if not db_token:
        return None
    if db_token.expiration < datetime.utcnow():
        db.delete(db_token)
        db.commit()
        return None
    return db_token.user


def cleanup_expired_tokens(db: Session) -> int:
    deleted = db.query(Token).filter(Token.expiration < datetime.utcnow()).delete()
    db.commit()
    return deleted


def compress_image(image_base64: str, max_size_mb: int = 5) -> str:
    # TODO: implement image compression (carried over unchanged from main.py)
    return image_base64


def setup_super_admin(db: Session) -> None:
    """Create or refresh the super admin from XGPU_SUPER_ADMIN_* variables."""
    settings = get_settings()
    if not (settings.super_admin_username and settings.super_admin_password):
        logger.warning("XGPU_SUPER_ADMIN_USERNAME/PASSWORD not set, super admin not initialised")
        return
    try:
        super_admin = db.query(User).filter(User.role == UserRole.SUPER_ADMIN).first()
        if super_admin:
            super_admin.login = settings.super_admin_username
            super_admin.email = settings.super_admin_email
            super_admin.password = get_password_hash(settings.super_admin_password)
            super_admin.is_active = True
            super_admin.is_banned = False
        else:
            db.add(
                User(
                    login=settings.super_admin_username,
                    email=settings.super_admin_email,
                    password=get_password_hash(settings.super_admin_password),
                    role=UserRole.SUPER_ADMIN,
                    is_active=True,
                    is_banned=False,
                )
            )
        db.commit()
        logger.info("Super admin %s initialised", settings.super_admin_username)
    except Exception:
        logger.exception("Super admin initialisation failed")
        db.rollback()
