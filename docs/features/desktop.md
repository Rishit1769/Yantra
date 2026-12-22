# Desktop client

## Overview

YANTRA's desktop surface is split into two toolkits-neutral pieces that exist
today: a pure-Python client core and a benchmark harness for candidate shell
toolkits. The shell toolkit itself has not been selected.

Status summary:

| Piece | Status |
|---|---|
| Desktop client core (`src/yantra/desktop/`) | **Implemented** |
| Shell toolkit (Tauri/system webview vs native alternatives) | **Candidate, pending benchmark — no toolkit selected** |
| Toolkit benchmark harness (`scripts/desktop_toolkit_benchmark.py`) | **Implemented, no results claimed** |

## Client core

`src/yantra/desktop/` is a pure-Python adapter over the same authenticated
local runtime service client used by the CLI, TUI and SDK. It imports no GUI
toolkit, and no core YANTRA module imports the desktop package.

Implemented controllers and view models (`DesktopClient`, `EventInspector`):

- Setup status showing the active model, account, session, host and storage
  mode.
- Sessions list (sessions created or attached through this client; the
  runtime service exposes `sessions.create` and no listing method, so the list
  is the client's in-memory view) and session create.
- Agent task runs started through the same `AgentRunConfig` contract as the
  CLI, with canonical status labels: `queued`, `running`, `waiting approval`,
  `completed`, `partial`, `cancelled` and `outcome unknown`.
- Connect actions reusing the `accounts_*` client methods exactly as the CLI
  does (`list`, `begin_connect`, `complete_connect`, `reauthorize`,
  `disconnect`), and Remote pairing actions reusing the `remote_*` methods
  (`list`, `begin_pair`, `status`, `revoke`). Views contain only allowlisted
  scalar fields; authorization callback URLs and tokens are forwarded to the
  service and never stored or rendered.
- Approval view rendering the exact preview through
  `yantra.cli_events.render_approval` plus digest-bound approve/deny. A
  lowercase sha256 digest is mandatory; missing, invalid or mismatched digests
  never call the service. Any ambiguous or non-exact approval decision defaults
  to `deny`.
- Event inspector using durable-cursor reconnect and sequence deduplication,
  rendering every event through `yantra.cli_events.render_event` so unknown
  outcomes remain visible and stream deltas are labelled non-terminal.

Lifecycle: `DesktopClient.detach()` calls only the client's `aclose()` to
detach from the service; it never stops the consented host service and no
method starts a background service. `connect_desktop_client()` performs
discovery only and returns a clear error when no service is running.

## Shell toolkit (candidate)

Tauri/system webview is a candidate only, alongside native alternatives. The
approved specification requires cold/warm startup, idle/active process-tree
memory, bundle size, accessibility, IPC security, distribution/signing and
OS/architecture support to be measured before selecting a toolkit. **No shell
implementation exists yet and no toolkit has been selected.**

## Benchmark harness

`scripts/desktop_toolkit_benchmark.py` is a stdlib-only reproducible harness
that measures a candidate shell command:

- cold and warm startup time to readiness (`--ready-output` marker or a short
  alive poll when omitted),
- idle and active process-tree RSS sampled over a configurable window
  (default 300 seconds, `--duration`/`--interval`); active sampling is triggered
  by an optional `--active-command`,
- bundle size of a `--bundle` path.

It writes JSON only and claims no results or rankings. `psutil` is used only
when already importable; otherwise platform fallbacks (`ps` on POSIX,
PowerShell CIM on Windows) are used, and any unavailable metric is `null`. It
does not run in the test suite except for a tiny `--self-test` that uses a
Python subprocess as the candidate.

Example:

```sh
uv run python scripts/desktop_toolkit_benchmark.py \
  --command "my-shell --open" \
  --ready-output READY \
  --bundle dist/shell.app \
  --duration 300 \
  --output desktop-benchmark.json
```

## Persistence

The desktop client owns no persistence. Sessions, runs, events, approvals,
accounts and remote bindings live in the runtime service.

## Configuration

The controller accepts display context (model, account, host, storage mode),
an injected service client and an optional reconnect connector. No credentials
are accepted or stored by the desktop package.

## Security

No credentials, tokens, authorization callback URLs or unrestricted raw event
or approval payloads are rendered or retained in view models. Approvals are
digest-bound and fail safe to denial on ambiguity. The host service is never
started or stopped by the desktop client.

## Error handling

Service discovery or transport failures map to `DesktopServiceError` or typed
`RuntimeServiceError` messages. Malformed list/detail responses raise
`ValueError`. Event inspector polls return `error` with the durable cursor
preserved for reconnect.

## Testing

`tests/unit/test_v1_desktop.py` uses a fake client covering status labels,
setup/sessions/tasks, Connect and Remote actions, approval digest and
deny-on-ambiguity behavior, event reconnect/dedup/redaction, detach without
shutdown, import boundaries and the benchmark self-test JSON contract.

## Acceptance criteria

- Desktop actions use the same service client methods and approval/policy
  behavior as CLI and SDK.
- Event reconnect deduplicates by sequence and preserves `outcome unknown`.
- No credential or raw payload is rendered.
- Detach closes only the client connection.
- Benchmark harness produces JSON with startup, memory and bundle keys.

## Dependencies

Python standard library plus the existing `yantra` runtime service client.
No new runtime or test dependencies and no GUI toolkit dependency.

## Priority

P1 for the toolkit-neutral client core and benchmark harness; shell toolkit
selection remains pending benchmark evidence.

## Implementation status

Client core: Implemented (unit-tested with fakes). Benchmark harness:
Implemented (self-test only; no benchmark results claimed). Shell toolkit:
Candidate, pending benchmark.

## Open questions

- Which shell toolkit (Tauri/system webview vs native alternatives) satisfies
  the spec's accessibility, signing, footprint and OS support requirements?
- Should a future service add a `sessions.list` capability so the desktop
  session list survives client restarts?
