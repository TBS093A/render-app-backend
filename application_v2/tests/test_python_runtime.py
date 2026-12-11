"""AI jobs say which Python a native node (no Docker) should build their environment with."""

from xgpu.workloads.python_runtime import AI_PACKAGES, TORCH_VERSION


def _infer(api, headers, model, data, **params):
    return api.client.post(
        "/jobs",
        json={
            "workload_type": "batch-inference",
            "params": {"ai_model_id": model["id"], "dataset_id": data["id"], "task": "embeddings", **params},
        },
        headers=headers,
    )


def _setup(api):
    alice = api.user("alice")
    model = api.ai_model(alice, ("config.json", "model.safetensors"), name="minilm")
    data = api.dataset(alice, {"a.txt": b"1"}, "inputs")
    node = api.server(alice, capabilities=("batch-inference",), gpu_memory_mb=0)
    return alice, model, data, node


def test_the_assignment_carries_the_chosen_python_runtime(api):
    alice, model, data, node = _setup(api)
    assert _infer(api, alice, model, data, device="CPU", python="3.11").status_code == 201
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    assert assignment["python"] == {"version": "3.11", "torch": TORCH_VERSION, "packages": list(AI_PACKAGES)}
    assert assignment["command"][0] == "python"  # a Docker node keeps running it in the image


def test_without_a_choice_the_first_offered_version_is_used(api):
    alice, model, data, node = _setup(api)
    assert _infer(api, alice, model, data, device="CPU").status_code == 201
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    assert assignment["python"]["version"] == "3.12"


def test_a_version_the_operator_does_not_offer_is_refused(api):
    alice, model, data, _ = _setup(api)
    response = _infer(api, alice, model, data, device="CPU", python="2.7")
    assert response.status_code == 422 and "3.12, 3.11, 3.10" in response.text


def test_the_job_form_offers_the_versions_as_a_select(api):
    alice = api.user("alice")
    workloads = {w["name"]: w for w in api.client.get("/workloads", headers=alice).json()}
    python = workloads["batch-inference"]["params_schema"]["properties"]["python"]
    assert python["enum"] == ["3.12", "3.11", "3.10"] and python["default"] == "3.12"
    assert "python" not in workloads["blender-render"]["params_schema"]["properties"]
