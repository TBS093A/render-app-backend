"""Test fixtures: a real PostgreSQL database (TEST_DATABASE_URL), in-memory event bus, fake storage.

The schema is created once per session through the Alembic migrations (so they are tested too);
every test starts from empty tables.
"""

from __future__ import annotations

import os
from datetime import datetime

import pytest

TEST_DATABASE_URL = os.getenv("TEST_DATABASE_URL")
if not TEST_DATABASE_URL:
    pytest.exit("TEST_DATABASE_URL is not set (see tests/README.md)", returncode=2)

os.environ.update(
    {
        "DATABASE_URL": TEST_DATABASE_URL,
        "SECRET_KEY": "test-secret",
        "XGPU_AUTO_MIGRATE": "false",
        "XGPU_BACKGROUND_LOOPS": "false",
        "XGPU_EVENT_BUS": "memory",
        "XGPU_STORAGE_BACKEND": "fake",
        "XGPU_SUPER_ADMIN_USERNAME": "root",
        "XGPU_SUPER_ADMIN_PASSWORD": "root-password",
        "XGPU_SUPER_ADMIN_EMAIL": "root@example.com",
        "XGPU_LEASE_SECONDS": "60",
        "XGPU_HEARTBEAT_TIMEOUT": "30",
        "XGPU_RETRY_BACKOFF_BASE_SECONDS": "0",
    }
)

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from xgpu.config import get_settings  # noqa: E402
from xgpu.db import get_engine, reset_engine  # noqa: E402
from xgpu.events.bus import InMemoryBus  # noqa: E402
from xgpu.events.outbox import relay_outbox  # noqa: E402
from xgpu.storage.base import FakeStorage  # noqa: E402


@pytest.fixture(scope="session", autouse=True)
def database():
    get_settings.cache_clear()
    reset_engine()
    from xgpu.app import run_migrations

    with get_engine().begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    run_migrations()
    yield
    reset_engine()


@pytest.fixture(autouse=True)
def clean_tables(database):
    with get_engine().begin() as conn:
        tables = [
            row[0]
            for row in conn.execute(
                text("SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename <> 'alembic_version'")
            )
        ]
        conn.execute(text(f"TRUNCATE {', '.join(tables)} RESTART IDENTITY CASCADE"))
    yield


@pytest.fixture
def bus() -> InMemoryBus:
    return InMemoryBus()


@pytest.fixture
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture
def client(bus, storage):
    from xgpu.app import create_app

    app = create_app(bus=bus, storage=storage)
    with TestClient(app) as test_client:
        yield test_client


