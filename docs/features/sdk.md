# Python SDK

## Overview
Public typed Python interfaces expose agents, runtime, tools, skills, providers, sessions, workflows, memory, persistence, and execution results.

## Motivation
Applications should integrate through stable public contracts rather than internal modules.

## Functional requirements
1. `YANTRA-SDK-001`: Provide documented async APIs with typed inputs/results and explicit cancellation.
2. `YANTRA-SDK-002`: Keep infrastructure adapters optional and support an in-memory local path.
3. `YANTRA-SDK-003`: Version public APIs and expose no Prisma dependency.

## Non-functional requirements
Security: validated configuration. Performance: bounded async resources. Reliability: stable errors. Scalability: adapter boundaries. Maintainability: public/private module policy.

## Architecture
Package facade over runtime/contracts and optional extras.

## Data flow
Application definitions -> SDK validation -> runtime -> adapters -> typed result/events.

## Interfaces
### Implemented (embedded runtime facade)
`yantra.sdk` exports the async runtime facade over an existing
`AgentExecutionEngine` and storage port:

- `RuntimeConfig(storage, principal, engine=..., engine_factory=...,
  approval_store=..., approval_provider=..., owns_engine=False,
  owns_storage=False, poll_interval_seconds=0.05)` holds already-constructed
  trusted components. The SDK does not read credentials or environment
  variables. Exactly one of `engine` or `engine_factory` is required.
- `async with YantraRuntime(config) as runtime:` opens the runtime, verifies the
  engine principal, and on exit cancels/awaits active runs and closes owned
  components (`engine.aclose()`, and `storage.close()` when `owns_storage`).
- `runtime.sessions.create(principal=owner)` creates a session in the runtime's
  owner/tenant namespace.
- `handle = await runtime.start(agent=AgentRunConfig-or-definition,
  principal=owner, session=session_id, objective="...")` starts a host-backed
  run as an asyncio task. An `AgentRunConfig` must already name the requested
  session; a definition object must provide `model` and an `objective`.
- `handle.events()` is a durable cursor iterator over redacted event
  dictionaries (strictly after the cursor, stopping at a terminal event).
  `handle.cursor` reports the last consumed sequence.
- `handle.result()` awaits the typed `AgentRunResult`; `handle.cancel()` sets
  the cooperative `CancellationToken`.
- `runtime.attach(run_id, session, from_cursor, principal=owner)` re-creates an
  event iterator without starting a new run.
- `PendingApprovalProvider` implements the trusted `ApprovalProvider` contract;
  `runtime.resolve_approval(approval_id, principal=owner,
  expected_digest=..., decision="approve"|"deny")` resolves one pending request
  only after the caller principal and exact `approval_preview_digest` match.
  It is trusted host code, never a model tool.
- Typed errors: `SdkError`, `SdkConfigurationError`, `SdkAuthorizationError`,
  `SdkApprovalError` (all `YantraError` subclasses).

### Illustrative / not yet implemented
The wider v1.0.0 surface named in `dream_build.md` §23.1/§23.3 (full `Agent`,
`Tool`, `Skill`, `Provider`, `Workflow`, `Memory`, `Persistence` facade
objects, local runtime service IPC and inspector clients) remains proposed.
The spec example is illustrative, not a literal import guarantee.

## Persistence
Injected port; SDK has no direct Prisma/database driver requirement. Host-backed
runs require a transition-capable storage adapter bound to the runtime
principal's owner/tenant scope.

## Configuration
Typed config object and secret references.

## Security
No implicit network/tool capability and no credential serialization. Every
session, start, attach and approval-resolution call requires a host-supplied
`Principal` matching the runtime owner/tenant; mismatch raises
`SdkAuthorizationError`. Events are redacted before exposure using the shared
observability redaction rules. Approval resolution refuses digest or principal
mismatch and is never exposed as a model tool.

## Error handling
Stable error taxonomy (`SdkError` subclasses of `YantraError`) and cancellation
semantics through `RunHandle.cancel()`.

## Observability
Event stream through `RunHandle.events()`, redacted event dictionaries,
durable cursor via `RunHandle.cursor` and `YantraRuntime.attach()`.

## Testing
Public API tests in `tests/unit/test_v1_sdk_runtime.py` cover the offline
deterministic model-tool-model cycle, ordered events and terminal result,
cursor attach without a new run, cancellation, approval digest/principal
refusal, foreign principal refusal, event redaction and owned-component close.
Pyright and package import/build checks remain part of the project gates.

## Acceptance criteria
Clean installation artifact supports a documented async example; Pyright and API contract tests pass; Python dependency graph has no Prisma/SQLAlchemy/Alembic.

## Dependencies
Runtime and provider/tool contracts.

## Priority
P0.

## Implementation status
Partially implemented: embedded `YantraRuntime` facade, sessions, start/attach
event-cursor streaming, cancellation and trusted approval resolution in
`src/yantra/sdk/`. Wider typed facade and runtime service adapter remain
proposed.

## Open questions
Package namespace and API stability window.
