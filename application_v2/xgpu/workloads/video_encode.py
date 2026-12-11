"""Video from the frames of a render (ffmpeg): the step after blender-render.

One task: the frames stored under the render's prefix (frozen at submission) are downloaded in
order as /work/in/frames/000001.<ext>, ... and encoded with NVENC on the node's GPU or on its CPU:

    ffmpeg -framerate 24 -i /work/in/frames/%06d.png -c:v h264_nvenc -cq 20 ... /work/out/video.mp4

The video lands in the render's ``video/`` folder, so it is listed with the render's files.
"""

from __future__ import annotations

import enum
import posixpath

from pydantic import BaseModel, Field

from xgpu.authz.policy import can_edit
from xgpu.catalog.models import ThreeDRender
from xgpu.config import get_settings
from xgpu.workloads.base import (
    WORK_IN,
    WORK_OUT,
    Assignment,
    AssignmentContext,
    GroupSpec,
    Requirements,
    TaskSpec,
    Workload,
    WorkloadError,
    frame_progress,
    register,
    upload_outputs,
)

FRAME_EXTENSIONS = {"png", "jpg", "jpeg", "exr", "tif", "tiff"}
MAX_FRAMES = 100_000
VIDEO_FOLDER = "video/"


class VideoCodec(str, enum.Enum):
    H264 = "H264"
    HEVC = "HEVC"


class EncodeDevice(str, enum.Enum):
    NVENC = "NVENC"
    CPU = "CPU"


# (codec, device) -> ffmpeg encoder and its constant-quality arguments for quality q (0 best .. 51).
ENCODERS = {
    (VideoCodec.H264, EncodeDevice.NVENC): ("h264_nvenc", lambda q: ["-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0"]),
    (VideoCodec.HEVC, EncodeDevice.NVENC): ("hevc_nvenc", lambda q: ["-preset", "p5", "-rc", "vbr", "-cq", q, "-b:v", "0"]),
    (VideoCodec.H264, EncodeDevice.CPU): ("libx264", lambda q: ["-preset", "medium", "-crf", q]),
    (VideoCodec.HEVC, EncodeDevice.CPU): ("libx265", lambda q: ["-preset", "medium", "-crf", q]),
}  # fmt: skip


class VideoEncodeParams(BaseModel):
    render_id: int
    fps: int = Field(default=24, ge=1, le=240)
    codec: VideoCodec = VideoCodec.H264
    device: EncodeDevice = EncodeDevice.NVENC
    quality: int = Field(default=20, ge=0, le=51, description="Constant quality: 0 best, 51 worst.")
    output_name: str = Field(default="video", min_length=1, max_length=100, pattern=r"^[A-Za-z0-9_.-]+$")


def render_frames(keys: list[str], prefix: str) -> list[str]:
    """Image files directly in the render (not in sub-folders such as video/), in name order."""
    frames = []
    for key in keys:
        name = key[len(prefix) :]
        if "/" in name:
            continue
        if posixpath.splitext(name)[1].lstrip(".").lower() in FRAME_EXTENSIONS:
            frames.append(key)
    return sorted(frames)


def extension(key: str) -> str:
    return posixpath.splitext(key)[1].lstrip(".").lower()


