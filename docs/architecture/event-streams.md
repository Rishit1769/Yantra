# Bounded Event Streams (24.5)

`yantra.observability.streams` implements the live presentation layer for a
session's durable event journal. It deliberately separates **durable
operational evidence** from **lossy presentation deltas** (streamed token
text). Durable events are never dropped from storage by this module; a slow
subscriber only loses its bounded live buffer and must resynchronize from the
journal.

## Guarantees and bounds

| Constant | Default | Meaning |
|---|---|---|
| `SUBSCRIBER_QUEUE_EVENTS` | 128 | Durable items buffered per subscriber |
| `MAX_EVENT_BYTES` | 32 KiB | Serialized redacted event size before truncation |
| `MAX_DELTA_BUFFER_BYTES` | 256 KiB | Aggregate pending delta buffer per subscriber |
| `DELTA_COALESCE_MS` | 50 ms | Delta coalescing window |
| `DELTA_COALESCE_BYTES` | 4 KiB | Delta coalescing byte threshold |
| `MAX_SUBSCRIBERS_PER_OWNER` | 8 | Live subscriptions per owner |
| `REPLAY_PAGE_SIZE` / `MAX_REPLAY_PAGE_SIZE` | 128 / 256 | Bounded resync page |

`EventStreamHub` parameters may lower these defaults but cannot exceed the
caps.

## Publishing

- `publish_durable(owner_id, event)` is called **after** the journal commit.
  It is synchronous, never awaits subscribers, and uses non-blocking queue
  inserts so a stalled reader cannot block the writer. An event is isolated to
  its owner and, when the subscriber filters by run, to that run.
- Durable events are redacted once (default `redact_mapping`, matching
  structured logging) before the size check. If the serialized redacted event
  exceeds `MAX_EVENT_BYTES`, subscribers receive a typed `TruncatedEvent`
  carrying `event_id`, `sequence`, `type`, `reason="oversized"` and
  `artifact_ref` (the `artifact_ref` field if present, otherwise the event id
  pointing at the durable record). The durable event itself is untouched.
- `publish_delta(owner_id, run_id, text_delta)` sends transient presentation
  text. Deltas are coalesced per subscriber by time or bytes, bounded by the
  aggregate delta buffer, and dropped first under pressure. A delta is never
  completion evidence; clients must rely on durable `run.*` events.

## Backpressure and resynchronization

Each subscriber owns a bounded durable queue. When a non-reading subscriber's
queue fills:

1. Its live durable buffer and pending deltas are discarded.
2. It receives a single `Gap(cursor=<last delivered durable sequence>)`.
3. Further durable events are not queued for it until it resynchronizes.

The client iterates `hub.resync(subscription, page_size)` to replay committed
events after its cursor from the injected `EventSource.list_events` in pages
of at most `page_size` (capped at 256). Replay uses redaction and truncation
identically to live delivery and yields `DurableItem` values in cursor order.
After a complete replay the subscription resumes live delivery; a new `Gap`
is emitted if events were committed while the replay was running.

- `from_cursor=None` starts live at the current head.
- A valid `from_cursor` behind the head starts with a `Gap(from_cursor)`.
- Negative cursors or cursors beyond the head raise `InvalidCursor`.
- A gap in returned sequences (retention removed older rows) yields an
  explicit `CursorExpired(cursor=...)` before the retained events.
- The ninth concurrent subscriber for an owner raises `SubscriberLimitError`.

Cursor ordering is per run; for a run-filtered subscription the cursor
monotonically tracks the last delivered durable sequence. An owner-wide
subscription (`run_id=None`) still enforces isolation but shares one integer
cursor across runs, so resynchronization is best used with run-scoped
subscriptions.

## Cancellation and cleanup

Calling `Subscription.close()` / `await Subscription.aclose()` unregisters the
subscriber and clears its queues and delta buffers. Cancelling a task awaiting
the next item also closes the subscription. `EventStreamHub.publish_durable`
and `publish_delta` remain non-blocking and never raise due to subscriber
state.

## Known limitations

- The hub tracks heads only from events published through it; pre-existing
  storage history is discovered during `resync`, not at `subscribe` time.
- Retention expiry is inferred from per-run sequence gaps in the `EventSource`
  page; a source that can report retention metadata directly is not required.
