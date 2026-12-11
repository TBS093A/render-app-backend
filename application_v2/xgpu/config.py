"""Application settings read from environment variables.

Variable names are kept compatible with the previous monolith (see .env.example and the CI smoke
test in .github/workflows/pre-merge.yml).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache


def _bool(name: str, default: bool | None) -> bool | None:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    value = os.getenv(name)
    return int(value) if value not in (None, "") else default


def _float(name: str, default: float) -> float:
    value = os.getenv(name)
    return float(value) if value not in (None, "") else default


def _list(name: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in os.getenv(name, "").split(",") if item.strip())


def _database_url() -> str:
    explicit = os.getenv("DATABASE_URL")
    if explicit:
        return explicit
    user = os.getenv("POSTGRESQL_USERNAME", "")
    password = os.getenv("POSTGRESQL_PASSWORD", "")
    host = os.getenv("POSTGRESQL_URL", "localhost:5432")
    name = os.getenv("POSTGRESQL_DB_NAME", "")
    return f"postgresql://{user}:{password}@{host}/{name}"


@dataclass(frozen=True)
class Settings:
    # development | production; production enforces explicit, distinct keys (xgpu.security.keys)
    environment: str = field(default_factory=lambda: (os.getenv("XGPU_ENV") or "development").strip().lower())
    secret_key: str = field(default_factory=lambda: os.getenv("SECRET_KEY") or "")
    # Plugin discovery: GitHub owners whose xgpu-plugin-* repositories are offered for install;
    # the token (optional) lifts the anonymous API rate limit and reads private repositories.
    plugin_github_owners: tuple[str, ...] = field(
        default_factory=lambda: _list("XGPU_PLUGIN_GITHUB_OWNERS") or ("TBS093A",)
    )
    github_token: str | None = field(default_factory=lambda: os.getenv("XGPU_GITHUB_TOKEN") or None)
    secret_encryption_key: str | None = field(default_factory=lambda: os.getenv("XGPU_SECRET_ENCRYPTION_KEY"))
    # signs plugin delegation tokens; the same value goes to every plugin as XGPU_DELEGATION_SECRET
    delegation_secret: str | None = field(default_factory=lambda: os.getenv("XGPU_DELEGATION_SECRET"))
    secret_key_algorithm: str = field(default_factory=lambda: os.getenv("SECRET_KEY_ALGORITHM", "HS256"))
    user_token_hours: int = field(default_factory=lambda: _int("XGPU_USER_TOKEN_HOURS", 3))

    super_admin_username: str | None = field(default_factory=lambda: os.getenv("XGPU_SUPER_ADMIN_USERNAME"))
    super_admin_password: str | None = field(default_factory=lambda: os.getenv("XGPU_SUPER_ADMIN_PASSWORD"))
    super_admin_email: str | None = field(default_factory=lambda: os.getenv("XGPU_SUPER_ADMIN_EMAIL"))

    # Object storage: MinIO or any S3-compatible endpoint. The keys stay on the server and are
    # only used to sign URLs; clients never receive them.
    minio_url: str | None = field(default_factory=lambda: os.getenv("MINIO_URL"))
    minio_admin_access_key: str | None = field(default_factory=lambda: os.getenv("MINIO_ADMIN_ACCESS_KEY"))
    minio_admin_secret_key: str | None = field(default_factory=lambda: os.getenv("MINIO_ADMIN_SECRET_KEY"))
    minio_secure: bool = field(default_factory=lambda: _bool("MINIO_SECURE", True))
    # Address in presigned URLs, when browsers and nodes reach storage differently than the
    # backend does (docker-compose: backend -> minio:9000, browser -> localhost:9000).
    minio_public_url: str | None = field(default_factory=lambda: os.getenv("MINIO_PUBLIC_URL"))
    minio_public_secure: bool | None = field(default_factory=lambda: _bool("MINIO_PUBLIC_SECURE", None))  # None: MINIO_SECURE
    minio_region: str = field(default_factory=lambda: os.getenv("MINIO_REGION", "us-east-1"))
    storage_bucket: str = field(default_factory=lambda: os.getenv("XGPU_STORAGE_BUCKET", "xgpu"))
    # "minio" (default) or "fake" (tests / local runs without object storage)
    storage_backend: str = field(default_factory=lambda: os.getenv("XGPU_STORAGE_BACKEND", "minio"))
    presign_seconds: int = field(default_factory=lambda: _int("XGPU_PRESIGN_SECONDS", 6 * 3600))

    database_url: str = field(default_factory=_database_url)
    auto_migrate: bool = field(default_factory=lambda: _bool("XGPU_AUTO_MIGRATE", True))

    redis_url: str = field(default_factory=lambda: os.getenv("REDIS_URL", "redis://localhost:6379"))
    # "redis" (default) or "memory" (single process, tests)
    event_bus_backend: str = field(default_factory=lambda: os.getenv("XGPU_EVENT_BUS", "redis"))

    # Durable telemetry storage ("sql" default, or "memory") + optional Loki/Tempo read backends
    telemetry_backend: str = field(default_factory=lambda: os.getenv("XGPU_TELEMETRY_BACKEND", "sql"))
    loki_url: str = field(default_factory=lambda: os.getenv("XGPU_LOKI_URL", ""))
    tempo_url: str = field(default_factory=lambda: os.getenv("XGPU_TEMPO_URL", ""))

    # Background loops; disabled in tests, which drive them explicitly.
    background_loops: bool = field(default_factory=lambda: _bool("XGPU_BACKGROUND_LOOPS", True))
    scheduler_interval_seconds: float = field(default_factory=lambda: _float("XGPU_SCHEDULER_INTERVAL", 2.0))
    health_check_timeout_seconds: float = field(default_factory=lambda: _float("XGPU_HEALTH_CHECK_TIMEOUT", 2.0))
    loop_stale_multiplier: float = field(default_factory=lambda: _float("XGPU_LOOP_STALE_MULTIPLIER", 5.0))
    lease_seconds: int = field(default_factory=lambda: _int("XGPU_LEASE_SECONDS", 60))
    heartbeat_timeout_seconds: int = field(default_factory=lambda: _int("XGPU_HEARTBEAT_TIMEOUT", 30))
    # inference endpoints: a request not answered in this time fails; invoke waits at most this long
    endpoint_request_timeout_seconds: int = field(default_factory=lambda: _int("XGPU_ENDPOINT_REQUEST_TIMEOUT", 300))
    endpoint_max_wait_seconds: int = field(default_factory=lambda: _int("XGPU_ENDPOINT_MAX_WAIT", 30))

    # Result verification of work done on other users' nodes (xgpu.verification).
    # Share of tasks checked on a proven node; a node's first checks are always made (probation),
    # and below min_reputation a node gets no more work from other users.
    verify_rate: float = field(default_factory=lambda: _float("XGPU_VERIFY_RATE", 0.1))
    verify_probation: int = field(default_factory=lambda: _int("XGPU_VERIFY_PROBATION", 5))
    verify_deadline_seconds: int = field(default_factory=lambda: _int("XGPU_VERIFY_DEADLINE_SECONDS", 300))
    min_reputation: float = field(default_factory=lambda: _float("XGPU_MIN_REPUTATION", 0.3))
    retry_backoff_base_seconds: float = field(default_factory=lambda: _float("XGPU_RETRY_BACKOFF_BASE_SECONDS", 5.0))

    # GPU-hour credits (xgpu.billing). Off: usage is still metered, nothing is refused.
    billing: bool = field(default_factory=lambda: bool(_bool("XGPU_BILLING", False)))
    credits_per_gpu_hour: float = field(default_factory=lambda: _float("XGPU_CREDITS_PER_GPU_HOUR", 1.0))
    credits_per_cpu_hour: float = field(default_factory=lambda: _float("XGPU_CREDITS_PER_CPU_HOUR", 0.1))
    provider_share: float = field(default_factory=lambda: _float("XGPU_PROVIDER_SHARE", 0.8))
    signup_credits: float = field(default_factory=lambda: _float("XGPU_SIGNUP_CREDITS", 0.0))
    # running attempts are billed in slices of at least this long (and when they end)
    metering_interval_seconds: int = field(default_factory=lambda: _int("XGPU_METERING_INTERVAL", 60))
    # quotas (xgpu.quotas)
    max_user_priority: int = field(default_factory=lambda: _int("XGPU_MAX_USER_PRIORITY", 0))
    max_pro_priority: int = field(default_factory=lambda: _int("XGPU_MAX_PRO_PRIORITY", 50))
    max_guest_tasks: int = field(default_factory=lambda: _int("XGPU_MAX_GUEST_TASKS", 0))
    # guests are stopped for the node owner's work and for higher priorities (xgpu.scheduling.preemption)
    preemption: bool = field(default_factory=lambda: bool(_bool("XGPU_PREEMPTION", True)))
    token_cleanup_interval_seconds: int = field(default_factory=lambda: _int("XGPU_TOKEN_CLEANUP_INTERVAL", 3 * 3600))

    blender_image: str = field(default_factory=lambda: os.getenv("XGPU_BLENDER_IMAGE", "linuxserver/blender:4.2.3"))
    # headless wgpu turntable renderer of glTF models (xgpu-agent images/gltf-preview)
    gltf_preview_image: str = field(
        default_factory=lambda: os.getenv("XGPU_GLTF_PREVIEW_IMAGE", "xgpu-gltf-preview:0.1.0")
    )
    # ffmpeg with no entrypoint (the command starts with "ffmpeg"); xgpu-agent images/ffmpeg
    ffmpeg_image: str = field(default_factory=lambda: os.getenv("XGPU_FFMPEG_IMAGE", "xgpu-ffmpeg:6.1"))
    # Python with torch, transformers, Pillow and ffmpeg; the command starts with "python"
    # (xgpu-agent images/inference)
    inference_image: str = field(default_factory=lambda: os.getenv("XGPU_INFERENCE_IMAGE", "xgpu-inference:3"))
    # Python versions an AI job may ask a native node (no Docker) for; the first is the default.
    # The node's agent builds a venv per version with uv (xgpu.workloads.python_runtime).
    python_versions: tuple[str, ...] = field(
        default_factory=lambda: _list("XGPU_PYTHON_VERSIONS") or ("3.12", "3.11", "3.10")
    )
    # Images users may run with container-batch (simulations, Monte Carlo, CFD), besides the
    # inference image: "repo:tag" exactly, or "repo" for any of its tags / digests
    container_images: tuple[str, ...] = field(default_factory=lambda: _list("XGPU_CONTAINER_IMAGES"))
    # SEC08 at dispatch (xgpu.admission.images): off | digest (every image @sha256-pinned) |
    # enforce (digest + an approved, unrevoked project AdmissionDecision for user-chosen images)
    image_admission: str = field(default_factory=lambda: (os.getenv("XGPU_IMAGE_ADMISSION") or "off").strip().lower())
    # GitHub Actions runner of the ci-runner workload (its entrypoint: /home/runner/run.sh)
    ci_runner_image: str = field(
        default_factory=lambda: os.getenv("XGPU_CI_RUNNER_IMAGE", "ghcr.io/actions/actions-runner:latest")
    )
    # photogrammetry: COLMAP (points, mesh) and nerfstudio (Gaussian splats)
    colmap_image: str = field(default_factory=lambda: os.getenv("XGPU_COLMAP_IMAGE", "colmap/colmap:latest"))
    splat_image: str = field(
        default_factory=lambda: os.getenv("XGPU_SPLAT_IMAGE", "ghcr.io/nerfstudio-project/nerfstudio:latest")
    )

    @property
    def is_production(self) -> bool:
        return self.environment in {"prod", "production"}


@lru_cache
def get_settings() -> Settings:
    return Settings()
