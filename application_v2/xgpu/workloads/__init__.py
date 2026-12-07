"""Importing this package registers the built-in workload types.

Registration order is the order of GET /workloads (the first is the job form's default).
"""

from xgpu.workloads import (  # noqa: F401, I001 - registration order
    blender_render,
    gltf_preview,
    blender_synthetic,
    video_encode,
    batch_inference,
    image_generation,
    lora_finetune,
    pytorch_ddp,
    container_batch,
    ci_runner,
    photogrammetry,
    inference_server,
)
from xgpu.workloads.base import all_workloads, get_workload, register  # noqa: F401
