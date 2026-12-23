FORCE-Task: T-F08-postgres-capability-client
FORCE-Domain: postgres-persistence

# Goal
Connect Python transitions and checkpoint reads to the new authenticated persistence endpoints. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and relevant files first. Do not commit, push or deploy.

## Decisions already made
e20ebb0 publishes authenticated /v1/capabilities and exact run/checkpoint read, requiring events:read, with all 54 live Node tests passing. a0270bf locally adapted CAS but inferred guarantees from /health. Approved dream_build.md lines 2293–2309 and 2483–2489 require validated capabilities and exact safe boundaries. Add typed client methods using current HTTPS bounds and redaction. The transition port should negotiate through the authenticated endpoint and reject unavailable, unsupported or non-durable/non-atomic reports before sending a write or invoking a payload producer. Scope checkpoint reads to the requested run/checkpoint with exact response validation, map to TransitionCheckpoint where safe, and preserve typed not-found/schema/unavailable. No implicit fallback or changes to unrelated endpoints.

## Scope and checks
Only src/yantra/storage/{postgres_client,postgres_transitions}.py, existing focused Python tests and docs/database/postgres-{python-client,transition-port}.md. Test malformed/false/unsupported capabilities, no mutation or producer invocation in those cases, scope and shape, checkpoint identifier mismatch, typed redacted responses and existing replay. Run focused tests, Ruff and strict Pyright. Orchestrator runs live TLS interop. Provide exact checks and concise LANE NOTES.
