"""Importing this package registers the built-in workload types."""

from xgpu.workloads import blender_render, blender_synthetic, video_encode  # noqa: F401
from xgpu.workloads.base import all_workloads, get_workload, register  # noqa: F401
