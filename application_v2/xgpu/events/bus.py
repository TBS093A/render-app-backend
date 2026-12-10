"""Event bus port with two adapters (ports & adapters).

- ``RedisStreamsBus``: production; every API replica reads the same Redis streams, so websocket
  subscribers get events no matter which replica produced them.
- ``InMemoryBus``: single process (tests, local runs without Redis).

``publish`` is synchronous (called from worker threads by the outbox relay). ``subscribe``
registers the subscription immediately and returns an async iterator, so a caller can subscribe
first and then send a snapshot without missing events published in between.
"""

from __future__ import annotations

import asyncio
import json
import threading
from typing import Protocol


class Subscription(Protocol):
    def __aiter__(self) -> Subscription: ...

    async def __anext__(self) -> dict: ...

    def close(self) -> None: ...


class EventBus(Protocol):
    def publish(self, topic: str, payload: dict) -> None: ...

    def subscribe(self, topic: str) -> Subscription: ...

    def ping(self) -> None: ...


class _MemorySubscription:
    def __init__(self, bus: InMemoryBus, topic: str) -> None:
        self._bus = bus
        self._topic = topic
        self._loop = asyncio.get_running_loop()
        self._queue: asyncio.Queue = asyncio.Queue()
        self._closed = False

    def deliver(self, payload: dict) -> None:
        self._loop.call_soon_threadsafe(self._queue.put_nowait, payload)

    def __aiter__(self) -> _MemorySubscription:
        return self

    async def __anext__(self) -> dict:
        if self._closed:
            raise StopAsyncIteration
        return await self._queue.get()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            self._bus._remove(self._topic, self)


class InMemoryBus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[str, list[_MemorySubscription]] = {}
        self.history: list[tuple[str, dict]] = []

    def publish(self, topic: str, payload: dict) -> None:
        with self._lock:
            self.history.append((topic, payload))
            subscribers = list(self._subscribers.get(topic, []))
        for subscription in subscribers:
            subscription.deliver(payload)

    def subscribe(self, topic: str) -> _MemorySubscription:
        subscription = _MemorySubscription(self, topic)
        with self._lock:
            self._subscribers.setdefault(topic, []).append(subscription)
        return subscription

    def _remove(self, topic: str, subscription: _MemorySubscription) -> None:
        with self._lock:
            subscribers = self._subscribers.get(topic, [])
            if subscription in subscribers:
                subscribers.remove(subscription)

    def ping(self) -> None:
        return None


class _RedisSubscription:
    def __init__(self, client, stream: str) -> None:
        self._client = client
        self._stream = stream
        # Start right after the newest existing entry ("0-0" when the stream does not exist yet).
        newest = client.xrevrange(stream, count=1)
        self._last_id = newest[0][0] if newest else "0-0"
        self._buffer: list[dict] = []
        self._closed = False

    def __aiter__(self) -> _RedisSubscription:
        return self

    async def __anext__(self) -> dict:
        while not self._buffer:
            if self._closed:
                raise StopAsyncIteration
            # redis-py 4.0 has no asyncio client: run the blocking read in a thread
            result = await asyncio.to_thread(self._client.xread, {self._stream: self._last_id}, None, 1000)
            for _stream, entries in result or []:
                for entry_id, fields in entries:
                    self._last_id = entry_id
                    raw = fields.get(b"data") or fields.get("data")
                    self._buffer.append(json.loads(raw))
        return self._buffer.pop(0)

    def close(self) -> None:
        self._closed = True


class RedisStreamsBus:
    STREAM_PREFIX = "xgpu:events:"

    def __init__(self, redis_url: str, maxlen: int = 1000) -> None:
        import redis

        self._redis = redis.from_url(redis_url)
        self._maxlen = maxlen

    def publish(self, topic: str, payload: dict) -> None:
        self._redis.xadd(
            self.STREAM_PREFIX + topic, {"data": json.dumps(payload, default=str)}, maxlen=self._maxlen, approximate=True
        )

    def subscribe(self, topic: str) -> _RedisSubscription:
        return _RedisSubscription(self._redis, self.STREAM_PREFIX + topic)

    def ping(self) -> None:
        if not self._redis.ping():
            raise RuntimeError("Redis PING returned falsy response")


def build_bus(backend: str, redis_url: str) -> EventBus:
    if backend == "memory":
        return InMemoryBus()
    if backend == "redis":
        return RedisStreamsBus(redis_url)
    raise ValueError(f"Unknown XGPU_EVENT_BUS backend: {backend}")
