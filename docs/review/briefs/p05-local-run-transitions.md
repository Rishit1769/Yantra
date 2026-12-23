FORCE-Task: T-F08-local-run-transitions
FORCE-Domain: runtime-host

# Goal
Persist runtime run state and ordered transition events for a run executed through LocalHost. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and relevant source. Do not commit, push or deploy.

## Decisions already made
1b73ef7 adds LocalHost and principal-bound adapters. AgentExecutionEngine._run has 29 set_state/terminal uses and an existing bounded trace; use the transition port and progress state only after a confirmed storage commit. Spec dream_build.md lines 859–872, 2236–2317 and 2485–2489 require the host, negotiated capabilities and atomic state/event versioning. Add a host-backed actual run entry while preserving all behavior of direct legacy engine callers. Ensure session association under the trusted host principal, reject reused/foreign run ownership through existing CAS, and persist sanitized typed event metadata only. Distinguish durable event sequence from diagnostic trace sequence. Surface typed persistence failure before providers/tools can proceed and after a failed terminal commit. No raw history or credentials in transition events, speculative success, default legacy behavior changes, or enabling consequential effects. Full history, checkpoint/resume, WAL and settlement integration are separate.

## Code map and scope
Allowed files src/yantra/runtime/{host,engine}.py, src/yantra/core/events.py if a tagged transition event is required, tests/unit/test_v1_local_run_transitions.py, docs/architecture/local-host-persistence.md. Reuse the current storage/event and admission cancellation conventions. Avoid unbounded queues or persisting in background. Preserve admission lease cleanup when the backend errors. Report any integration design assumption.

## Checks
Test offline deterministic provider run using LocalHost and reopen persisted transitions and final state evidence. Test denied/closed host and startup persistence failure before provider invocation, CAS competing reuse, cancellation and terminal commit failure. Run focused host, engine, transition and serialization tests, Ruff check/format and strict Pyright. Report exact results and concise LANE NOTES.
