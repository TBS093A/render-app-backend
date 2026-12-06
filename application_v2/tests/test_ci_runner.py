"""ci-runner: a GitHub Actions JIT runner whose config never leaves the backend except to its node."""

from xgpu.config import get_settings

JIT = "eyJyZWFsIjoiand0In0-secret-jit-config"


def submit(api, headers, **params):
    body = {"workload_type": "ci-runner", "params": {"jit_config": JIT, **params}}
    response = api.client.post("/jobs", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_the_jit_config_is_hidden_from_the_api(api):
    alice = api.user("alice")
    job = submit(api, alice)
    for shown in (
        job,
        api.job(alice, job["id"]),
        *api.client.get("/jobs", headers=alice).json()["items"],
    ):
        assert JIT not in str(shown)
        assert (
            shown["params"]["jit_config"] == "**********"
            and "_jit_config" not in shown["params"]
        )


def test_only_a_ci_runner_node_gets_the_runner_with_internet_access(api):
    alice = api.user("alice")
    submit(api, alice, timeout_minutes=30)
    other = api.server(alice, capabilities=("container-batch",))
    api.schedule()
    assert api.heartbeat(other)["assignments"] == []

    node = api.server(alice, capabilities=("ci-runner",))
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    assert assignment["image"] == get_settings().ci_runner_image
    assert assignment["network"] == {"mode": "internet"}
    assert assignment["env"] == {
        "XGPU_RUNNER_JITCONFIG": JIT,
        "XGPU_TIMEOUT_MINUTES": "30",
    }
    assert "--jitconfig" in assignment["command"][-1]


def test_a_failed_runner_is_not_retried(api):
    alice = api.user("alice")
    job = submit(api, alice)
    node = api.server(alice, capabilities=("ci-runner",))
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    api.event(node, assignment["attempt_id"], status="FAILED", error="exit code 124")
    api.schedule()
    assert api.heartbeat(node)["assignments"] == []
    assert api.job(alice, job["id"])["status"] == "FAILED"


def test_a_jit_config_is_required(api):
    alice = api.user("alice")
    response = api.client.post(
        "/jobs", json={"workload_type": "ci-runner", "params": {}}, headers=alice
    )
    assert response.status_code == 422 and "jit_config" in response.text
