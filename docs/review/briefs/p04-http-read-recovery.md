FORCE-Task: T-F06-http-read
FORCE-Domain: workspace-execution

## Goal
Review and correct recovered partial HTTP read work in /Users/rishitsingh/Coding /Yantra after EXIT=130. See approved §9.4 and §9.7 and the existing HTTP read brief.

## Decisions already made
Configured authority alone is insufficient: bind exact approved path and query for each initial target and redirect. Reject encoded separator/ambiguous aliases. Preserve TLS verification and pinned approved public address behavior. Bound caller wait including DNS, and account for DNS calls that cannot be forcibly interrupted without spawning unbounded background work. Preserve partial useful work after inspecting it.

## Code map
Read git status, src/yantra/tools/http_read.py and related tests before editing. Check resolver, request validation, redirect validation and deadline coverage.

## Scope
Only src/yantra/tools/http_read.py, tests/unit/test_v1_http_read.py and docs/architecture/scoped-http-read.md. Preserve the approved spec. No commit, live external probing, push or deploy.

## Red first
Prove rejected same-host different path/query, disallowed redirect path and a blocked DNS operation bounded by caller timeout.

## Checks
Run focused tests, Ruff lint and format, and source Pyright with uv interpreter.

## Parity
Use synthetic DNS and test transports. Clearly report residual thread cancellation limits.

## Reply
Summarize changes and exact check results, with concise reviewed lane notes.
