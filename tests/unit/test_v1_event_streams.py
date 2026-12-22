"""Bounded event streams, backpressure and cursor resynchronization (24.5)."""

from __future__ import annotations

import asyncio
import time
from uuid import UUID, uuid4

import pytest
from pydantic import JsonValue

from yantra.core.events import (
    ExecutionEvent,
    RunCompletedEvent,
    RunStartedEvent,
)
from yantra.observability.streams import (
    CursorExpired,
    DeltaItem,
    DurableItem,
    EventStreamHub,
    Gap,
    InvalidCursor,
    SubscriberLimitError,
    TruncatedEvent,
)


class FakeClock:
    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeSource:
    def __init__(self, events: list[ExecutionEvent]) -> None:
        self._events = events

    async def list_events(
        self,
        session_id: UUID,
        *,
        run_id: UUID | None = None,
        after_sequence: int = 0,
    ) -> tuple[ExecutionEvent, ...]:
        return tuple(
            event
            for event in self._events
            if event.session_id == session_id
            and (run_id is None or event.run_id == run_id)
            and event.sequence > after_sequence
        )


def started(
    session_id: UUID,
    run_id: UUID,
    sequence: int,
    *,
    metadata: dict[str, JsonValue] | None = None,
) -> RunStartedEvent:
    return RunStartedEvent(
        session_id=session_id,
        run_id=run_id,
        sequence=sequence,
        metadata=metadata or {},
    )


async def test_slow_subscriber_gap_resync_and_fast_subscriber_unaffected() -> None:
    owner = uuid4()
    run_id = uuid4()
    events: list[ExecutionEvent] = [started(owner, run_id, index) for index in range(1, 201)]
    hub = EventStreamHub(clock=FakeClock(), source=FakeSource(events))
    slow = hub.subscribe(owner, run_id, 0)
    fast = hub.subscribe(owner, run_id, 0)

    # Slow reads two events then stops reading; fast keeps up with every event.
    published: list[DurableItem] = []
    for event in events:
        hub.publish_durable(owner, event)
        fast_item = await fast.__anext__()
        assert isinstance(fast_item, DurableItem)
        published.append(fast_item)
        if event.sequence <= 2:
            slow_item = await slow.__anext__()
            assert isinstance(slow_item, DurableItem)

    assert [item.cursor for item in published] == list(range(1, 201))

    gap = await slow.__anext__()
    assert gap == Gap(cursor=2)
    assert slow.needs_resync
    with pytest.raises(StopAsyncIteration):
        await slow.__anext__()

    replayed = [item async for item in hub.resync(slow, page_size=64)]
    assert all(isinstance(item, DurableItem) for item in replayed)
    durable = [item for item in replayed if isinstance(item, DurableItem)]
    assert [item.cursor for item in durable] == list(range(3, 201))
    assert [item.event["sequence"] for item in durable if isinstance(item.event, dict)] == list(
        range(3, 201)
    )
    assert not slow.needs_resync
    assert slow.cursor == 200

    # Replay consumed bounded pages; the subscription now resumes live.
    hub.publish_durable(owner, started(owner, run_id, 201))
    live = await slow.__anext__()
    assert isinstance(live, DurableItem)
    assert live.cursor == 201


async def test_publisher_never_blocks_on_never_reading_subscriber() -> None:
    owner = uuid4()
    run_id = uuid4()
    events: list[ExecutionEvent] = [started(owner, run_id, index) for index in range(1, 10_001)]
    hub = EventStreamHub(clock=FakeClock())
    subscriber = hub.subscribe(owner, run_id, None)

    begin = time.perf_counter()
    for event in events:
        hub.publish_durable(owner, event)
    elapsed = time.perf_counter() - begin

    assert elapsed < 2.0
    assert subscriber.needs_resync
    gap = await subscriber.__anext__()
    assert gap == Gap(cursor=0)
    assert subscriber.dropped_deltas == 0


async def test_deltas_coalesce_are_bounded_and_dropped_before_durable() -> None:
    owner = uuid4()
    run_id = uuid4()
    clock = FakeClock()
    hub = EventStreamHub(clock=clock)
    subscriber = hub.subscribe(owner, run_id, None)

    hub.publish_delta(owner, run_id, "hel")
    hub.publish_delta(owner, run_id, "lo ")
    hub.publish_delta(owner, run_id, "world")
    clock.advance(0.05)
    item = await subscriber.__anext__()
    assert item == DeltaItem(run_id=run_id, text="hello world")

    # Byte threshold flushes immediately without waiting for the timer.
    hub.publish_delta(owner, run_id, "x" * 4096)
    item = await subscriber.__anext__()
    assert isinstance(item, DeltaItem)
    assert item.text == "x" * 4096

    # Aggregate delta buffer cap drops transient deltas instead of blocking.
    hub.publish_delta(owner, run_id, "y" * 300_000)
    assert subscriber.dropped_deltas >= 1

    # Deltas never enter or evict the bounded durable queue.
    small_hub = EventStreamHub(clock=FakeClock(), queue_events=1)
    small = small_hub.subscribe(owner, run_id, None)
    small_hub.publish_durable(owner, started(owner, run_id, 1))
    small_hub.publish_delta(owner, run_id, "transient")
    durable = await small.__anext__()
    assert isinstance(durable, DurableItem)
    assert durable.cursor == 1

    # Once a slow subscriber overflows, delta publication is dropped, not queued.
    for sequence in range(2, 6):
        small_hub.publish_durable(owner, started(owner, run_id, sequence))
    gap = await small.__anext__()
    assert gap == Gap(cursor=1)
    before = small.dropped_deltas
    small_hub.publish_delta(owner, run_id, "after-gap")
    assert small.dropped_deltas == before + 1


