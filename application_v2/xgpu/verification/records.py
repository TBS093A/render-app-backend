"""Comparing two inference results for the same input (one JSON record each).

GPUs of different models (and GPU vs CPU) do not give bit-identical floats, and a decoded text
may differ by a token where two candidates are almost equally likely, so the comparison has a
tolerance per kind of result: an honest re-run stays within it, a fake or wrong result (another
model, another file, random numbers) does not.
"""

from __future__ import annotations

import difflib
import json
import math

MIN_COSINE = 0.99
MIN_TEXT_SIMILARITY = 0.9
MAX_RECORDS_BYTES = 256 * 1024 * 1024


def cosine(first: list[float], second: list[float]) -> float:
    if len(first) != len(second) or not first:
        return 0.0
    dot = sum(a * b for a, b in zip(first, second))
    norm = math.sqrt(sum(a * a for a in first)) * math.sqrt(sum(b * b for b in second))
    return dot / norm if norm else 0.0


def text_similarity(first: str, second: str) -> float:
    a, b = " ".join(first.split()).lower(), " ".join(second.split()).lower()
    if a == b:
        return 1.0
    return difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()


def disagreement(original: dict, check: dict) -> str | None:
    """None when the two records agree, else what differs."""
    if "embedding" in original:
        similarity = cosine(original["embedding"], check.get("embedding") or [])
        if similarity >= MIN_COSINE:
            return None
        return f"embeddings differ (cosine {similarity:.3f}, minimum {MIN_COSINE})"
    if "text" in original:
        similarity = text_similarity(original["text"], check.get("text") or "")
        return None if similarity >= MIN_TEXT_SIMILARITY else f"texts differ ({similarity:.0%} similar)"
    if "labels" in original:
        top = (original["labels"] or [{}])[0].get("label")
        other = ((check.get("labels") or [{}])[0]).get("label")
        return None if top == other else f"top labels differ ({top!r} vs {other!r})"
    raise ValueError("unknown result record")


def record(data: bytes, index: int) -> dict:
    """The record of item ``index`` in a JSONL file; raises when it is missing."""
    for line in data.decode("utf-8").splitlines():
        if line.strip():
            parsed = json.loads(line)
            if parsed.get("index") == index:
                return parsed
    raise LookupError(f"no result for item {index}")


def compare_stored_records(storage, original_key: str, check_key: str, index: int) -> str | None:
    """``Workload.compare`` for item ``index`` of two JSONL files. A missing file or record raises
    (the verdict is then inconclusive)."""
    original = record(storage.read(original_key, MAX_RECORDS_BYTES), index)
    check = record(storage.read(check_key, MAX_RECORDS_BYTES), index)
    return disagreement(original, check)
