"""Bounded event streams separating durable evidence from lossy deltas.

Durable events are published only after the journal commit and are delivered
through a per-subscriber bounded queue without ever blocking the writer. A
slow subscriber loses its live buffer, receives an explicit :class:`Gap` with
its last delivered durable cursor, and resynchronizes from storage in bounded
pages. Presentation token deltas are coalesced, bounded separately, and
dropped before durable evidence under pressure.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict, deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any, Protocol
from uuid import UUID

from yantra.core.events import ExecutionEvent
from yantra.observability.logging import redact_mapping

SUBSCRIBER_QUEUE_EVENTS: int = 128
MAX_EVENT_BYTES: int = 32 * 1024
MAX_DELTA_BUFFER_BYTES: int = 256 * 1024
DELTA_COALESCE_MS: int = 50
DELTA_COALESCE_BYTES: int = 4 * 1024
MAX_SUBSCRIBERS_PER_OWNER: int = 8
#: Upper bound on remembered per-run head cursors (least recently used evicted).
MAX_TRACKED_RUN_HEADS = 4096
REPLAY_PAGE_SIZE: int = 128
MAX_REPLAY_PAGE_SIZE: int = 256

type EventDocument = dict[str, Any]


@dataclass(frozen=True, slots=True)
class DurableItem:
    """A committed durable event delivered to a subscriber."""

    cursor: int
    event: EventDocument | TruncatedEvent


@dataclass(frozen=True, slots=True)
class DeltaItem:
    """A coalesced, lossy presentation delta."""

    run_id: UUID
    text: str


@dataclass(frozen=True, slots=True)
class Gap:
    """Signals that live durable buffering overflowed at ``cursor``."""

    cursor: int


@dataclass(frozen=True, slots=True)
class CursorExpired:
    """Signals that storage retention no longer holds the requested cursor."""

    cursor: int


@dataclass(frozen=True, slots=True)
class TruncatedEvent:
    """Typed replacement for an oversized durable event.

    The durable event remains in storage unchanged; ``artifact_ref`` points to
    the authorized record (the event id by default) and the presentation
    payload carries only identifying fields.
    """

    event_id: str | None
    sequence: int
    type: str
    reason: str = "oversized"
    artifact_ref: str | None = None


type StreamItem = DurableItem | DeltaItem | Gap | CursorExpired


class InvalidCursor(ValueError):
    """Raised when a requested durable cursor is negative or beyond the head."""

    def __init__(self, cursor: int, reason: str) -> None:
        super().__init__(f"invalid cursor {cursor}: {reason}")
        self.cursor = cursor
        self.reason = reason


class SubscriberLimitError(RuntimeError):
    """Raised when an owner already has the maximum number of subscribers."""


class EventSource(Protocol):
    """Bounded read port used for resynchronization from durable storage."""

    async def list_events(
        self,
        session_id: UUID,
        *,
        run_id: UUID | None = None,
        after_sequence: int = 0,
    ) -> tuple[ExecutionEvent, ...]:
        """Return committed events after ``after_sequence`` in append order."""
        ...


Redactor = Callable[[EventDocument], EventDocument]


class Subscription(AsyncIterator[StreamItem]):
    """Per-subscriber bounded view over one owner's durable and delta events."""

    def __init__(
        self,
        hub: EventStreamHub,
        owner_id: UUID,
        run_id: UUID | None,
        cursor: int,
        *,
        queue_events: int,
        max_delta_buffer_bytes: int,
        delta_coalesce_ms: int,
        delta_coalesce_bytes: int,
    ) -> None:
        self._hub = hub
        self.owner_id = owner_id
        self.run_id = run_id
        self._cursor = cursor
        self._queue: asyncio.Queue[StreamItem] = asyncio.Queue(maxsize=queue_events)
        self._delta_queue: deque[DeltaItem] = deque()
        self._pending_texts: dict[UUID, str] = {}
        self._pending_since: float | None = None
        self._pending_bytes = 0
        self._max_delta_buffer_bytes = max_delta_buffer_bytes
        self._delta_coalesce_seconds = delta_coalesce_ms / 1000.0
        self._delta_coalesce_bytes = delta_coalesce_bytes
        self._needs_resync = False
        self._closed = False
        self.dropped_deltas = 0

    @property
    def cursor(self) -> int:
        """Last durable sequence delivered to or replayed for this subscriber."""
        return self._cursor

    @property
    def closed(self) -> bool:
        return self._closed

    @property
    def needs_resync(self) -> bool:
        return self._needs_resync

    def __aiter__(self) -> AsyncIterator[StreamItem]:
        return self

    async def __anext__(self) -> StreamItem:
        try:
            while True:
                if self._closed:
                    raise StopAsyncIteration
                try:
                    item = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
                else:
                    self._record_delivered(item)
                    return item
                if self._needs_resync:
                    raise StopAsyncIteration
                if self._delta_queue:
                    return self._delta_queue.popleft()
                if self._pending_texts:
                    now = self._hub.clock()
                    if self._delta_due(now):
                        self._flush_deltas()
                        continue
                    assert self._pending_since is not None
                    remaining = self._delta_coalesce_seconds - (now - self._pending_since)
                    try:
                        item = await asyncio.wait_for(
                            self._queue.get(), timeout=max(remaining, 0.0)
                        )
                    except TimeoutError:
                        self._flush_deltas()
                        continue
                    self._record_delivered(item)
                    return item
                item = await self._queue.get()
                self._record_delivered(item)
                return item
        except asyncio.CancelledError:
            self.close()
            raise

    async def aclose(self) -> None:
        self.close()

    def close(self) -> None:
        """Unregister and free buffers; idempotent and safe to call anywhere."""
        if self._closed:
            return
        self._closed = True
        self._needs_resync = False
        self._pending_texts.clear()
        self._pending_bytes = 0
        self._pending_since = None
        self._delta_queue.clear()
        self._drain_queue()
        self._hub.unsubscribe(self)

    # Hub-facing mutation methods keep subscription state encapsulated.

    def deliver_durable(self, cursor: int, event: EventDocument | TruncatedEvent) -> None:
        if self._closed or self._needs_resync:
            return
        try:
            self._queue.put_nowait(DurableItem(cursor=cursor, event=event))
        except asyncio.QueueFull:
            self.mark_resync_gap(self._cursor)

    def deliver_delta(self, run_id: UUID, text_delta: str, now: float) -> None:
        if self._closed or self._needs_resync:
            self.dropped_deltas += 1
            return
        encoded_size = len(text_delta.encode("utf-8"))
        if self._pending_bytes + encoded_size > self._max_delta_buffer_bytes:
            self.dropped_deltas += 1
            return
        if not self._pending_texts:
            self._pending_since = now
        self._pending_texts[run_id] = self._pending_texts.get(run_id, "") + text_delta
        self._pending_bytes += encoded_size
        if self._delta_due(now):
            self._flush_deltas()

    def mark_resync_gap(self, cursor: int) -> None:
        """Drop live buffers and expose a single Gap at ``cursor``."""
        if self._closed:
            return
        self._drain_queue()
        self._clear_pending_deltas()
        self._needs_resync = True
        self._queue.put_nowait(Gap(cursor=cursor))

    def update_cursor(self, cursor: int) -> None:
        self._cursor = cursor

    def finish_resync(self, caught_up: bool) -> None:
        """Resume live delivery, or request another gap if new events wait."""
        if self._closed:
            return
        if caught_up:
            self._needs_resync = False
            return
        self.mark_resync_gap(self._cursor)

    def _record_delivered(self, item: StreamItem) -> None:
        if isinstance(item, DurableItem) and item.cursor > self._cursor:
            self._cursor = item.cursor

    def _drain_queue(self) -> None:
        while True:
            try:
                self._queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    def _clear_pending_deltas(self) -> None:
        self._pending_texts.clear()
        self._pending_bytes = 0
        self._pending_since = None
        self._delta_queue.clear()

    def _delta_due(self, now: float) -> bool:
        if self._pending_bytes >= self._delta_coalesce_bytes:
            return True
        if self._pending_since is None:
            return True
        return (now - self._pending_since) >= self._delta_coalesce_seconds

    def _flush_deltas(self) -> None:
        for run_id, text in self._pending_texts.items():
            self._delta_queue.append(DeltaItem(run_id=run_id, text=text))
        self._pending_texts.clear()
        self._pending_bytes = 0
        self._pending_since = None


