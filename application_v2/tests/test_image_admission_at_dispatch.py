"""SEC08 for jobs: images are admitted at final dispatch (heartbeat), not only for plugin operations."""

from __future__ import annotations

from dataclasses import replace

import pytest

from xgpu import config
from xgpu.admission.images import ImageAdmissionDenied, ImageAdmissionMode, check_image_admission, image_digest
from xgpu.admission.models import ScanRunStatus
from xgpu.jobs.retry_policy import FailureReason, classify_failure
from test_admission_gate_sec08 import DEP_DIGEST_1, SBOM_DIGEST_1, SHA_1, _create_project

DIGEST = "sha256:" + "f" * 64
PINNED = f"registry.internal/sim/python@{DIGEST}"


@pytest.fixture
def admission(monkeypatch):
    """Switch XGPU_IMAGE_ADMISSION and allow the test images for container-batch."""

    def use(mode: str) -> None:
        settings = replace(
            config.get_settings(),
            image_admission=mode,
            container_images=("python:3.12-slim", "registry.internal/sim/python"),
        )
        monkeypatch.setattr("xgpu.agent.api.get_settings", lambda: settings)
        monkeypatch.setattr("xgpu.workloads.container_batch.get_settings", lambda: settings)

    return use


def _submit(api, headers, image: str, project_id: int | None = None) -> dict:
    body = {"workload_type": "container-batch", "params": {"image": image, "command": ["python", "-V"]}}
    if project_id is not None:
        body["project_id"] = project_id
    response = api.client.post("/jobs", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def _dispatch(api, headers, node: dict | None = None) -> list[dict]:
    node = node or api.server(headers, capabilities=("container-batch",), tasks_limit=4)
    api.schedule()
    return api.heartbeat(node)["assignments"]


def _approve(client, headers, project_id: int) -> None:
    snap = client.post(
        "/admission/v1/snapshots",
        json={
            "project_id": project_id,
            "repo_url": "https://github.com/example/sim",
            "commit_sha": SHA_1,
            "artifact_digest": DIGEST,
            "adapter_version": "1.0.0",
            "runtime_profile": "untrusted_workload",
            "dependency_digest": DEP_DIGEST_1,
            "sbom_digest": SBOM_DIGEST_1,
            "registry_ref": PINNED,
            "signature_verified": True,
            "status": ScanRunStatus.CLEAN.value,
            "policy_version": "xgpu-sec-policy/1.0.0",
            "scanner_versions": {"sca": "1.0.0"},
            "coverage": {"complete": True},
            "sbom_components": [],
        },
        headers=headers,
    )
    assert snap.status_code == 201, snap.text
    decision = client.post(
        "/admission/v1/decisions",
        json={
            "snapshot_id": snap.json()["snapshot_id"],
            "scan_run_id": snap.json()["scan_run_id"],
            "project_id": project_id,
            "runtime_profile": "untrusted_workload",
            "approve": True,
            "ttl_hours": 24,
        },
        headers=headers,
    )
    assert decision.status_code == 201, decision.text


def test_mode_parsing_and_digest_extraction():
    assert ImageAdmissionMode.parse(None) is ImageAdmissionMode.OFF
    assert ImageAdmissionMode.parse(" Enforce ") is ImageAdmissionMode.ENFORCE
    with pytest.raises(ValueError):
        ImageAdmissionMode.parse("strict")
    assert image_digest(PINNED) == DIGEST
    assert image_digest("python:3.12-slim") is None
    assert classify_failure("admission denied: image is not pinned") is FailureReason.VALIDATION_ERROR


def test_off_mode_changes_nothing(api, admission):
    admission("off")
    alice = api.user("alice")
    _submit(api, alice, "python:3.12-slim")
    assert len(_dispatch(api, alice)) == 1


def test_digest_mode_refuses_mutable_tags_and_fails_without_retry(api, admission):
    admission("digest")
    alice = api.user("alice")
    job = _submit(api, alice, "python:3.12-slim")
    assert _dispatch(api, alice) == []
    found = api.job(alice, job["id"])
    assert found["status"] == "FAILED"
    assert "admission denied" in (found.get("error") or "").lower()


def test_enforce_mode_needs_an_approved_project_decision(api, client, admission):
    admission("enforce")
    alice = api.user("alice")
    project_id = _create_project(client, alice, "SimOrg", "SimProj")

    node = api.server(alice, capabilities=("container-batch",), tasks_limit=4)
    personal = _submit(api, alice, PINNED)
    unapproved = _submit(api, alice, PINNED, project_id)
    assert _dispatch(api, alice, node) == []
    assert api.job(alice, personal["id"])["status"] == "FAILED"
    assert api.job(alice, unapproved["id"])["status"] == "FAILED"

    _approve(client, alice, project_id)
    approved = _submit(api, alice, PINNED, project_id)
    assignments = _dispatch(api, alice, node)
    assert [a["job_id"] for a in assignments] == [approved["id"]], api.job(alice, approved["id"])
    assert assignments[0]["image"] == PINNED


def test_platform_images_only_need_a_digest_in_enforce_mode():
    # operator-chosen images (user_supplied=False) are not tied to a project decision
    check_image_admission(
        None, mode=ImageAdmissionMode.ENFORCE, image=PINNED, project_id=None, user_supplied=False
    )
    with pytest.raises(ImageAdmissionDenied):
        check_image_admission(
            None, mode=ImageAdmissionMode.ENFORCE, image="blender:4.2", project_id=None, user_supplied=False
        )
