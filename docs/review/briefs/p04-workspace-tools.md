FORCE-Task: T-F06-workspace-tools
FORCE-Domain: workspace-execution
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Registry wiring for file tools uses the committed workspace primitive and has no shared files with HTTP recovery.

## Goal
Expose scoped workspace reads through normal trusted registrations in /Users/rishitsingh/Coding /Yantra using approved §9.3 and §9.7. Inspect current git status, tools and tests first.

## Decisions already made
The application explicitly constructs and registers only read operations using a host-owned immutable root. Caller paths are relative; never let model input select the root, owner or policy. Typed limits and bounded results respect both workspace and registry ceilings and return portable normalized observations. No constructor-side activation or automatic installation. A tool-level denial maps to a bounded error without revealing root path or untrusted payload. Writes remain direct primitives pending durable effect integration.

## Code map
src/yantra/tools/workspace.py and base.py for safe I/O and definitions; runtime AgentExecutionEngine and existing mock model-tool-model tests for real invocation.

## Scope
Only src/yantra/tools/workspace_tools.py, tests/unit/test_v1_workspace_tools.py, docs/architecture/scoped-workspace.md. No process/shell, live external activity, edits to workspace primitives or engine, dependencies, commits, push or deploy. Preserve approved spec.

## Red first
Normal engine calls scoped registered read and delivers bounded typed data; direct executor without existing claim denies; traversal, unsupported primitives, binary or oversized text, and missing scope fail without exposing root. Test actual temp workspace on available host.

## Checks
Focused tests, Ruff and strict Pyright using uv. Evidence only for platforms tested.

## Parity
No durable workspace writes or native Windows support. Disjoint with HTTP, approval and interaction workers.

## Reply
List changes, tests and why any capability is unavailable. No sensitive values.
