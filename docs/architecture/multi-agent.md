# Multi-Agent

## Implemented

The bounded logical-agent delegation tree (`src/yantra/agents/delegation.py`) builds on the factory for §16.2–§16.5:

- `DelegationTree(root_task_id, root_budget, limits)` tracks logical agent nodes in-process (asyncio) with `RunState` snapshots; a parent delegating enters `WAITING_FOR_CHILDREN` and holds no execution permit.
- `reserve_children(parent, delegations)` reserves all children atomically under an asyncio lock: elementwise budget sums must fit the parent's remaining budget, and depth, breadth, descendant, concurrency, message-size, recursive-cycle and scope-widening limits reject the whole batch without partial mutation. Each reservation returns an opaque attempt token.
- `settle(child, result, attempt_token)` accepts a settlement only for a live reservation with the current token; stale or terminal settlements return `False` and never overwrite state. Unused allocation (`allocated - usage`, capped at the free remainder) returns to the parent only at settlement; spent amounts are never recycled.
- `cancel(task)` marks the node and all descendants cancelled (or `OUTCOME_UNKNOWN` when dispatched external effects were recorded, preserving them for reconciliation), stops new reservations, invokes registered cancel callbacks and `asyncio.Task.cancel`, and awaits bounded cleanup.
- `join(parent, JoinPolicy)` awaits terminals, returns results in reservation order, cancels remaining siblings on `fail_fast`, and returns `PARTIAL` when a required child failed. `verify_claim(result)` exposes only evidence refs; there is no API for a child result to approve external effects.

## Planned

- Persistent delegation records, effect-journal integration and cross-process admission (§16.4, §16.5).
- Durable scheduling of parallel roots and workspace write leases.
- Verification-agent workflow that consumes `verify_claim` evidence refs for coordinator review.

## Error handling

`AgentFactoryError` is the base error; `UnknownAgentTemplateError`, `AgentCandidateRejectedError` and `AgentDepthLimitError` signal specific rejections. Messages are generic and never echo rejected capability names.

## Security considerations

Candidates are treated as untrusted proposals: they cannot invent executable handlers, accounts or permissions, cannot select models outside both template and parent authority, and cannot supply free-text instructions. Credentials and account handles are never part of a definition.
