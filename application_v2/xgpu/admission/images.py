"""SEC08 for jobs: the image an attempt runs is checked at final dispatch, not only plugin operations.

Modes (``XGPU_IMAGE_ADMISSION``):

- ``off``     – no check (development; the default until platform images are digest-pinned).
- ``digest``  – every image must be pinned by ``@sha256:`` (mutable tags are refused).
- ``enforce`` – ``digest``, plus images the user picks (``Workload.user_supplied_image``) need an
  approved, unexpired, unrevoked ``AdmissionDecision`` of the job's project
  (``verify_dispatch_admission``). Personal jobs cannot be admitted for such images.

Checking at dispatch (each time an attempt is handed to a node) means a revocation (CVE advisory)
stops queued and retried work too, not only new submissions.
"""

from __future__ import annotations

import enum
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy.orm import Session

from xgpu.admission.service import verify_dispatch_admission

USER_IMAGE_RUNTIME_PROFILE = "untrusted_workload"


class ImageAdmissionMode(str, enum.Enum):
    OFF = "off"
    DIGEST = "digest"
    ENFORCE = "enforce"

    @classmethod
    def parse(cls, raw: str | None) -> ImageAdmissionMode:
        try:
            return cls((raw or "off").strip().lower())
        except ValueError as exc:
            raise ValueError(f"XGPU_IMAGE_ADMISSION must be one of off, digest, enforce (got {raw!r})") from exc


class ImageAdmissionDenied(Exception):
    """The image may not run; the message is safe to show to the job's owner."""


def image_digest(image: str) -> str | None:
    """``sha256:<hex>`` of a digest-pinned reference, else None (a mutable tag)."""
    _, sep, digest = image.partition("@")
    return digest if sep and digest.startswith("sha256:") else None


def check_image_admission(
    db: Session,
    *,
    mode: ImageAdmissionMode,
    image: str,
    project_id: int | None,
    user_supplied: bool,
    now: datetime | None = None,
) -> None:
    """Raise :class:`ImageAdmissionDenied` when ``image`` may not be dispatched under ``mode``."""
    if mode is ImageAdmissionMode.OFF or not image:
        return
    digest = image_digest(image)
    if digest is None:
        raise ImageAdmissionDenied(f"image {image!r} is not pinned by @sha256 digest (mutable tags are forbidden)")
    if mode is not ImageAdmissionMode.ENFORCE or not user_supplied:
        return
    if project_id is None:
        raise ImageAdmissionDenied(f"image {image!r} needs a project admission decision; submit the job in a project")
    try:
        verify_dispatch_admission(
            db,
            project_id=project_id,
            artifact_digest=digest,
            registry_ref=image,
            runtime_profile=USER_IMAGE_RUNTIME_PROFILE,
            now=now,
        )
    except HTTPException as exc:
        raise ImageAdmissionDenied(str(exc.detail)) from exc
