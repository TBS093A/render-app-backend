"""photogrammetry: photos of a dataset become a .ply model of the 3D catalog."""

from xgpu.config import get_settings

PHOTOS = {"IMG_1.jpg": b"a", "IMG_2.JPG": b"b", "IMG_3.png": b"c", "notes.txt": b"skipped"}


def submit(api, headers, photos=PHOTOS, **params):
    data = api.dataset(headers, photos, name="photos")
    body = {"workload_type": "photogrammetry", "params": {"dataset_id": data["id"], **params}}
    return api.client.post("/jobs", json=body, headers=headers)


def test_a_point_cloud_runs_colmap_on_the_photos_without_a_gpu(api):
    alice = api.user("alice")
    assert submit(api, alice, method="points", quality="low").status_code == 201
    node = api.server(alice, capabilities=("photogrammetry",), gpu_memory_mb=0)
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    assert assignment["image"] == get_settings().colmap_image
    assert [i["path"] for i in assignment["inputs"]] == [
        "/work/in/images/000000.jpg",
        "/work/in/images/000001.jpg",
        "/work/in/images/000002.png",
    ]
    script = assignment["command"][-1]
    assert "--quality low --dense 0" in script and "--use_gpu 0" in script
    assert "--output_path /work/out/model.ply --output_type PLY" in script
    assert assignment["requirements"]["gpu"] is False


def test_a_mesh_runs_dense_colmap_and_a_splat_runs_nerfstudio(api):
    alice = api.user("alice")
    for method, expected in (("mesh", "meshed-poisson.ply"), ("splat", "ns-train splatfacto")):
        assert submit(api, alice, method=method).status_code == 201
    node = api.server(alice, capabilities=("photogrammetry",), tasks_limit=2)
    api.schedule()
    found = {a["image"]: a for a in api.heartbeat(node)["assignments"]}
    assert "--dense 1 --mesher poisson" in found[get_settings().colmap_image]["command"][-1]
    splat = found[get_settings().splat_image]
    assert "ns-train splatfacto" in splat["command"][-1] and splat["requirements"]["gpu"] is True


def test_too_few_photos_are_rejected(api):
    alice = api.user("alice")
    response = submit(api, alice, photos={"a.jpg": b"a", "b.jpg": b"b"})
    assert response.status_code == 422 and "at least 3 photos" in response.text


def test_the_result_becomes_a_ply_model_of_the_catalog(api, storage):
    alice = api.user("alice")
    job = submit(api, alice, method="points", name="statue").json()
    node = api.server(alice, capabilities=("photogrammetry",), gpu_memory_mb=0)
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    prefix = assignment["outputs"]["prefix"]
    storage.put(prefix + "model.ply", b"ply\n" * 1024)
    storage.put(prefix + "cameras/images.txt", b"cams")
    api.event(node, assignment["attempt_id"], status="SUCCEEDED")

    result = api.job(alice, job["id"])["result"]
    model = api.client.get(f"/3d/models/{result['three_d_model_id']}", headers=alice).json()
    assert (model["name"], model["extension"], model["path"]) == ("statue", "ply", prefix + "model.ply")
    assert api.client.delete(f"/3d/models/{model['id']}", headers=alice).status_code == 200
    assert storage.list(prefix) == []  # the job's folder goes with the model