class VideoEncode(Workload):
    name = "video-encode"
    params_model = VideoEncodeParams
    description = "Encode the frames of a render into an MP4 video (NVENC on the node's GPU, or CPU)."
    chains_from = {"blender-render": {"render_id": "render_id"}}

    def validate(self, db, user, raw_params):
        params: VideoEncodeParams = super().validate(db, user, raw_params)
        render = self._render(db, params)
        if not can_edit(user, render):  # the video is written into the render's folder
            raise WorkloadError("Only the owner of a render can add a video to it", status_code=403)
        return params

    @staticmethod
    def _render(db, params: VideoEncodeParams) -> ThreeDRender:
        render = db.query(ThreeDRender).filter(ThreeDRender.id == params.render_id).first()
        if not render:
            raise WorkloadError("Render not found", status_code=404)
        if not render.storage_prefix:
            raise WorkloadError("This render has no stored files")
        return render

    def resolve(self, db, params: VideoEncodeParams, storage) -> dict:
        from xgpu.workloads.outputs import read_published_manifest_by_ids

        render = self._render(db, params)
        prefix = render.storage_prefix
        frames: list[str] = []
        if render.job_id:
            manifest = read_published_manifest_by_ids(storage, render.user_id, render.job_id)
            if manifest and manifest["files"]:
                frames = sorted(
                    entry["key"]
                    for entry in manifest["files"]
                    if "/" not in entry["name"]
                    and posixpath.splitext(entry["name"])[1].lstrip(".").lower() in FRAME_EXTENSIONS
                )
        if not frames:
            frames = render_frames(storage.list(prefix), prefix)
        if not frames:
            raise WorkloadError("The render has no frames to encode")
        if len(frames) > MAX_FRAMES:
            raise WorkloadError(f"At most {MAX_FRAMES} frames per video")
        if len({extension(key) for key in frames}) > 1:
            raise WorkloadError("The render mixes image formats; encode needs one format")
        return {"_frames": frames, "_output_prefix": prefix + VIDEO_FOLDER}

    def requirements(self, params: VideoEncodeParams) -> Requirements:
        return Requirements(gpu=params.device == EncodeDevice.NVENC)

    def plan(self, params: VideoEncodeParams, resolved=None) -> list[GroupSpec]:
        return [GroupSpec(tasks=[TaskSpec(spec={})])]

    @staticmethod
    def output_file(params: VideoEncodeParams) -> str:
        return f"{params.output_name.removesuffix('.mp4')}.mp4"

    def build_command(self, params: VideoEncodeParams, frame_extension: str) -> list[str]:
        encoder, quality_args = ENCODERS[(params.codec, params.device)]
        command = [
            "ffmpeg", "-hide_banner", "-nostats", "-progress", "pipe:1", "-y",
            "-framerate", str(params.fps), "-start_number", "1",
            "-i", f"{WORK_IN}/frames/%06d.{frame_extension}",
            "-c:v", encoder, *quality_args(str(params.quality)),
            "-pix_fmt", "yuv420p", "-movflags", "+faststart",
        ]  # fmt: skip
        if params.codec == VideoCodec.HEVC:
            command += ["-tag:v", "hvc1"]  # plays in browsers and QuickTime
        return command + [f"{WORK_OUT}/{self.output_file(params)}"]

    def build_assignment(self, ctx: AssignmentContext) -> Assignment:
        params: VideoEncodeParams = self.parse(ctx.job.params)
        frames: list[str] = ctx.job.params["_frames"]
        frame_extension = extension(frames[0])
        return Assignment(
            image=get_settings().ffmpeg_image,
            command=self.build_command(params, frame_extension),
            inputs=[
                {"url": ctx.storage.presign_get(key), "path": f"{WORK_IN}/frames/{index:06d}.{frame_extension}"}
                for index, key in enumerate(frames, start=1)
            ],
            outputs=upload_outputs(ctx.storage, self.output_prefix(ctx.job)),
            progress=frame_progress(r"^frame=(\d+)", 1, len(frames)),
        )

    def output_prefix(self, job) -> str:
        return job.params["_output_prefix"]  # the render's video/ folder, fixed at submission

    def finalize(self, db, storage, job) -> dict:
        from xgpu.jobs.domain import AttemptStatus
        from xgpu.workloads.outputs import append_published_manifest_entry, resolve_task_output_key

        params: VideoEncodeParams = self.parse(job.params)
        out_file = self.output_file(params)
        work_task = next((t for t in job.tasks if not t.is_check), None)
        winner = (
            next((a for a in reversed(work_task.attempt_list) if a.status == AttemptStatus.SUCCEEDED), None)
            if work_task is not None
            else None
        )
        canonical_key = self.output_prefix(job) + out_file
        src_key = (
            resolve_task_output_key(storage, self.output_prefix(job), work_task, out_file)
            if work_task is not None
            else canonical_key
        )
        if src_key != canonical_key:
            storage.copy(src_key, canonical_key)

        render = self._render(db, params)
        if render.job_id:
            append_published_manifest_entry(
                storage,
                render.user_id,
                render.job_id,
                name=f"{VIDEO_FOLDER}{out_file}",
                key=canonical_key,
                attempt_id=winner.id if winner is not None else None,
                task_id=work_task.id if work_task is not None else None,
            )
        return {
            "render_id": params.render_id,
            "video": canonical_key,
            "frames": len(job.params["_frames"]),
        }


register(VideoEncode())
