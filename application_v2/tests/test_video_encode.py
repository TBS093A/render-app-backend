"""video-encode: frames of a finished render -> MP4 in the render's video/ folder."""

import pytest

from xgpu.workloads.video_encode import EncodeDevice, VideoCodec, VideoEncode, VideoEncodeParams, render_frames

BOTH = ("blender-render", "video-encode")


def finished_render(api, user, node, frames=3, extension="png") -> dict:
    """A blender-render job driven to SUCCEEDED, with its frames uploaded to the render's prefix."""
    model = api.blend_model(user)
    job = api.render_job(user, model["id"], frame_start=1, frame_end=frames, frames_per_task=frames)
    api.schedule()
    attempt_id = api.heartbeat(node)["assignments"][0]["attempt_id"]
    api.event(node, attempt_id, status="RUNNING")
    api.event(node, attempt_id, status="SUCCEEDED")
    result = api.job(user, job["id"])["result"]
    for frame in range(1, frames + 1):
        api.storage.put(f"{result['path']}frame_{frame:04d}.{extension}")
    return {"id": result["render_id"], "path": result["path"]}


def encode_job(api, user, render_id, expected=201, **params) -> dict:
    body = {"workload_type": "video-encode", "params": {"render_id": render_id, **params}}
    response = api.client.post("/jobs", json=body, headers=user)
    assert response.status_code == expected, response.text
    return response.json()


def test_video_encode_end_to_end(api):
    alice = api.user("alice")
    node = api.server(alice, capabilities=BOTH)
    render = finished_render(api, alice, node, frames=3)
    api.storage.put(render["path"] + "video/older.mp4")  # earlier output: not a frame
    api.storage.put(render["path"] + "notes.txt")

    job = encode_job(api, alice, render["id"], device="CPU", fps=30)
    assert "_frames" not in job["params"] and len(job["tasks"]) == 1

    api.schedule()
    assignment = api.heartbeat(node)["assignments"][0]
    assert assignment["workload_type"] == "video-encode"
    assert assignment["requirements"]["gpu"] is False
    assert assignment["requirements"]["gpu_count"] == 0
    assert assignment["requirements"]["min_gpu_memory_mb"] == 0
    assert assignment["allocation"]["gpu_uuids"] == []
    assert [i["path"] for i in assignment["inputs"]] == [f"/work/in/frames/00000{n}.png" for n in (1, 2, 3)]
    assert assignment["inputs"][0]["url"].endswith("frame_0001.png?signature=fake")
    command = assignment["command"]
    assert command[0] == "ffmpeg" and command[-1] == "/work/out/video.mp4"
    assert command[command.index("-framerate") + 1] == "30"
    assert command[command.index("-c:v") + 1] == "libx264"
    assert "/work/in/frames/%06d.png" in command
    assert assignment["outputs"]["prefix"] == f"{render['path']}video/attempts/{assignment['attempt_id']}/"
    assert assignment["progress"] == {"pattern": r"^frame=(\d+)", "kind": "frame", "frame_start": 1, "frame_end": 3}

    api.event(node, assignment["attempt_id"], status="RUNNING")
    api.event(node, assignment["attempt_id"], status="SUCCEEDED")
    done = api.job(alice, job["id"])
    assert done["status"] == "SUCCEEDED"
    assert done["result"] == {"render_id": render["id"], "video": render["path"] + "video/video.mp4", "frames": 3}


def test_nvenc_needs_a_gpu_node(api):
    alice = api.user("alice")
    renderer = api.server(alice, name="renderer", capabilities=("blender-render",))
    render = finished_render(api, alice, renderer)
    cpu_only = api.server(alice, name="cpu-only", capabilities=("video-encode",), gpu_memory_mb=0)
    encode_job(api, alice, render["id"], device="NVENC", codec="HEVC")
    assert api.schedule().assigned == 0
    assert api.heartbeat(cpu_only)["assignments"] == []

    gpu_node = api.server(alice, name="gpu", capabilities=("video-encode",))
    assert api.schedule().assigned == 1
    command = api.heartbeat(gpu_node)["assignments"][0]["command"]
    assert command[command.index("-c:v") + 1] == "hevc_nvenc"
    assert command[command.index("-tag:v") + 1] == "hvc1"


def test_encode_is_refused_for_foreign_empty_or_mixed_renders(api):
    alice = api.user("alice")
    bob = api.user("bob")
    node = api.server(alice, capabilities=BOTH)
    render = finished_render(api, alice, node, frames=2)

    encode_job(api, bob, render["id"], expected=403)
    encode_job(api, alice, 999_999, expected=404)
    encode_job(api, alice, render["id"], expected=422, output_name="../escape")

    api.storage.put(render["path"] + "frame_0003.exr")
    assert "mixes image formats" in encode_job(api, alice, render["id"], expected=422)["detail"]

    empty = finished_render(api, alice, node, frames=1)
    api.storage.objects = {key for key in api.storage.objects if not key.startswith(empty["path"])}
    assert "no frames" in encode_job(api, alice, empty["id"], expected=422)["detail"]


def test_render_frames_keeps_top_level_images_in_order():
    keys = ["p/frame_0002.png", "p/video/a.mp4", "p/frame_0001.PNG", "p/log.txt", "p/sub/frame_9.png"]
    assert render_frames(keys, "p/") == ["p/frame_0001.PNG", "p/frame_0002.png"]


@pytest.mark.parametrize(
    ("codec", "device", "encoder", "quality_flag"),
    [
        (VideoCodec.H264, EncodeDevice.NVENC, "h264_nvenc", "-cq"),
        (VideoCodec.H264, EncodeDevice.CPU, "libx264", "-crf"),
        (VideoCodec.HEVC, EncodeDevice.CPU, "libx265", "-crf"),
    ],
)
def test_encoder_table(codec, device, encoder, quality_flag):
    params = VideoEncodeParams(render_id=1, codec=codec, device=device, quality=18, output_name="clip.mp4")
    command = VideoEncode().build_command(params, "exr")
    assert command[command.index("-c:v") + 1] == encoder
    assert command[command.index(quality_flag) + 1] == "18"
    assert "/work/in/frames/%06d.exr" in command and command[-1] == "/work/out/clip.mp4"
