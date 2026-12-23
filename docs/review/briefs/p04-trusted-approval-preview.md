FORCE-Task: T-F05
FORCE-Domain: tool-authorization

## Goal
Complete the P04 process-local approval contract in /Users/rishitsingh/Coding /Yantra. Use approved spec §8.1–8.4 and §27.2. HEAD after recovery includes exact dispatch b7d2122. Check Git and current implementation before editing.

## Decisions already made
Extend existing trusted ApprovalProvider callback for exact mode with a bounded, immutable preview composed by host code from the actual validated invocation and exact source/account, expiry, execution identity and digest. Validate any approving host identity against authenticated owner/tenant/instance and existing host trust context. Preserve legacy registration and approval APIs for established local trusted integrations. Reuse request/decision and atomic in-memory store. Preview is transient and private to the trusted callback; omit its content from model prompts, telemetry and debug output. Pin the same execution ID through approval and claim and check expiry immediately before digest-authorized dispatch. Consequential external effects remain disabled until P05 journal exists.

## Code map
src/yantra/tools/approvals.py, src/yantra/tools/execution.py, src/yantra/runtime/engine.py and tests/unit/test_v1_exact_dispatch.py. Read existing exact policy and tests. Preserve established safety and unconsumed denial behavior.

## Scope
Only the three source files above, tests/unit/test_v1_approval_preview.py and docs/architecture/exact-tool-dispatch.md. No new UI, external effects, platform fallback, dependency, actual network/account work or persistence. Preserve the spec. Do not commit, push or deploy.

## Red first
Cover changed approval identity, preview/invocation binding and expiry, exact validated values, one-use redemption and no preview or token in model-facing or trace output. Keep existing approval tests green.

## Checks
Run targeted tests and legacy engine/tool tests, Ruff and strict source Pyright using uv.

## Parity
Synthetic values only. Describe trusted callback boundary and process-local limitations.

## Reply
List actual checks, affected files and remaining durable approval work. No raw sensitive values.
