"""gltf-preview: turntable images of a .glb/.gltf model with the wgpu renderer, on CPU or GPU nodes."""

from xgpu.config import get_settings


def submit(api, headers, model_id, **params):
    body = {"workload_type": "gltf-preview", "params": {"model_id": model_id, **params}}
    return api.client.post("/jobs", json=body, headers=headers)


def test_a_preview_runs_the_renderer_on_a_cpu_node_and_reports_views(api):
    alice = api.user("alice")
    model = api.blend_model(alice, name="chair", extension="glb")
    response = submit(api, alice, model["id"], views=4, resolution_x=640, resolution_y=480, background="transparent")
    assert response.status_code == 201, response.text
    node = api.server(alice, capabilities=("gltf-preview",), gpu_memory_mb=0)
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]

    assert assignment["image"] == get_settings().gltf_preview_image
    assert assignment["requirements"]["gpu"] is False
    assert [i["path"] for i in assignment["inputs"]] == ["/work/in/model.glb"]
    assert assignment["command"] == [
        "gltf-preview",
        "--input", "/work/in/model.glb",
        "--output-dir", "/work/out",
        "--views", "4",
        "--width", "640",
        "--height", "480",
        "--background", "transparent",
        "--elevation", "20",
        "--fov", "35",
    ]  # fmt: skip
    assert assignment["progress"] == {"pattern": r"view (\d+)/", "kind": "frame", "frame_start": 1, "frame_end": 4}


def test_a_gltf_keeps_its_extension_and_gpu_previews_need_a_gpu(api):
    alice = api.user("alice")
    model = api.blend_model(alice, extension="GLTF")
    assert submit(api, alice, model["id"], gpu=True).status_code == 201
    cpu_node = api.server(alice, capabilities=("gltf-preview",), gpu_memory_mb=0)
    api.schedule()
    assert api.heartbeat(cpu_node)["assignments"] == []
    gpu_node = api.server(alice, capabilities=("gltf-preview",))
    api.schedule()
    (assignment,) = api.heartbeat(gpu_node)["assignments"]
    assert assignment["inputs"][0]["path"] == "/work/in/model.gltf"
    assert assignment["requirements"]["gpu"] is True


def test_models_must_be_gltf_and_readable_and_params_bounded(api):
    alice, bob = api.user("alice"), api.user("bob")
    blend = api.blend_model(alice)
    response = submit(api, alice, blend["id"])
    assert response.status_code == 422 and "gltf-preview needs a .glb or .gltf model" in response.text
    glb = api.blend_model(alice, extension="glb")
    assert submit(api, bob, glb["id"]).status_code == 403
    assert submit(api, alice, 999_999).status_code == 404
    for bad in ({"views": 0}, {"views": 73}, {"background": "red"}, {"resolution_x": 8192}, {"elevation": 90}):
        assert submit(api, alice, glb["id"], **bad).status_code == 422, bad


def test_the_views_become_a_render_of_the_catalog(api, storage):
    alice = api.user("alice")
    model = api.blend_model(alice, name="chair", extension="glb")
    job = submit(api, alice, model["id"], views=2).json()
    node = api.server(alice, capabilities=("gltf-preview",), gpu_memory_mb=0)
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    prefix = assignment["outputs"]["prefix"]
    for view in (1, 2):
        storage.put(f"{prefix}view_{view:04d}.png", b"png")
    api.event(node, assignment["attempt_id"], status="SUCCEEDED")

    result = api.job(alice, job["id"])["result"]
    assert result["views"] == 2 and result["thumbnail"] == prefix + "view_0001.png"
    render = api.client.get(f"/3d/renders/{result['render_id']}", headers=alice).json()
    assert render["model_id"] == model["id"] and prefix.startswith(render["path"])
    assert render["name"].startswith("chair-")
