FORCE-Task: T-F11-workflow-execution
FORCE-Domain: workflows

# Goal
In /Users/rishitsingh/Coding /Yantra add the bounded DAG executor for the verified workflow definitions (commit 79ea06d: src/yantra/workflows/definition.py, predicates.py). Spec dream_build.md §15.2, §15.5 (lines 2918-2970) and AC §15.5.1 bullets 2 and 4. Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New file src/yantra/workflows/execution.py; export from src/yantra/workflows/__init__.py.
- Ports (Protocols, host-composed, async): `WorkflowTaskRunner.run(request: TaskRunRequest) -> TaskOutcome` where TaskRunRequest{workflow_id, workflow_version, run_id, task_id, child_task_id (fresh uuid4 per start), target, inputs (resolved typed JSON), allocated_steps, deadline}; `WorkflowTaskAuthority.authorize(request) -> bool` called before EVERY task start (same per-action policy path for manual and scheduled runs); `TaskClassifier.mail_operation(target) -> MailOperationKind | None` (trusted). Reuse `MailOperationKind` from src/yantra/tools/draft_policy.py.
- Admission before any work: `validate_workflow` again; any task whose trusted classification is a prohibited delivery kind (DELIVER, SCHEDULED_DELIVERY, AUTOMATED_REPLY, AUTOMATED_FORWARD, BULK_DELIVERY, SMTP_SUBMIT, ALTERNATE_DELIVERY) => raise `WorkflowDeniedError` and nothing runs. Draft kinds are allowed only if the authority approves at start.
- Scheduling: ready = all depends_on in a terminal state satisfying the join policy and condition predicate true (false => SKIPPED, not failed). Concurrency = asyncio tasks limited by budget.max_parallel via a semaphore; aggregate steps reserved atomically before start (reserve allocated steps from a WorkflowBudget counter; insufficient => task BLOCKED_BUDGET and treated as failure). Deterministic: start ready tasks in topological_order; results keyed by task id; aggregate output ordering by topological order regardless of completion order.
- Join/failure policy per dependent's join_policy: fail_fast => on any failure cancel running tasks (await cancellation bounded) and mark not-started tasks CANCELLED; skip_dependents => dependents of failed tasks SKIPPED, independent branches continue; continue_partial => dependent runs with typed partial input (failed dependency's output absent, plus `{"<dep>": {"status": "failed"}}` marker in inputs metadata). A later node never sees a failed prerequisite as succeeded.
- Per-task timeout via asyncio.timeout(task.timeout_seconds) => TIMED_OUT. BoundedRepeat: run the task up to max_iterations times sequentially while its own condition holds (re-evaluated each time); each iteration counts steps.
- Result: `WorkflowResult{workflow_id, version, run_id, status: succeeded|partial|failed|cancelled|denied, nodes: tuple[NodeResult{task_id, state, output, error_class, child_task_ids, steps_used}], budget: {reserved, used}}`. Runner exceptions are caught and classified (error_class string), never re-raised raw; CancelledError from outside propagates after cancelling children.
- Nested WorkflowTarget is passed to the runner like any target (host runner may recurse); executor does not recurse itself.

# Scope
May create/edit only: src/yantra/workflows/execution.py, src/yantra/workflows/__init__.py, tests/unit/test_v1_workflow_execution.py, docs/architecture/workflows.md (update Implemented/Planned). Off-limits: schedule.py and any storage files (another worker), src/yantra/agents (another worker), dream_build.md. Do not stage or commit.

# Red first
Tests with fake runner: two independent ready nodes run concurrently with max_parallel=2 (observe overlap) and max_parallel=1 (no overlap); step budget exhaustion; fail_fast cancels sibling; skip_dependents keeps independent branch; continue_partial input marker; false condition => SKIPPED and dependents of it follow policy; authority denial at start; workflow with a DELIVER-classified tool denied before any runner call; deterministic aggregate order under randomized completion; timeout.

# Checks
uv run pytest -q tests/unit/test_v1_workflow_execution.py tests/unit/test_v1_workflow_definition.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