async def test_ninth_subscriber_is_refused_and_owner_is_isolated() -> None:
    owner = uuid4()
    other_owner = uuid4()
    run_id = uuid4()
    hub = EventStreamHub(clock=FakeClock())
    subscriptions = [hub.subscribe(owner, run_id, None) for _ in range(8)]
    with pytest.raises(SubscriberLimitError):
        hub.subscribe(owner, run_id, None)
    other = hub.subscribe(other_owner, run_id, None)

    hub.publish_durable(owner, started(owner, run_id, 1))
    hub.publish_delta(owner, run_id, "secret-delta")
    item = await subscriptions[0].__anext__()
    assert isinstance(item, DurableItem)
    assert item.cursor == 1
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(other.__anext__(), timeout=0.01)

    for subscription in subscriptions:
        subscription.close()
    other.close()
    assert hub.subscriber_count(owner) == 0
    assert hub.subscriber_count(other_owner) == 0


async def test_oversized_event_is_truncated_with_reference() -> None:
    owner = uuid4()
    run_id = uuid4()
    hub = EventStreamHub(clock=FakeClock())
    subscriber = hub.subscribe(owner, run_id, None)
    oversized = RunCompletedEvent(
        session_id=owner,
        run_id=run_id,
        sequence=1,
        output="x" * 40_000,
    )
    hub.publish_durable(owner, oversized)

    item = await subscriber.__anext__()
    assert isinstance(item, DurableItem)
    assert item.cursor == 1
    assert isinstance(item.event, TruncatedEvent)
    assert item.event.event_id == str(oversized.event_id)
    assert item.event.sequence == 1
    assert item.event.type == "run.completed"
    assert item.event.reason == "oversized"
    assert item.event.artifact_ref == str(oversized.event_id)


async def test_cursor_expired_is_explicit_and_invalid_cursors_raise() -> None:
    owner = uuid4()
    run_id = uuid4()
    retained: list[ExecutionEvent] = [started(owner, run_id, sequence) for sequence in range(5, 8)]
    hub = EventStreamHub(clock=FakeClock(), source=FakeSource(retained))
    seeded = hub.subscribe(owner, run_id, None)
    hub.publish_durable(owner, retained[-1])
    seeded.close()

    with pytest.raises(InvalidCursor):
        hub.subscribe(owner, run_id, -1)
    with pytest.raises(InvalidCursor):
        hub.subscribe(owner, run_id, 8)

    subscription = hub.subscribe(owner, run_id, 1)
    gap = await subscription.__anext__()
    assert gap == Gap(cursor=1)
    items = [item async for item in hub.resync(subscription, page_size=2)]
    assert isinstance(items[0], CursorExpired)
    assert items[0].cursor == 1
    cursors = [item.cursor for item in items if isinstance(item, DurableItem)]
    assert cursors == [5, 6, 7]


async def test_redaction_applied_before_delivery() -> None:
    owner = uuid4()
    run_id = uuid4()
    hub = EventStreamHub(clock=FakeClock())
    subscriber = hub.subscribe(owner, run_id, None)
    event = started(
        owner,
        run_id,
        1,
        metadata={
            "api_key": "plain-value",
            "note": "password=hidden-value",
            "nested": {"password": "hunter2", "safe": "visible"},
        },
    )
    hub.publish_durable(owner, event)

    item = await subscriber.__anext__()
    assert isinstance(item, DurableItem)
    assert isinstance(item.event, dict)
    metadata = item.event["metadata"]
    assert isinstance(metadata, dict)
    assert metadata["api_key"] == "[REDACTED]"
    assert metadata["note"] == "password=[REDACTED]"
    nested_value = metadata["nested"]
    assert isinstance(nested_value, dict)
    assert nested_value["password"] == "[REDACTED]"
    assert nested_value["safe"] == "visible"


async def test_cancellation_and_close_free_subscriber_buffers() -> None:
    owner = uuid4()
    run_id = uuid4()
    hub = EventStreamHub(clock=FakeClock())
    subscriber = hub.subscribe(owner, run_id, None)
    hub.publish_delta(owner, run_id, "pending")

    waiter = asyncio.create_task(subscriber.__anext__())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    assert subscriber.closed
    assert hub.subscriber_count(owner) == 0
    await subscriber.aclose()
    assert hub.subscriber_count(owner) == 0

    second = hub.subscribe(owner, run_id, None)
    hub.publish_durable(owner, started(owner, run_id, 1))
    await second.aclose()
    assert second.closed
    assert hub.subscriber_count(owner) == 0
