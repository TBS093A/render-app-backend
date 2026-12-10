"""Bounded FIFO telemetry buffer with explicit overflow metering for short network outages (OBS02).

Honors the design contract: buffers up to ``max_items`` / ``max_bytes`` during transient upstream
outages, flushes in order on reconnect, and explicitly counts dropped items on overflow (never
promising impossible ``exactly-once`` delivery over lossy host links).
"""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class BufferFlushStats:
    flushed: int
    remaining: int
    dropped_total: int


class BoundedTelemetryBuffer:
    def __init__(self, *, max_items: int = 1000, max_bytes: int = 2 * 1024 * 1024, stream: str = "metrics") -> None:
        if max_items < 1 or max_bytes < 64:
            raise ValueError("Invalid buffer bounds")
        self.max_items = max_items
        self.max_bytes = max_bytes
        self.stream = stream
        self._items: deque[tuple[int, dict[str, Any]]] = deque()
        self._bytes = 0
        self.dropped_count = 0

    def __len__(self) -> int:
        return len(self._items)

    @property
    def size_bytes(self) -> int:
        return self._bytes

    def push(self, item: dict[str, Any]) -> bool:
        """Append ``item``, evicting oldest entries if bounds are exceeded. Returns False if overflow occurred."""
        from xgpu.observability import telemetry_buffer_dropped

        encoded_len = len(json.dumps(item, default=str).encode("utf-8"))
        if encoded_len > self.max_bytes:
            self.dropped_count += 1
            telemetry_buffer_dropped.labels(stream=self.stream).inc()
            return False

        overflowed = False
        while self._items and (len(self._items) >= self.max_items or self._bytes + encoded_len > self.max_bytes):
            old_len, _ = self._items.popleft()
            self._bytes -= old_len
            self.dropped_count += 1
            telemetry_buffer_dropped.labels(stream=self.stream).inc()
            overflowed = True

        self._items.append((encoded_len, item))
        self._bytes += encoded_len
        return not overflowed

    def flush(self, sink: Callable[[dict[str, Any]], bool]) -> BufferFlushStats:
        """Drain buffered items into ``sink`` until empty or ``sink`` returns False (still offline)."""
        flushed = 0
        while self._items:
            size, item = self._items[0]
            if not sink(item):
                break
            self._items.popleft()
            self._bytes -= size
            flushed += 1
        return BufferFlushStats(flushed=flushed, remaining=len(self._items), dropped_total=self.dropped_count)
