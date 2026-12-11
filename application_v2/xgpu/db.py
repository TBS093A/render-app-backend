"""Database engine, session factory and declarative base (PostgreSQL only)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, declarative_base, sessionmaker

from xgpu.config import get_settings

Base = declarative_base()

_engine: Engine | None = None
_session_factory: sessionmaker | None = None


def get_engine() -> Engine:
    global _engine, _session_factory
    if _engine is None:
        _engine = create_engine(get_settings().database_url, pool_pre_ping=True)
        _session_factory = sessionmaker(bind=_engine, autocommit=False, autoflush=False, expire_on_commit=False)
    return _engine


def reset_engine() -> None:
    """Drop the cached engine (tests switch databases between runs)."""
    global _engine, _session_factory
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _session_factory = None


def SessionLocal() -> Session:  # noqa: N802 - kept for parity with the previous monolith
    get_engine()
    assert _session_factory is not None
    return _session_factory()


def get_db() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def unit_of_work() -> Iterator[Session]:
    """Transaction boundary for background work: commit on success, roll back on error."""
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def import_all_models() -> None:
    """Import every model module so Base.metadata is complete (Alembic, create_all, relationships)."""
    from xgpu.admission import models as _admission  # noqa: F401
    from xgpu.audit import models as _audit  # noqa: F401
    from xgpu.billing import models as _billing  # noqa: F401
    from xgpu.catalog import models as _catalog  # noqa: F401
    from xgpu.compute import models as _compute  # noqa: F401
    from xgpu.endpoints import models as _endpoints  # noqa: F401
    from xgpu.events import outbox as _outbox  # noqa: F401
    from xgpu.experiments import models as _experiments  # noqa: F401
    from xgpu.groups import models as _groups  # noqa: F401
    from xgpu.identity import models as _identity  # noqa: F401
    from xgpu.jobs import models as _jobs  # noqa: F401
    from xgpu.pipelines import models as _pipelines  # noqa: F401
    from xgpu.plugins import models as _plugins  # noqa: F401
    from xgpu import quotas_policy as _quotas_policy  # noqa: F401
    from xgpu.secrets import models as _secrets  # noqa: F401
    from xgpu.sweeps import models as _sweeps  # noqa: F401
    from xgpu.telemetry import models as _telemetry  # noqa: F401
    from xgpu.tenancy import models as _tenancy  # noqa: F401
