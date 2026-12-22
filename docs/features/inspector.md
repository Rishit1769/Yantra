# Visual Inspector

## Overview
Optional run inspector over the authenticated runtime service. A dependency-free Python standard-library backend is implemented; a Next.js/TypeScript/Tailwind frontend is a planned candidate presentation layer, not required for core functionality. The inspector runs only when explicitly opened (`yantra inspect`).

## Motivation
Timelines and structured histories make complex runs easier to understand without coupling the headless SDK to a UI.

## Functional requirements
1. `YANTRA-INSPECTOR-001`: Display execution timeline, states, model/tool calls, sessions, workflow graph, skills, usage/cost-if-known, and errors.
2. `YANTRA-INSPECTOR-002`: Support authorized execution comparison and approval queue with decision binding. (Planned frontend scope; not implemented in the current read-only backend.)
3. `YANTRA-INSPECTOR-003`: Operate solely through versioned APIs; never access DB directly.

## Non-functional requirements
Security: tenant auth, CSP, output escaping. Performance: paginated timeline. Reliability: tolerate event gaps. Scalability: read models. Maintainability: independent release.

## Architecture
Implemented backend package `yantra.inspector`:
- `projection.py`: pure projections from redacted service event pages (`RuntimeServiceClient.events_page` / `run_status`) into timeline, task DAG, tool outcomes, cost estimate and failure details. All strings pass through `yantra.cli_events` allowlists/bounded text; raw payloads, tool results, model output and free-form messages are never included.
- `export.py`: filtered JSON export by event type and ISO-8601 time range, bounded by event count and UTF-8 byte size.
- `server.py`: stdlib `asyncio` HTTP server bound to `127.0.0.1` by default. Non-loopback binding is refused unless TLS certificate and key paths are supplied. Every request requires an ephemeral bearer token generated at startup, compared with `hmac.compare_digest`. Responses set `Cache-Control: no-store`, a strict CSP and `X-Content-Type-Options: nosniff`; no CORS headers are emitted. Endpoints are GET-only and every read re-fetches events through the runtime service client so the service reauthorizes the read.
- `yantra inspect <session_id> <run_id> [--host] [--port] [--tls-cert --tls-key]` opens the server explicitly and prints the one-time token. The core runtime does not import the inspector or any presentation dependency.

Planned/candidate frontend: an independent Next.js/TypeScript/Tailwind web app consuming these versioned HTTP endpoints, retained only if benchmark evidence justifies it. There is no permanent Next.js server and no committed frontend.

## Data flow
CLI opens inspector -> connects to local runtime service -> server binds loopback (TLS for remote) -> browser/API client sends bearer token -> server fetches redacted event pages via service client (reauthorized per read) -> projection/export -> timeline/HTML response. Browser-side approval actions remain planned.

## Interfaces
Implemented HTTP API (GET only, `Authorization: Bearer <token>`):
- `/api/runs/{session_id}/{run_id}/timeline`
- `/api/runs/{session_id}/{run_id}/dag`
- `/api/runs/{session_id}/{run_id}/tools`
- `/api/runs/{session_id}/{run_id}/cost`
- `/api/runs/{session_id}/{run_id}/failures`
- `/api/runs/{session_id}/{run_id}/export?types=&since=&until=`
- `/` and `/runs/{session_id}/{run_id}`: minimal server-rendered HTML view.

A server instance is scoped to the single explicit session/run supplied to `yantra inspect`. Filters with invalid event types or malformed/non-timezone timestamps return HTTP 400. Service authorization failures return HTTP 403.

## Persistence
Service owns all persistence; the inspector stores no state and UI state is non-authoritative.

## Configuration
`yantra inspect` accepts `--host` (default `127.0.0.1`), `--port` (default `8765`), and `--tls-cert` / `--tls-key`. A non-loopback host requires both TLS paths. The ephemeral bearer token is printed once to the opener and never placed in the URL.

## Security
No secrets/full content by default; XSS defenses via output escaping; strict CSP and `no-store`; no CORS headers; loopback default; TLS required off-loopback; per-read service reauthorization; bearer token compared in constant time. Approval/audit mutation endpoints are not implemented.

## Error handling
Show stale/gapped data and refresh state; never imply event replay performed action. Malformed requests return 400, unauthorized requests 401, non-GET requests 405, unknown or out-of-scope run paths 404, service read failures 502.

## Observability
UI API latency/errors and audited approval actions (planned). Backend returns generic error codes without raw service payloads or tracebacks.

## Testing
Unit tests cover projection redaction (including seeded secret canaries), task DAG parent links, tool outcomes, null cost without usage, cost/token totals when present, failure details, export filtering/size bounds, HTTP auth rejection (401), GET-only routing, headers, HTML escaping, 403 mapping and non-loopback TLS refusal on ephemeral ports.

## Acceptance criteria
Headless SDK works with UI absent; inspector not imported by core; inspector uses only documented service reads; seeded secrets absent from all projections/exports/HTML; timeline detects sequence gaps; non-loopback without TLS refused; missing/wrong bearer token rejected; filtered export is bounded. Cross-tenant and authenticated approval queue tests remain for the planned frontend.

## Dependencies
Event schema, runtime service client APIs, `yantra.cli_events` allowlists. Standard library only for the backend.

## Priority
P3.

## Implementation status
Backend: Implemented (read-only projections, filtered export, authenticated stdlib server, minimal HTML view, `yantra inspect` CLI command).
Next.js/TypeScript/Tailwind frontend, approval queue and comparison view: Planned/candidate, subject to benchmark justification.

## Open questions
Auth provider for remote/frontend deployments, read-model caching and approval queue design.
