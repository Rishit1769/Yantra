FORCE-Task: T-F15-inspector
FORCE-Domain: inspector

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Add an optional run inspector (dream_build.md 23.4 Inspector row, 23.5 lines ~4018-4036, line 3971). It must provide: an authenticated run timeline, task DAG, tool outcomes, cost estimates, failure details and filtered export. It runs only when explicitly opened. No permanent Next.js server, and the core must not import it. The spec says the Next.js/TypeScript/Tailwind presentation "may" be used if benchmarks justify it. For now, implement a dependency-free stdlib backend that the future frontend can reuse, plus a minimal server-rendered HTML view.

# Decisions
- Package `src/yantra/inspector/`:
  - `projection.py` holds pure functions. They turn service event pages (from RuntimeServiceClient.events_page / run_status) into a timeline, a task DAG (parent/child run or task ids from events), tool outcomes, cost estimate totals (from existing usage/cost fields if present; otherwise null, never invented) and failure details. All string output goes through yantra.cli_events redaction/allowlists. Raw payloads are never included.
  - `export.py` provides filtered export (JSON) by event type/time range. It is redacted and bounded in size.
  - `server.py` is a stdlib asyncio HTTP server. It binds 127.0.0.1 by default, and binding a non-loopback host is refused unless TLS cert/key paths are given (use ssl stdlib). Every request requires a bearer token: an ephemeral random token is generated at startup and printed once to the opener. Compare with hmac.compare_digest. Set no CORS headers; set `Cache-Control: no-store`, a strict CSP and `X-Content-Type-Options`. Endpoints are GET only: /api/runs/{session}/{run}/timeline, /dag, /tools, /cost, /failures, /export?types=&since=&until=, plus a minimal HTML page. Each read reauthorizes against the service through the client.
  - Add a CLI command: `yantra inspect <session_id> <run_id> [--host] [--port] [--tls-cert --tls-key]` in src/yantra/cli.py. It connects to the service via the existing connect_service in src/yantra/cli_runtime.py. Keep the CLI edit minimal (a new subparser and a dispatch branch only).
- No new dependencies. Pyright strict must stay clean.

# Scope
src/yantra/inspector/**, src/yantra/cli.py (inspect subcommand only), tests/unit/test_v1_inspector*.py, docs/features/inspector.md (mark the backend as Implemented and the Next.js frontend as Planned/candidate). Do not touch src/yantra/desktop (owned by a parallel lane).

# Red first
Projection with fixture events, including seeded secrets that must be absent; DAG from parent links; cost is null when there is no usage data; the server rejects a missing/wrong token (401); non-loopback without TLS raises; export filtering and size bound; HTTP tests run on an ephemeral port.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k "inspector or cli" && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
