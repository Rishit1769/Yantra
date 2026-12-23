FORCE-Task: T-F12-delegation-tree
FORCE-Domain: multi-agent

# Goal
In /Users/rishitsingh/Coding /Yantra add the bounded logical-agent delegation tree on top of the verified AgentFactory (commit 112187f, src/yantra/agents/factory.py). Spec dream_build.md §16.2–16.5 (lines 3010-3076) and AC §16.4.1 bullets 2-4: parallel children cannot overspend aggregate allocation or exceed max depth; root cancellation reaches descendants and a stale child result cannot overwrite terminal state; a verification agent cannot approve external effects by asserting success. Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New file src/yantra/agents/delegation.py; export from src/yantra/agents/__init__.py. In-process logical agents (asyncio), no process per agent.
- `Delegation{parent_task_id, child_task_id, definition_snapshot: AgentDefinition, objective (bounded str <=8KiB), input_refs (<=32 bounded refs), granted_scope (= definition.scopes), allocated_budget: AgentBudget, deadline (aware)}` and `TaskResult{task_id, status: succeeded|failed|cancelled|unknown_outcome, output (bounded JSON <=64KiB), evidence_refs, artifacts, usage: AgentBudget, error, unresolved_effects: tuple[str,...]}` exactly per §16.3.
- `DelegationTree(root_task_id, root_budget: AgentBudget, limits: TreeLimits{max_depth, max_children_per_node, max_total_descendants, max_concurrent, max_message_bytes})`. `reserve_children(parent_task_id, delegations: Sequence[Delegation])` reserves ALL children atomically (all-or-nothing under an asyncio.Lock) from the parent's remaining budget elementwise; rejects depth/breadth/descendant overflow and recursive cycles (definition digest already on the ancestor path with same objective digest). Parent node enters WAITING_FOR_CHILDREN (reuse RunState from src/yantra/core/states.py) holding no execution permit.
- `settle(child_task_id, result: TaskResult, *, attempt_token)` — each reservation returns an opaque attempt token; settlement with a stale token, or for a node already terminal (cancelled/settled), is ignored and reported as stale (returns False) — never overwrites. Unused budget returns to the parent only after settlement (spent never recycled: returned = allocated - usage).
- `cancel(task_id)` marks node and all descendants cancelled, stops new reservations under it, invokes registered per-node cancel callbacks (asyncio.Task.cancel) and awaits bounded cleanup (timeout); children that reported dispatched external effects settle as unknown_outcome with unresolved_effects preserved for reconciliation.
- `join(parent_task_id, policy: JoinPolicy{required: set, optional: set, mode: fail_fast|collect_partial})` returns results in deterministic child order (reservation order), partial completion when a required child fails; fail_fast cancels remaining siblings.
- Effects: TaskResult output/evidence are untrusted. Provide `approve_effect(...)` absence: there is NO API by which a child result marks an effect approved; add `verify_claim(result)` that only returns evidence refs for the coordinator and a test that a verifier child returning `{"approved": true}` does not change any approval/effect state (no approval object is produced). Child policy = definition (already intersection from factory); a child cannot reserve grandchildren with scopes beyond its own.

# Scope
May create/edit only: src/yantra/agents/delegation.py, src/yantra/agents/__init__.py, tests/unit/test_v1_agent_delegation.py, docs/architecture/multi-agent.md. Off-limits src/yantra/workflows/*, src/yantra/storage/*, factory.py semantics, dream_build.md. Do not stage or commit.

# Red first
Tests: two parallel reservations racing can't exceed parent budget (one fails atomically, nothing partially reserved); depth overflow rejected; root cancel cancels grandchildren tasks and late settle returns False with state unchanged; unused budget returned only after settle; collect_partial vs fail_fast join; verifier "approved" output produces no approval; grandchild scope widening rejected.

# Checks
uv run pytest -q tests/unit/test_v1_agent_delegation.py tests/unit/test_v1_agent_factory.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