class EventStreamHub:
    """Owner-isolated hub with bounded non-blocking durable publication."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        redactor: Redactor = redact_mapping,
        *,
        source: EventSource | None = None,
        queue_events: int = SUBSCRIBER_QUEUE_EVENTS,
        max_event_bytes: int = MAX_EVENT_BYTES,
        max_delta_buffer_bytes: int = MAX_DELTA_BUFFER_BYTES,
        delta_coalesce_ms: int = DELTA_COALESCE_MS,
        delta_coalesce_bytes: int = DELTA_COALESCE_BYTES,
        max_subscribers_per_owner: int = MAX_SUBSCRIBERS_PER_OWNER,
    ) -> None:
        if not 1 <= queue_events <= SUBSCRIBER_QUEUE_EVENTS:
            raise ValueError(f"queue_events must be between 1 and {SUBSCRIBER_QUEUE_EVENTS}")
        if not 1 <= max_event_bytes <= MAX_EVENT_BYTES:
            raise ValueError(f"max_event_bytes must be between 1 and {MAX_EVENT_BYTES}")
        if not 1 <= max_delta_buffer_bytes <= MAX_DELTA_BUFFER_BYTES:
            raise ValueError(
                f"max_delta_buffer_bytes must be between 1 and {MAX_DELTA_BUFFER_BYTES}"
            )
        if not 0 <= delta_coalesce_ms <= DELTA_COALESCE_MS:
            raise ValueError(f"delta_coalesce_ms must be between 0 and {DELTA_COALESCE_MS}")
        if not 1 <= delta_coalesce_bytes <= DELTA_COALESCE_BYTES:
            raise ValueError(f"delta_coalesce_bytes must be between 1 and {DELTA_COALESCE_BYTES}")
        if not 1 <= max_subscribers_per_owner <= MAX_SUBSCRIBERS_PER_OWNER:
            raise ValueError(
                f"max_subscribers_per_owner must be between 1 and {MAX_SUBSCRIBERS_PER_OWNER}"
            )
        self._clock = clock
        self._redactor = redactor
        self._source = source
        self._queue_events = queue_events
        self._max_event_bytes = max_event_bytes
        self._max_delta_buffer_bytes = max_delta_buffer_bytes
        self._delta_coalesce_ms = delta_coalesce_ms
        self._delta_coalesce_bytes = delta_coalesce_bytes
        self._max_subscribers_per_owner = max_subscribers_per_owner
        self._subscriptions: dict[UUID, set[Subscription]] = {}
        self._run_heads: OrderedDict[tuple[UUID, UUID], int] = OrderedDict()

    def clock(self) -> float:
        return self._clock()

    def unsubscribe(self, subscription: Subscription) -> None:
        subscribers = self._subscriptions.get(subscription.owner_id)
        if subscribers is None:
            return
        subscribers.discard(subscription)
        if not subscribers:
            self._subscriptions.pop(subscription.owner_id, None)

    def subscriber_count(self, owner_id: UUID) -> int:
        return len(self._subscriptions.get(owner_id, ()))

    def _head_for(self, owner_id: UUID, run_id: UUID | None) -> int:
        if run_id is not None:
            return self._run_heads.get((owner_id, run_id), 0)
        return max(
            (sequence for (owner, _run), sequence in self._run_heads.items() if owner == owner_id),
            default=0,
        )

    def subscribe(
        self,
        owner_id: UUID,
        run_id: UUID | None,
        from_cursor: int | None,
    ) -> Subscription:
        """Create a bounded subscription or raise on limit or invalid cursor."""
        existing = self._subscriptions.get(owner_id, set())
        if len(existing) >= self._max_subscribers_per_owner:
            raise SubscriberLimitError(
                f"owner already has {self._max_subscribers_per_owner} subscribers"
            )
        head = self._head_for(owner_id, run_id)
        if from_cursor is None:
            cursor = head
        else:
            if isinstance(from_cursor, bool):
                raise InvalidCursor(int(from_cursor), "cursor must be an integer")
            if from_cursor < 0:
                raise InvalidCursor(from_cursor, "cursor cannot be negative")
            if from_cursor > head:
                raise InvalidCursor(from_cursor, f"cursor is beyond head {head}")
            cursor = from_cursor
        subscription = Subscription(
            self,
            owner_id,
            run_id,
            cursor,
            queue_events=self._queue_events,
            max_delta_buffer_bytes=self._max_delta_buffer_bytes,
            delta_coalesce_ms=self._delta_coalesce_ms,
            delta_coalesce_bytes=self._delta_coalesce_bytes,
        )
        self._subscriptions.setdefault(owner_id, set()).add(subscription)
        if from_cursor is not None and from_cursor < head:
            subscription.mark_resync_gap(from_cursor)
        return subscription

    def _prepare_event(self, event: ExecutionEvent) -> EventDocument | TruncatedEvent:
        document: EventDocument = event.model_dump(mode="json")
        redacted = self._redactor(document)
        encoded = json.dumps(
            redacted,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=True,
            default=str,
        ).encode("utf-8")
        if len(encoded) <= self._max_event_bytes:
            return redacted
        raw_event_id = redacted.get("event_id")
        event_id = raw_event_id if isinstance(raw_event_id, str) else str(event.event_id)
        raw_ref = redacted.get("artifact_ref")
        artifact_ref = raw_ref if isinstance(raw_ref, str) and raw_ref else event_id
        raw_type = redacted.get("event_type")
        event_type = raw_type if isinstance(raw_type, str) else event.event_type
        return TruncatedEvent(
            event_id=event_id,
            sequence=event.sequence,
            type=event_type,
            reason="oversized",
            artifact_ref=artifact_ref,
        )

    def publish_durable(self, owner_id: UUID, event: ExecutionEvent) -> None:
        """Publish one committed durable event without awaiting or blocking.

        Called after the journal commit. Oversized events become typed
        truncations after redaction; durable storage is never modified here.
        """
        key = (owner_id, event.run_id)
        previous = self._run_heads.get(key, 0)
        if event.sequence > previous:
            self._run_heads[key] = event.sequence
        self._run_heads.move_to_end(key)
        while len(self._run_heads) > MAX_TRACKED_RUN_HEADS:
            # Bounded memory: forget the least recently published run head.
            self._run_heads.popitem(last=False)
        subscribers = self._subscriptions.get(owner_id)
        if not subscribers:
            return
        targets = [
            subscription
            for subscription in subscribers
            if not subscription.closed
            and not subscription.needs_resync
            and (subscription.run_id is None or subscription.run_id == event.run_id)
        ]
        if not targets:
            return
        payload = self._prepare_event(event)
        for subscription in targets:
            subscription.deliver_durable(event.sequence, payload)

    def publish_delta(self, owner_id: UUID, run_id: UUID, text_delta: str) -> None:
        """Publish a lossy presentation delta; dropped first under pressure."""
        subscribers = self._subscriptions.get(owner_id)
        if not subscribers:
            return
        now = self._clock()
        for subscription in list(subscribers):
            if subscription.run_id is not None and subscription.run_id != run_id:
                continue
            subscription.deliver_delta(run_id, text_delta, now)

    async def resync(
        self,
        subscription: Subscription,
        page_size: int = REPLAY_PAGE_SIZE,
    ) -> AsyncIterator[StreamItem]:
        """Replay durable events after the subscriber cursor in bounded pages.

        After a complete replay the subscription resumes live delivery. A gap
        in returned per-run sequences yields an explicit :class:`CursorExpired`
        before the retained events.
        """
        if not 1 <= page_size <= MAX_REPLAY_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_REPLAY_PAGE_SIZE}")
        if self._source is None:
            raise RuntimeError("event stream hub has no event source configured")
        if subscription.closed:
            return
        owner_id = subscription.owner_id
        run_id = subscription.run_id
        cursor = subscription.cursor
        if cursor < 0:
            raise InvalidCursor(cursor, "cursor cannot be negative")
        head = self._head_for(owner_id, run_id)
        if cursor > head:
            raise InvalidCursor(cursor, f"cursor is beyond head {head}")
        expected_next = cursor + 1
        expired_reported = False
        while not subscription.closed:
            page = await self._source.list_events(
                owner_id,
                run_id=run_id,
                after_sequence=cursor,
            )
            if not page:
                break
            batch = page[:page_size]
            for event in batch:
                if subscription.closed:
                    return
                if run_id is not None and event.sequence > expected_next and not expired_reported:
                    expired_reported = True
                    yield CursorExpired(cursor=cursor)
                payload = self._prepare_event(event)
                cursor = max(cursor, event.sequence)
                subscription.update_cursor(cursor)
                expected_next = event.sequence + 1
                yield DurableItem(cursor=event.sequence, event=payload)
            # Loop again so rows appended during delivery are replayed and each
            # storage read yields at most page_size items.
        if subscription.closed:
            return
        subscription.finish_resync(self._head_for(owner_id, run_id) <= subscription.cursor)
