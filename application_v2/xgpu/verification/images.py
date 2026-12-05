"""Comparing two renders of the same frame.

Renders of one scene on different hardware are not bit-identical (Cycles noise, GPU vs CPU
floating point), so frames are compared by their mean absolute difference: an honest re-render
stays well below the tolerance, a fake or wrong frame (other scene, black, noise) is far above it.
"""

from __future__ import annotations

import io

TOLERANCE = 0.02  # mean absolute difference, share of the full 0..255 range


def mean_difference(first: bytes, second: bytes) -> float:
    """0 (identical) .. 1 (inverted); 1.0 as well when the sizes differ."""
    from PIL import Image, ImageChops, ImageStat

    with Image.open(io.BytesIO(first)) as a, Image.open(io.BytesIO(second)) as b:
        a, b = a.convert("RGB"), b.convert("RGB")
        if a.size != b.size:
            return 1.0
        channels = ImageStat.Stat(ImageChops.difference(a, b)).mean
    return sum(channels) / len(channels) / 255.0


def disagreement(first: bytes, second: bytes, tolerance: float = TOLERANCE) -> str | None:
    difference = mean_difference(first, second)
    if difference <= tolerance:
        return None
    return f"frames differ by {difference:.1%} (tolerance {tolerance:.0%})"
