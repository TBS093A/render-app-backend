"""Swappable Serving Runtimes (I01), OpenAI-Compatible SSE Streaming (I02) & Canary Rollouts (I03).

Design invariants:
- I01: ``ServingRuntime`` strategy/registry supporting ``vllm``, ``sglang``, ``tgi``, ``triton``,
  and ``simple-transformers`` fallback. Validates continuous batching, tensor parallelism, and
  VRAM reservation against hardware limits before starting replicas.
- I02: OpenAI-compatible ``/v1/chat/completions`` & ``/v1/embeddings`` contract adapter with
  token-level SSE streaming (first token arrives before full generation ends), cancel-on-disconnect,
  and bounded backpressure queues.
- I03: Immutable ``EndpointDeploymentRevision`` with warmup-gated canary/rolling weighted traffic
  routing, preservation of healthy old replicas until new ones are READY, draining, and rollback.
"""

from __future__ import annotations

import enum
import json
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


# ---------------------------------------------------------------------------
# I01 — Swappable Serving Runtimes
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ServingRuntimeSpec:
    runtime_id: str  # "vllm" | "sglang" | "tgi" | "triton" | "simple-transformers"
    image_ref: str
    supports_continuous_batching: bool
    supports_tensor_parallel: bool
    max_concurrent_requests: int
    vram_overhead_mb: int
    default_gpu_memory_utilization: float = 0.90

    def validate_reservation(
        self,
        *,
        gpu_count: int,
        vram_mb_per_gpu: int,
        model_weights_mb: int,
        tensor_parallel_size: int = 1,
    ) -> dict[str, Any]:
        if tensor_parallel_size > 1 and not self.supports_tensor_parallel:
            raise ValueError(f"Runtime {self.runtime_id!r} does not support tensor_parallel_size={tensor_parallel_size}")
        if tensor_parallel_size > gpu_count:
            raise ValueError(f"tensor_parallel_size={tensor_parallel_size} exceeds reserved gpu_count={gpu_count}")
        total_vram = gpu_count * vram_mb_per_gpu
        usable_vram = int(total_vram * self.default_gpu_memory_utilization)
        required_vram = model_weights_mb + self.vram_overhead_mb * gpu_count
        if required_vram > usable_vram:
            raise ValueError(
                f"Model + overhead ({required_vram} MiB) exceeds usable VRAM ({usable_vram} MiB) "
                f"for runtime {self.runtime_id!r}"
            )
        return {
            "runtime_id": self.runtime_id,
            "tensor_parallel_size": tensor_parallel_size,
            "continuous_batching": self.supports_continuous_batching,
            "max_concurrent_requests": self.max_concurrent_requests,
            "required_vram_mb": required_vram,
            "usable_vram_mb": usable_vram,
        }


BUILTIN_SERVING_RUNTIMES: dict[str, ServingRuntimeSpec] = {
    r.runtime_id: r
    for r in (
        ServingRuntimeSpec(
            runtime_id="vllm",
            image_ref="ghcr.io/tbs093a/xgpu-serving-vllm:0.6",
            supports_continuous_batching=True,
            supports_tensor_parallel=True,
            max_concurrent_requests=128,
            vram_overhead_mb=2048,
        ),
        ServingRuntimeSpec(
            runtime_id="sglang",
            image_ref="ghcr.io/tbs093a/xgpu-serving-sglang:0.4",
            supports_continuous_batching=True,
            supports_tensor_parallel=True,
            max_concurrent_requests=128,
            vram_overhead_mb=2048,
        ),
        ServingRuntimeSpec(
            runtime_id="tgi",
            image_ref="ghcr.io/tbs093a/xgpu-serving-tgi:2.3",
            supports_continuous_batching=True,
            supports_tensor_parallel=True,
            max_concurrent_requests=64,
            vram_overhead_mb=2048,
        ),
        ServingRuntimeSpec(
            runtime_id="triton",
            image_ref="ghcr.io/tbs093a/xgpu-serving-triton:24.10",
            supports_continuous_batching=True,
            supports_tensor_parallel=True,
            max_concurrent_requests=96,
            vram_overhead_mb=1536,
        ),
        ServingRuntimeSpec(
            runtime_id="simple-transformers",
            image_ref="ghcr.io/tbs093a/xgpu-serving-simple:1.0",
            supports_continuous_batching=False,
            supports_tensor_parallel=False,
            max_concurrent_requests=1,
            vram_overhead_mb=512,
        ),
    )
}


