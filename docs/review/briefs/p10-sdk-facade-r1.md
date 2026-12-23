FORCE-Task: T-F15-sdk-facade
FORCE-Domain: sdk

# Goal
In /Users/rishitsingh/Coding /Yantra add the public Python SDK facade described in dream_build.md §23.1 and §23.3 (lines 3925-3990): a `YantraRuntime` async context manager over the existing `AgentExecutionEngine` (src/yantra/runtime/engine.py:601, `run`/`run_with_host`) and storage, offering sessions, start → handle with events()/result()/cancel(), and trusted `resolve_approval`. Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New package src/yantra/sdk/ (__init__.py, runtime.py). Export `YantraRuntime`, `RuntimeConfig`, `RunHandle`, `SessionsAPI` from `yantra.sdk` (and re-export `YantraRuntime` at `yantra` top-level only if src/yantra/__init__.py already re-exports things; otherwise leave top-level unchanged).
- `RuntimeConfig` holds already-constructed trusted components (engine factory or engine, storage implementing Storage, optional approval store/provider, principal) — the SDK does not read credentials or env vars itself.
- `async with YantraRuntime(config) as runtime:` opens/closes owned components (calls engine.aclose() and storage close if owned=True flag). `runtime.sessions.create(principal=owner)` uses existing storage session creation API (find it in src/yantra/storage/base.py). `handle = await runtime.start(agent=AgentRunConfig-or-definition, principal=owner, session=session_id, objective=str)` starts `engine.run(...)` as an asyncio task with a CancellationToken; `handle.result()` awaits the AgentRunResult; `handle.cancel()` sets the token; `handle.events()` async-iterates stored events for that run via storage.list_events with after_sequence cursor polling at a bounded interval (and stops after terminal result), each event yielded as a redacted dict (use observability logging redaction) — a lossless durable-cursor iterator; `handle.cursor` exposes last sequence for reconnect; `runtime.attach(run_id, session_id, from_cursor)` re-creates an events iterator without starting a new run.
- `runtime.resolve_approval(approval_id, *, principal, expected_digest, decision: "approve"|"deny")` delegates to the configured ApprovalStore/Provider (src/yantra/tools/approvals.py) and refuses when digest mismatches or principal differs; never exposed as a model tool.
- Principal checks: start/attach/resolve require the same owner/tenant as the session; mismatch raises typed `SdkAuthorizationError(YantraError)`.
- Reuse the offline quickstart wiring from src/yantra/cli.py `quickstart` (deterministic mock gateway) in tests to run a real model-tool-model cycle via the SDK with no network.

# Scope
May create/edit only: src/yantra/sdk/__init__.py, src/yantra/sdk/runtime.py, tests/unit/test_v1_sdk_runtime.py, docs/features/sdk.md (new, illustrative vs implemented clearly). Off-limits: engine/storage/approvals semantics (read only), cli.py, observability files (other workers), dream_build.md. Do not stage or commit.

# Red first
Tests: offline deterministic run through SDK returns completed result and events iterator yields ordered sequences ending at terminal; attach with cursor yields only later events without starting another run; cancel produces cancelled terminal; resolve_approval with wrong digest or principal refused; foreign principal start refused; context exit closes owned components.

# Checks
uv run pytest -q tests/unit/test_v1_sdk_runtime.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
