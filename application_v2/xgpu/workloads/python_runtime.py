"""The Python environment of an AI workload on a native node (no Docker).

A Docker node runs AI scripts in ``XGPU_INFERENCE_IMAGE``, which brings Python and the packages.
A native node (e.g. the desktop app on Windows) has no image, so the assignment says what the
image would have had: the Python version (chosen per job from ``XGPU_PYTHON_VERSIONS``), torch
and the packages. The agent builds one venv per distinct runtime with uv, caches it, and runs
the script with its interpreter; a Docker agent ignores it.

Keep ``AI_PACKAGES`` and ``TORCH_VERSION`` in step with xgpu-agent ``images/inference``.
"""

from __future__ import annotations

from xgpu.config import get_settings
from xgpu.workloads.base import WorkloadError

TORCH_VERSION = "2.5.1"  # the base of images/inference; its CUDA wheels still cover Maxwell (sm_50)
AI_PACKAGES: tuple[str, ...] = (
    "transformers==4.46.3",
    "tokenizers==0.20.3",
    "diffusers==0.31.0",
    "accelerate==1.1.1",
    "sentencepiece==0.2.0",
    "protobuf==5.28.3",
    "safetensors==0.4.5",
    "pillow==11.0.0",
    "peft==0.13.2",
    "bitsandbytes==0.44.1",
)


def python_choices() -> tuple[str, ...]:
    return get_settings().python_versions


def check_python_version(version: str | None) -> None:
    """At submission: the version must be one the operator allows (None: the default)."""
    if version is not None and version not in python_choices():
        allowed = ", ".join(python_choices())
        raise WorkloadError(f"Python {version} is not offered; choose one of: {allowed}")


def python_runtime(version: str | None) -> dict:
    """``Assignment.python``: what a native agent installs before it runs the script."""
    return {
        "version": version or python_choices()[0],
        "torch": TORCH_VERSION,
        "packages": list(AI_PACKAGES),
    }


def with_python_choices(schema: dict) -> dict:
    """The params JSON schema with the ``python`` param as a select of the offered versions."""
    properties = schema.get("properties", {})
    if "python" in properties:
        properties["python"] = {
            "title": "Python",
            "type": "string",
            "enum": list(python_choices()),
            "default": python_choices()[0],
            "description": properties["python"].get("description", ""),
        }
    return schema
