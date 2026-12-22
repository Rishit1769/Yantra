# Multi-Agent

## Implemented

The dynamic specialist agent factory (`src/yantra/agents/factory.py`, milestone §16.1/§16.3/§16.4) validates candidate specialist definitions against trusted operator templates and parent authority:

- `AgentBudget` — finite, frozen bounds (`max_steps`, `max_model_attempts`, `max_tool_attempts`, `max_cost_micros`, `max_parallel`, `max_depth` ≤ 16).
- `AgentTemplate` — trusted operator configuration: role, instructions reference (plus optional allow-list), allowed models/tools/skills/scopes, policy reference and maximum budget.
- `AgentCandidate` — untrusted proposal carrying role, instructions_ref, model preference, requested tools/skills/scopes, bounded JSON `output_schema` (≤ 16 KiB) and estimated budget.
- `AgentDefinition` — immutable validated result with intersect-granted tools/skills/scopes, clamped budget and deterministic SHA-256 `digest` over canonical JSON.
- `AgentFactory` — rejects unknown templates, depth overflow, disallowed models/instructions and out-of-authority requests (mode `reject`), or drops out-of-authority items (mode `reduce`) while rejecting definitions left with no tools or skills.

Effective authority is always the intersection of template allowance, parent authority and candidate request. The factory never creates tool handlers, accounts, credentials or infrastructure.

## Planned

- Task decomposition proposal flow, delegation records and atomic parent budget reservation (§16.2, §16.4).
- Child joining, cancellation propagation and unknown-effect reconciliation (§16.5).
- Admission integration with the shared scheduler queue.

## Error handling

`AgentFactoryError` is the base error; `UnknownAgentTemplateError`, `AgentCandidateRejectedError` and `AgentDepthLimitError` signal specific rejections. Messages are generic and never echo rejected capability names.

## Security considerations

Candidates are treated as untrusted proposals: they cannot invent executable handlers, accounts or permissions, cannot select models outside both template and parent authority, and cannot supply free-text instructions. Credentials and account handles are never part of a definition.