class Api:
    """Small helpers over the HTTP API, so tests read like scenarios."""

    def __init__(self, client: TestClient, bus: InMemoryBus, storage: FakeStorage):
        self.client = client
        self.bus = bus
        self.storage = storage

    # users -------------------------------------------------------------------------------
    def user(self, login: str, password: str = "secret-password") -> dict:
        response = self.client.post(
            "/register", json={"login": login, "email": f"{login}@example.com", "password": password}
        )
        assert response.status_code == 200, response.text
        return self.login(login, password)

    def login(self, login: str, password: str) -> dict:
        response = self.client.post("/token", data={"username": login, "password": password})
        assert response.status_code == 200, response.text
        return {"Authorization": f"Bearer {response.json()['access_token']}"}

    def user_id(self, headers: dict) -> int:
        return self.client.get("/users/me", headers=headers).json()["id"]

    def add_member(self, admin_headers: dict, group_id: int, member_headers: dict, role: str = "USER"):
        return self.client.post(
            f"/groups/{group_id}/members",
            json={"user_id": self.user_id(member_headers), "role": role},
            headers=admin_headers,
        )

    # catalog -----------------------------------------------------------------------------
    def blend_model(self, headers: dict, name: str = "scene", extension: str = "blend") -> dict:
        """Create a model and simulate the client's upload to its presigned URL."""
        response = self.client.post(
            "/3d/models", json={"name": name, "extension": extension, "size": "12"}, headers=headers
        )
        assert response.status_code == 200, response.text
        model = response.json()
        self.storage.put(model["path"])
        return model

    def ai_model(self, headers: dict, files: dict[str, bytes] | tuple[str, ...], name: str = "model", **body) -> dict:
        """An AI model folder (a Hugging Face snapshot) with ``files`` uploaded."""
        model = self.client.post("/ai/models", json={"name": name, **body}, headers=headers).json()
        for file, data in (files.items() if isinstance(files, dict) else ((file, b"{}") for file in files)):
            self.storage.put(model["path"] + file, data)
        return model

    def dataset(self, headers: dict, files: dict[str, bytes], name: str = "inputs") -> dict:
        """A dataset with ``files`` uploaded, sealed when there are any."""
        created = self.client.post("/datasets", json={"name": name}, headers=headers).json()
        for file, data in files.items():
            self.storage.put(created["path"] + file, data)
        if not files:
            return created
        sealed = self.client.post(f"/datasets/{created['id']}/seal", headers=headers)
        assert sealed.status_code == 200, sealed.text
        return sealed.json()

    # servers / agent ---------------------------------------------------------------------
    def server(
        self,
        headers: dict,
        *,
        name: str = "node",
        shared: bool = False,
        tasks_limit: int = 1,
        capabilities=("blender-render",),
        gpu_memory_mb: int = 24_000,
        gpu_count: int | None = None,
        gpus: list[dict] | None = None,
        cpu_cores: int = 8,
        ram: str = "32GB",
        site: str = "default",
        address: str | None = None,
    ) -> dict:
        response = self.client.post(
            "/servers",
            json={
                "name": name,
                "type": "RENDER",
                "description": "test node",
                "is_shared": shared,
                "tasks_limit": tasks_limit,
            },
            headers=headers,
        )
        assert response.status_code == 200, response.text
        server = response.json()
        agent = {"Authorization": f"Bearer {server['token']}"}
        if gpus is None:
            if gpu_memory_mb:
                count = gpu_count if gpu_count is not None else max(1, tasks_limit)
                gpus = [
                    {"index": idx, "uuid": f"GPU-{server['id']}-{idx}", "name": "RTX", "memory": gpu_memory_mb}
                    for idx in range(count)
                ]
            else:
                gpus = []
        response = self.client.put(
            "/agent/v1/self",
            json={
                "gpu": gpus,
                "cpu": {"cores": cpu_cores},
                "ram": ram,
                "capabilities": list(capabilities),
                "site": site,
                "address": address,
            },
            headers=agent,
        )
        assert response.status_code == 200, response.text
        return {"id": server["id"], "agent": agent}

    def heartbeat(self, server: dict, running=()) -> dict:
        response = self.client.post(
            "/agent/v1/heartbeat", json={"running_attempt_ids": list(running)}, headers=server["agent"]
        )
        assert response.status_code == 200, response.text
        return response.json()

    def event(self, server: dict, attempt_id: int, **body) -> dict:
        response = self.client.post(f"/agent/v1/attempts/{attempt_id}/events", json=body, headers=server["agent"])
        assert response.status_code == 200, response.text
        return response.json()

    # jobs --------------------------------------------------------------------------------
    def render_job(self, headers: dict, model_id: int, **params) -> dict:
        body = {"workload_type": "blender-render", "params": {"model_id": model_id, **params}}
        response = self.client.post("/jobs", json=body, headers=headers)
        assert response.status_code == 201, response.text
        return response.json()

    def job(self, headers: dict, job_id: str) -> dict:
        response = self.client.get(f"/jobs/{job_id}", headers=headers)
        assert response.status_code == 200, response.text
        return response.json()

    # background work, driven explicitly -----------------------------------------------------
    def schedule(self, now: datetime | None = None):
        from xgpu.scheduling.reconciler import run_once

        return run_once(self.storage, now)

    def relay(self) -> int:
        return relay_outbox(self.bus)


@pytest.fixture
def api(client, bus, storage) -> Api:
    return Api(client, bus, storage)
