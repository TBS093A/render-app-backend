"""RedisStreamsBus against a real Redis; skipped unless TEST_REDIS_URL is set."""

import asyncio
import os
import uuid

import pytest

from xgpu.events.bus import RedisStreamsBus

REDIS_URL = os.getenv("TEST_REDIS_URL")
pytestmark = pytest.mark.skipif(not REDIS_URL, reason="TEST_REDIS_URL not set")


def test_subscriber_gets_events_published_after_subscribing_only():
    bus = RedisStreamsBus(REDIS_URL)
    topic = f"test.{uuid.uuid4()}"
    bus.publish(topic, {"type": "before"})

    async def scenario():
        subscription = bus.subscribe(topic)
        bus.publish(topic, {"type": "first", "n": 1})
        bus.publish(topic, {"type": "second", "n": 2})
        received = [await asyncio.wait_for(subscription.__anext__(), 5) for _ in range(2)]
        subscription.close()
        return received

    received = asyncio.run(scenario())
    assert [event["type"] for event in received] == ["first", "second"]


def test_subscribing_to_a_new_stream_starts_from_the_beginning():
    bus = RedisStreamsBus(REDIS_URL)
    topic = f"test.{uuid.uuid4()}"

    async def scenario():
        subscription = bus.subscribe(topic)  # stream does not exist yet
        bus.publish(topic, {"type": "only"})
        event = await asyncio.wait_for(subscription.__anext__(), 5)
        subscription.close()
        return event

    assert asyncio.run(scenario())["type"] == "only"
