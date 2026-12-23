FORCE-Task: T-F08-postgres-python-wire-client
FORCE-Domain: postgres-persistence

# Goal
Implement the bounded authenticated Python client for current PostgreSQL service wire operations. Repository: /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Do not commit, push or deploy.

## Decisions already made
Spec dream_build.md lines 850–854, 2236–2326 and 2525–2568. 4e0b6af publishes infra/persistence-service/contracts/openapi.v1.json. Reuse HTTPX and Pydantic, no external Python DB client or new package. Implement typed methods for current session, message reference, run, transition and event reference operations. Require HTTPS with verification, fixed routes and safe IDs, bounded send/read body and waits, no redirects or ambient proxy credentials, and owner/tenant expectations from trusted Principal. Use injected host token supplier with no credential retention in representations or exceptions; never place tokens in URLs. Map not-found, conflict, unavailable, deadline and authorization to typed stable errors. A possibly transmitted mutation that times out remains uncertain; do not retry implicitly. Validate response shape/schema/version. Client must not pretend reference-only wire messages satisfy the full Storage port or make PostgreSQL mandatory. Full adapter and lifecycle come later.

## Scope and checks
Allowed new src/yantra/storage/postgres_client.py, tests/unit/test_v1_postgres_client.py and docs/database/postgres-python-client.md. Use fixture credentials and MockTransport; no live endpoint. Test TLS origin and redirect policy, ref/event/transition shape, version mismatch, bounds, missing auth, redaction and ambiguous mutation. If full client would hit time limit, finish typed run/transition/session subset first and accurately report remaining routes. Run focused tests, Ruff check/format and strict Pyright. Report exact results and concise LANE NOTES.
