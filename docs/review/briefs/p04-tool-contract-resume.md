FORCE-Task: T-F05-tool-contract
FORCE-Domain: tool-authorization

## Goal
Implement the versioned tool metadata and bounded typed invocation portion of YANTRA v1.0.0 F05 in /Users/rishitsingh/Coding /Yantra. Read approved dream_build.md lines 1755–1870 and the existing policy and tool contracts.
## Decisions already made
Preserve compatibility for existing trusted Python registrations, in-process and named subprocess handlers. Keep authorization authoritative in the engine. Add bounded version and input/output constraints using the existing canonical JSON and tool errors. Exact proposal binding, scope intersection, delivery prohibition, and durable journal stay in their own scopes.
## Code map
src/yantra/tools/base.py defines trusted registrations and schemas. registry.py handles trusted definitions and provider schemas. executor.py validates the dispatch claim and marshals bounded results. src/yantra/core/serialization.py already provides canonical JSON limits. Read existing executor and subsystem tests before edits.
## Scope
Own src/yantra/tools/base.py, src/yantra/tools/registry.py, src/yantra/tools/executor.py, tests/unit/test_v1_tool_contract.py and docs/architecture/tool-contract.md. Add immutable explicit version, byte ceilings, and bounded result validation both in process and for subprocess responses. Use additive metadata or adapters for old call sites. Provider schema export must expose only capability and parameters and support an explicit selected subset without losing the compatible established entry point. Do not modify unrelated files or commit, and preserve dream_build.md exactly. No push or deploy.
## Red first
Cover unknown and mismatched registry version, old lookup, scoped export excluding metadata and unselected definitions, oversized input rejected before handler entry, oversized output rejected as failure, malformed output, and dispatch authorization still checked. Add focused cases missing from the existing suite.
## Checks
Use uv run pytest for new and related tests, uv run ruff check against changed Python files, uv run ruff format --check, and source Pyright with the active uv Python interpreter.
## Parity
Report actual host results. Bounds apply before dispatch and at validation without trusting model metadata. Use only trusted host handlers, no untrusted code execution and no new runtime infrastructure.
## Reply
List files changed, exact checks and results, compatibility choices, remaining scope, and review-sensitive points. Do not include credentials or raw rejected values.
