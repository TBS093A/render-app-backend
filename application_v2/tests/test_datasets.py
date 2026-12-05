"""Datasets: upload, seal, share, and use as job input (HDRI backgrounds of blender-synthetic)."""

import pytest

from xgpu.workloads.blender_synthetic import BlenderSynthetic
from xgpu.workloads.inputs import extension, local_path, pick


def create(api, headers, name="hdris", **body) -> dict:
    response = api.client.post("/datasets", json={"name": name, **body}, headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def sealed(api, storage, headers, files: dict[str, bytes], **body) -> dict:
    dataset = create(api, headers, **body)
    for name, data in files.items():
        storage.put(dataset["path"] + name, data)
    response = api.client.post(f"/datasets/{dataset['id']}/seal", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


def test_upload_seal_and_list_files(api, storage):
    alice = api.user("alice")
    dataset = create(api, alice, description="studio lights")
    assert dataset["path"] == f"{dataset['user_id']}/datasets/{dataset['id']}/"
    assert dataset["sealed_at"] is None and dataset["upload"]["url"]  # open: the owner may upload

    assert api.client.post(f"/datasets/{dataset['id']}/seal", headers=alice).status_code == 422  # empty
    storage.put(dataset["path"] + "studio.hdr", b"x" * 10)
    storage.put(dataset["path"] + "sky/noon.exr", b"y" * 5)
    done = api.client.post(f"/datasets/{dataset['id']}/seal", headers=alice).json()
    assert done["sealed_at"] and done["file_count"] == 2 and done["size_bytes"] == 15
    assert done["upload"] is None  # sealed: immutable
    assert api.client.get(f"/datasets/{dataset['id']}", headers=alice).json()["upload"] is None
    assert api.client.post(f"/datasets/{dataset['id']}/seal", headers=alice).status_code == 409

    files = api.client.get(f"/datasets/{dataset['id']}/files", headers=alice).json()
    assert [f["name"] for f in files["items"]] == ["sky/noon.exr", "studio.hdr"]
    sky = api.client.get(f"/datasets/{dataset['id']}/files?folder=sky/", headers=alice).json()
    assert sky["total_count"] == 1
    assert api.client.get(f"/datasets/{dataset['id']}/files?folder=../", headers=alice).status_code == 422

    renamed = api.client.put(f"/datasets/{dataset['id']}", json={"name": "lights"}, headers=alice).json()
    assert renamed["name"] == "lights" and renamed["description"] == "studio lights"

    api.client.delete(f"/datasets/{dataset['id']}", headers=alice)
    assert storage.list(dataset["path"]) == []
    assert api.client.get(f"/datasets/{dataset['id']}", headers=alice).status_code == 404


def test_datasets_are_private_unless_public_or_shared(api, storage):
    alice, bob = api.user("alice"), api.user("bob")
    private = sealed(api, storage, alice, {"a.hdr": b"1"})
    public = sealed(api, storage, alice, {"b.hdr": b"1"}, name="open", is_public=True)
    assert api.client.get(f"/datasets/{private['id']}", headers=bob).status_code == 403
    assert [d["id"] for d in api.client.get("/datasets", headers=bob).json()["items"]] == [public["id"]]
    assert api.client.get(f"/datasets/{public['id']}", headers=bob).json()["upload"] is None

    group = api.client.post("/groups", json={"name": "team", "description": "d"}, headers=alice).json()
    api.add_member(alice, group["id"], bob)
    assert api.client.post(f"/groups/{group['id']}/datasets/{private['id']}", headers=alice).status_code == 200
    shared = api.client.get(f"/groups/{group['id']}", headers=bob).json()["datasets"]
    assert [link["dataset_id"] for link in shared] == [private["id"]]
    assert api.client.get(f"/datasets/{private['id']}/files", headers=bob).json()["total_count"] == 1
    assert api.client.post(f"/datasets/{private['id']}/seal", headers=bob).status_code == 403
    assert api.client.delete(f"/datasets/{private['id']}", headers=bob).status_code == 403


def synthetic(api, headers, model, **params):
    return api.client.post(
        "/jobs",
        json={"workload_type": "blender-synthetic", "params": {"model_id": model["id"], **params}},
        headers=headers,
    )


def test_hdri_backgrounds_must_be_a_readable_sealed_dataset_of_hdris(api, storage):
    alice, bob = api.user("alice"), api.user("bob")
    model = api.blend_model(alice)
    open_one = create(api, alice)
    assert "Seal" in synthetic(api, alice, model, background_dataset_id=open_one["id"]).text
    pictures = sealed(api, storage, alice, {"cat.png": b"1"})
    assert "hdr" in synthetic(api, alice, model, background_dataset_id=pictures["id"]).text
    assert synthetic(api, alice, model, background_dataset_id=999_999).status_code == 404
    bobs = sealed(api, storage, bob, {"b.hdr": b"1"})
    assert synthetic(api, alice, model, background_dataset_id=bobs["id"]).status_code == 403
    both = synthetic(api, alice, model, background_dataset_id=bobs["id"], random_background=True)
    assert both.status_code == 422 and "not both" in both.text


def test_each_task_downloads_only_the_hdris_of_its_images(api, storage):
    alice = api.user("alice")
    model = api.blend_model(alice)
    names = [f"{n:02d}.hdr" for n in range(20)] + ["readme.txt"]
    hdris = sealed(api, storage, alice, {name: b"1" for name in names})
    node = api.server(alice, capabilities=("blender-synthetic",))
    response = synthetic(api, alice, model, images=4, images_per_task=4, seed=3, background_dataset_id=hdris["id"])
    assert response.status_code == 201, response.text

    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    keys = [hdris["path"] + name for name in names[:-1]]  # frozen at submission: HDRIs only
    chosen = {index: pick(keys, 3, index, "background") for index in range(4)}
    downloads = {i["path"]: i["url"] for i in assignment["inputs"][1:]}
    assert set(downloads) == {local_path("/work/in/backgrounds", keys, p) for p in chosen.values()}
    for position in chosen.values():
        assert downloads[local_path("/work/in/backgrounds", keys, position)].endswith(keys[position] + "?signature=fake")
    python = assignment["command"][assignment["command"].index("--python-expr") + 1]
    for index, position in chosen.items():
        assert f'"{index}": "/work/in/backgrounds/{position:06d}.hdr"' in python


def test_a_check_task_gets_the_same_hdri():
    keys = [f"1/datasets/7/{n}.exr" for n in range(50)]
    whole = BlenderSynthetic.background_positions(keys, 11, 0, 24)
    for index in (0, 13, 24):
        assert BlenderSynthetic.background_positions(keys, 11, index, index) == {index: whole[index]}
    assert len(set(whole.values())) > 5  # spread over the files
    assert BlenderSynthetic.background_positions(None, 11, 0, 3) == {}


@pytest.mark.parametrize(
    ("key", "suffix"),
    [("a/b.HDR", "hdr"), ("a/b.exr", "exr"), ("noext", ""), ("a/b.ex r", ""), ("a/b.$(id)", ""), ("a.ąę", "")],
)
def test_local_names_never_carry_user_data(key, suffix):
    assert extension(key) == suffix
    assert local_path("/work/in/x", [key], 0) == "/work/in/x/000000" + (f".{suffix}" if suffix else "")


def test_a_synthetic_job_leaves_a_sealed_dataset(api, storage):
    alice = api.user("alice")
    model = api.blend_model(alice)
    node = api.server(alice, capabilities=("blender-synthetic",))
    job = synthetic(api, alice, model, images=3, images_per_task=3, name="cars").json()
    api.schedule()
    (assignment,) = api.heartbeat(node)["assignments"]
    api.event(node, assignment["attempt_id"], status="SUCCEEDED")
    result = api.job(alice, job["id"])["result"]
    dataset = api.client.get(f"/datasets/{result['dataset_id']}", headers=alice).json()
    assert dataset["name"] == "cars" and dataset["job_id"] == job["id"]
    assert dataset["path"] == result["path"] and dataset["sealed_at"]
    assert dataset["file_count"] == 3 * 2 + 1 and dataset["size_bytes"] is None  # images, passes, labels