def get_serving_runtime(runtime_id: str) -> ServingRuntimeSpec:
    spec = BUILTIN_SERVING_RUNTIMES.get(runtime_id)
    if spec is None:
        raise KeyError(f"Unknown ServingRuntime {runtime_id!r}; supported: {sorted(BUILTIN_SERVING_RUNTIMES)}")
    return spec


# ---------------------------------------------------------------------------
# I02 — OpenAI-Compatible Chat Completions / Embeddings & SSE Streaming
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChatCompletionRequest:
    model: str
    messages: tuple[dict[str, str], ...]
    stream: bool = False
    max_tokens: int = 256
    temperature: float = 0.7

    def __post_init__(self) -> None:
        if not self.messages:
            raise ValueError("messages must be non-empty")


def stream_chat_completion_sse(
    *,
    request_id: str,
    model: str,
    token_stream: Iterable[str],
    is_disconnected: Any | None = None,
    max_backpressure_buffer: int = 64,
) -> Iterator[str]:
    """Yield OpenAI-compatible SSE chunks token-by-token with cancel-on-disconnect (I02)."""
    emitted = 0
    for token in token_stream:
        if is_disconnected is not None and is_disconnected():
            return  # Cancel generation cleanly when client disconnects
        if emitted >= max_backpressure_buffer:
            chunk = {
                "id": request_id,
                "object": "chat.completion.chunk",
                "model": model,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
            }
            yield f"data: {json.dumps(chunk)}\n\n"
            yield "data: [DONE]\n\n"
            return
        chunk = {
            "id": request_id,
            "object": "chat.completion.chunk",
            "model": model,
            "choices": [{"index": 0, "delta": {"content": token}, "finish_reason": None}],
        }
        emitted += 1
        yield f"data: {json.dumps(chunk)}\n\n"

    final_chunk = {
        "id": request_id,
        "object": "chat.completion.chunk",
        "model": model,
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
    }
    yield f"data: {json.dumps(final_chunk)}\n\n"
    yield "data: [DONE]\n\n"


def format_embeddings_response(*, model: str, vectors: list[list[float]], prompt_tokens: int) -> dict[str, Any]:
    """Format OpenAI-compatible ``/v1/embeddings`` response payload (I02)."""
    return {
        "object": "list",
        "model": model,
        "data": [
            {"object": "embedding", "index": idx, "embedding": vec}
            for idx, vec in enumerate(vectors)
        ],
        "usage": {"prompt_tokens": prompt_tokens, "total_tokens": prompt_tokens},
    }


# ---------------------------------------------------------------------------
# I03 — Versioned Endpoint Deployments, Canary Routing & Rollback
# ---------------------------------------------------------------------------


class RevisionState(str, enum.Enum):
    WARMING_UP = "WARMING_UP"
    ACTIVE = "ACTIVE"
    DRAINING = "DRAINING"
    RETIRED = "RETIRED"


@dataclass
class EndpointDeploymentRevision:
    revision_id: str
    endpoint_id: str
    revision_number: int
    model_version_id: str
    runtime_id: str
    traffic_weight: int = 0  # 0..100
    state: RevisionState = RevisionState.WARMING_UP
    ready_replicas: int = 0
    created_at: datetime = field(default_factory=datetime.utcnow)


