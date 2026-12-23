FORCE-Task: T-R-STREAM-event-streams
FORCE-Domain: observability

# Goal
In /Users/rishitsingh/Coding /Yantra implement bounded event streams with backpressure and cursor resynchronization. Spec dream_build.md §24.5 (lines 4164-4181) and §23.5 ("stream deltas are not completion", reconnect by cursor). Existing typed events: src/yantra/core/events.py (EventEnvelope with per-run monotonic `sequence`), storage `list_events(session_id, run_id=, after_sequence=)` (src/yantra/storage/base.py:59). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New file src/yantra/observability/streams.py. Constants (candidate defaults, configurable within caps): SUBSCRIBER_QUEUE_EVENTS=128, MAX_EVENT_BYTES=32 KiB, MAX_DELTA_BUFFER_BYTES=256 KiB, DELTA_COALESCE_MS=50, DELTA_COALESCE_BYTES=4 KiB, MAX_SUBSCRIBERS_PER_OWNER=8, REPLAY_PAGE_SIZE<=256.
- `EventStreamHub(clock, redactor: Callable[[dict], dict])`: `publish_durable(owner_id, event)` (called AFTER the journal commit; never awaits subscribers; O(subscribers) non-blocking `put_nowait`), `publish_delta(owner_id, run_id, text_delta)` (lossy presentation delta, coalesced per subscriber by time/bytes; dropped first under pressure). `subscribe(owner_id, run_id|None, from_cursor: int|None) -> Subscription` (async iterator) refuses the 9th subscriber per owner. Subscriptions only see their owner's events (owner isolation).
- Overflow semantics: if a subscriber queue is full of durable events, the subscriber gets a single `Gap(cursor=<last delivered durable sequence>)` item and is marked `needs_resync` (further durable events are not queued) — durable evidence is never silently dropped from storage, only from that subscriber's live buffer; the client then calls `resync(subscription, page_size)` which reads from storage via an injected `EventSource` (list_events) after the cursor in bounded pages and resumes live. Cursor older than retention => `CursorExpired` explicit item. Invalid cursor (negative/beyond head) => `InvalidCursor` error.
- Event size: serialized redacted event > MAX_EVENT_BYTES => replaced with `TruncatedEvent{event_id, sequence, type, reason="oversized", artifact_ref?}` (never dropped).
- Redaction applied once before enqueue via the injected redactor (default: reuse `_redact_value` behaviour from src/yantra/observability/logging.py through a public wrapper you add there, e.g. `redact_mapping`). Items delivered: `DurableItem{cursor, event(redacted dict)}`, `DeltaItem{run_id, text}`, `Gap`, `CursorExpired`.
- Cancellation/close: closing or cancelling the iterator unregisters and frees buffers; publisher never blocks and never raises because of subscriber state.

# Scope
May create/edit only: src/yantra/observability/streams.py, src/yantra/observability/__init__.py (exports), src/yantra/observability/logging.py (add public redact helper only, keep behaviour), tests/unit/test_v1_event_streams.py, docs/architecture/event-streams.md (new). Off-limits: other observability files (another worker adds metrics.py/tracing.py/redaction tests), runtime/storage semantics, dream_build.md. Do not stage or commit.

# Red first
Tests: slow subscriber gets Gap then resync from storage pages delivers exactly missing durable events in order; fast subscriber unaffected; publisher never blocks (publish 10k events with a never-reading subscriber completes quickly); deltas coalesced and dropped before durable; 9th subscriber refused; owner isolation; oversized event truncated with reference; cursor expired explicit; cancellation frees subscriber; redaction applied (secret-looking keys masked).

# Checks
uv run pytest -q tests/unit/test_v1_event_streams.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
