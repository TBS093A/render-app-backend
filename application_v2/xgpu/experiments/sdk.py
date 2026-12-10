"""Lightweight Training SDK & Framework Callback Adapter with Non-Blocking Offline Spool (Stage T1: M03).

Design invariants:
- Zero third-party runtime dependencies: works inside air-gapped GPU training containers communicating
  via agent-relay or HTTP sink.
- Network outages NEVER block training steps: events spool locally in FIFO order and flush cleanly
  on reconnect.
- Compatible with PyTorch / HuggingFace Transformers Trainer callbacks without relying on brittle
  stdout parsing (while legacy Progress stdout stays supported).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any


@dataclass(frozen=True)
class SdkEvent:
    kind: str  # "metric" | "artifact" | "checkpoint"
    run_id: str
    payload: dict[str, Any]
    recorded_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class XgpuRunClient:
    """Non-blocking Python Training SDK with offline FIFO spool and agent-relay flush (M03)."""

    def __init__(
        self,
        *,
        run_id: str,
        relay_send: Callable[[list[SdkEvent]], bool],
        rank: int = 0,
        max_spool_items: int = 50_000,
    ) -> None:
        self.run_id = run_id
        self.rank = rank
        self._relay_send = relay_send
        self._spool: deque[SdkEvent] = deque()
        self._max_spool_items = max(1, max_spool_items)
        self.dropped_events = 0

    @property
    def buffered_count(self) -> int:
        return len(self._spool)

    def _enqueue(self, event: SdkEvent) -> None:
        if len(self._spool) >= self._max_spool_items:
            self._spool.popleft()
            self.dropped_events += 1
        self._spool.append(event)

    def report_metric(self, name: str, value: float, *, step: int, rank: int | None = None) -> None:
        self._enqueue(
            SdkEvent(
                kind="metric",
                run_id=self.run_id,
                payload={"name": name, "value": float(value), "step": int(step), "rank": self.rank if rank is None else int(rank)},
            )
        )

    def report_artifact(self, name: str, uri: str, *, digest: str, metadata: dict[str, Any] | None = None) -> None:
        self._enqueue(
            SdkEvent(
                kind="artifact",
                run_id=self.run_id,
                payload={"name": name, "uri": uri, "digest": digest, "metadata": dict(metadata or {})},
            )
        )

    def report_checkpoint(self, generation: int, manifest_uri: str, *, step: int, digest: str) -> None:
        self._enqueue(
            SdkEvent(
                kind="checkpoint",
                run_id=self.run_id,
                payload={"generation": int(generation), "manifest_uri": manifest_uri, "step": int(step), "digest": digest},
            )
        )

    def flush(self, *, batch_size: int = 500) -> int:
        """Attempt non-blocking FIFO flush to agent relay; preserves spool intact if relay is offline."""
        flushed = 0
        while self._spool:
            batch = [self._spool[i] for i in range(min(batch_size, len(self._spool)))]
            try:
                ok = bool(self._relay_send(batch))
            except Exception:
                ok = False
            if not ok:
                break
            for _ in range(len(batch)):
                self._spool.popleft()
            flushed += len(batch)
        return flushed


class XgpuTrainerCallback:
    """Drop-in callback compatible with HuggingFace Transformers & PyTorch training loops (M03)."""

    def __init__(self, client: XgpuRunClient) -> None:
        self.client = client

    def on_log(self, *, step: int, logs: dict[str, Any]) -> int:
        for key, val in logs.items():
            if isinstance(val, (int, float)):
                self.client.report_metric(key, float(val), step=step)
        return self.client.flush()

    def on_save(self, *, step: int, generation: int, manifest_uri: str, digest: str) -> int:
        self.client.report_checkpoint(generation, manifest_uri, step=step, digest=digest)
        return self.client.flush()