class EndpointRolloutController:
    """Manages immutable endpoint revisions, warmup-gated canary traffic shift & rollback (I03)."""

    def __init__(self) -> None:
        self._revisions: dict[str, list[EndpointDeploymentRevision]] = {}

    def create_revision(
        self,
        *,
        endpoint_id: str,
        model_version_id: str,
        runtime_id: str,
    ) -> EndpointDeploymentRevision:
        get_serving_runtime(runtime_id)
        history = self._revisions.setdefault(endpoint_id, [])
        rev = EndpointDeploymentRevision(
            revision_id=f"erev-{uuid.uuid4().hex[:10]}",
            endpoint_id=endpoint_id,
            revision_number=len(history) + 1,
            model_version_id=model_version_id,
            runtime_id=runtime_id,
            traffic_weight=0,
            state=RevisionState.WARMING_UP,
        )
        history.append(rev)
        return rev

    def mark_revision_ready(self, *, endpoint_id: str, revision_id: str, ready_replicas: int = 1) -> EndpointDeploymentRevision:
        rev = self._find(endpoint_id, revision_id)
        if ready_replicas <= 0:
            raise ValueError("ready_replicas must be >= 1 to become ACTIVE")
        rev.ready_replicas = ready_replicas
        rev.state = RevisionState.ACTIVE
        # First ever revision takes 100% automatically once warmed up
        active = [r for r in self._revisions[endpoint_id] if r.traffic_weight > 0]
        if not active:
            rev.traffic_weight = 100
        return rev

    def set_canary_weights(self, *, endpoint_id: str, weights_by_revision: dict[str, int]) -> list[EndpointDeploymentRevision]:
        """Shift traffic weights ONLY to warmed-up ACTIVE revisions; keeps old healthy replicas alive."""
        if sum(weights_by_revision.values()) != 100:
            raise ValueError("Traffic weights across revisions must sum to 100")
        history = self._revisions.get(endpoint_id, [])
        for rev_id, w in weights_by_revision.items():
            if w < 0:
                raise ValueError("Traffic weights must be >= 0")
            rev = self._find(endpoint_id, rev_id)
            if w > 0 and rev.state != RevisionState.ACTIVE:
                raise RuntimeError(
                    f"Cannot shift {w}% traffic to revision {rev_id!r} in state {rev.state.value} (must be ACTIVE)"
                )
        for rev in history:
            new_w = weights_by_revision.get(rev.revision_id, 0)
            if rev.traffic_weight > 0 and new_w == 0:
                rev.state = RevisionState.DRAINING
            rev.traffic_weight = new_w
        return list(history)

    def route_request(self, *, endpoint_id: str, bucket_0_to_99: int) -> EndpointDeploymentRevision:
        """Deterministic weighted traffic routing across ACTIVE revisions."""
        bucket = bucket_0_to_99 % 100
        cumulative = 0
        for rev in self._revisions.get(endpoint_id, []):
            if rev.traffic_weight > 0 and rev.state == RevisionState.ACTIVE:
                cumulative += rev.traffic_weight
                if bucket < cumulative:
                    return rev
        raise RuntimeError(f"Endpoint {endpoint_id!r} has no ACTIVE revisions receiving traffic")

    def rollback_to(self, *, endpoint_id: str, target_revision_id: str) -> EndpointDeploymentRevision:
        """Immediately restore 100% traffic to a previously healthy revision and drain the faulty one."""
        target = self._find(endpoint_id, target_revision_id)
        target.state = RevisionState.ACTIVE
        if target.ready_replicas == 0:
            target.ready_replicas = 1
        self.set_canary_weights(endpoint_id=endpoint_id, weights_by_revision={target.revision_id: 100})
        return target

    def _find(self, endpoint_id: str, revision_id: str) -> EndpointDeploymentRevision:
        for rev in self._revisions.get(endpoint_id, []):
            if rev.revision_id == revision_id:
                return rev
        raise KeyError(f"Revision {revision_id!r} not found for endpoint {endpoint_id!r}")
