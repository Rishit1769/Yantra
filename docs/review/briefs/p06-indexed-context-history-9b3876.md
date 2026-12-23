FORCE-Task: T-F04-indexed-context-history
FORCE-Domain: context-compiler

# Goal
Implement a bounded SQLite indexed history-window query suitable for later host composition into context. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant source first. Approved §§7.1–7.4, lines 1678–1740.

# Decisions already made
Bounded assembly through 4b7a1a1 expects an already-authorized history window. SQLite messages has a session/ordinal index; existing list_messages is an established whole-session API. Add a private exact owner+tenant scoped session window using existing DB transaction/read shape, stable ordinal cursor and explicit count/byte bounds before decoding. Return only complete windows or typed explicit limitation when a tool-result group would be split; preserve original effect evidence and no bulk read. Keep SQL parameterized and avoid decoding oversized/unrelated payloads. Actual storage-view/runtime wiring is a separate subtask to avoid touching the actively edited SQLite writer.

# Code map
src/yantra/storage/sqlite.py session schema, messages_session_order, _require_scope/_decode_message; src/yantra/core/messages.py and context assembly link preservation. Add a focused private history module, reusing existing helpers via a small seam if required to avoid import cycles.

# Scope
New private sqlite_history source, focused tests and docs/architecture/context-compiler.md. Do not edit sqlite.py (active independent revocation lane), engine/runtime, skills, tool code, approved spec, credentials, staging, commit, push or deployment.

# Red first
Prove tenant/owner isolation and expiry/limits before decode, real indexed plan and bounded pagination, malformed payload fail-closed, linked tool pair not split at a window edge, correct chronological reconstruction. Use disposable database tests.

# Checks
Run focused history, storage and context tests, Ruff lint/format and Pyright. Give exact outcomes.

# Parity
Keep current whole-session storage method and default runtime behavior unchanged.

# Reply
Changed paths, actual checks and concise LANE NOTES. Do not stage.
