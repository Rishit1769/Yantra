FORCE-Task: T-F06-worker-isolation-admission
FORCE-Domain: workspace-execution
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Worker isolation admission contracts own new disjoint files and do not use the concurrent HTTP transport.

## Goal
Implement fail-closed admission of isolated worker capability in /Users/rishitsingh/Coding /Yantra under approved chapter 9.1–9.2 and 9.7. Check HEAD and relevant tests before implementation.

## Decisions already made
Use a typed trusted host component to hold enforced platform evidence for files/workspace, network egress, credential exclusion, CPU, memory, process, disk, descendant termination and cleanup. Candidate or stale capabilities, incomplete proof, owner/workspace mismatch or unknown hosts deny before launching. Existing interpreter subprocess is a fixed trusted handler boundary and cannot satisfy untrusted code isolation. Capture configuration generation and retain proof only where the same trusted backend remains active. Scope to admission contract and tests, so no new backend/runtime integration is claimed.

## Code map
src/yantra/tools/subprocess_boundary.py and execution.py describe trusted subprocess behavior. Runtime host resource admission types live under src/yantra/runtime. WorkspaceRoot stores opaque trusted owner and dirfd-safe identity. Only refer to needed identifiers, avoid import cycle.

## Scope
Only src/yantra/tools/isolation.py, tests/unit/test_v1_isolation_admission.py and docs/security/worker-isolation-admission.md. No actual VM backend, shell, untrusted process launch, credentials, network activity, runtime changes or dependency changes. Preserve approved spec. No commit, push or deploy.

## Red first
Exercise incomplete evidence, fixed handler-only capabilities, stale generation, cross-owner/substituted workspace, deadline and no supported backend denial. Positive mock validates the contract only. Reject unknown values and provide typed redacted diagnostics.

## Checks
Focused tests, Ruff and strict source Pyright using the uv interpreter.

## Parity
No actual isolation claim. Report platform checks only if run and reference when the real test is required.

## Reply
Summarize files, checks, verification boundary and integration prerequisites. No credentials or raw logs.
