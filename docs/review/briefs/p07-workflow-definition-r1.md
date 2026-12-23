FORCE-Task: T-F11-workflow-definition
FORCE-Domain: workflows

# Goal
In /Users/rishitsingh/Coding /Yantra create package `src/yantra/workflows/` with a typed, versioned, immutable workflow definition model and bounded validation. Spec dream_build.md §15.1–15.2 (lines 2888-2935) and AC §15.5.1 bullet 1 ("Invalid graph, missing dependency and excessive depth are rejected before work starts"). Run `git status --short` / `git log -3 --oneline` first. No execution in this task.

# Decisions already made
- Files: src/yantra/workflows/__init__.py, definition.py, predicates.py. Pydantic v2 frozen models, `extra="forbid"`, like src/yantra/core/*.
- `WorkflowDefinition{workflow_id, version, budget: WorkflowBudget{max_steps, max_parallel, max_depth}, tasks: tuple[WorkflowTask,...]}`. `WorkflowTask{id, depends_on, condition: Predicate|None, target: AgentTarget{agent ref "name@version"} | ToolTarget{tool name+version} | WorkflowTarget{nested workflow ref}, inputs: typed mapping from prior task output fields or literal JSON values, timeout_seconds, budget allocation (steps), join_policy: fail_fast|skip_dependents|continue_partial (default fail_fast), repeat: BoundedRepeat{max_iterations<=configured cap}|None}`.
- Bounds (module constants): MAX_WORKFLOW_TASKS=256, MAX_FAN_OUT=32, MAX_DEPTH (nesting) hard cap 8, ids `^[a-z][a-z0-9_-]{0,63}$`, sum of task step allocations <= budget.max_steps, max_parallel>=1.
- Validation (`validate_workflow(defn, resolver=None)` or model validators): unique ids, every depends_on exists, no self/other cycles (Kahn's algorithm; repetition only via BoundedRepeat, never as a cycle), fan-out bound, predicate field refs only to transitive dependencies' outputs, input mappings only reference transitive dependencies, nested depth checked through an optional trusted resolver callable for WorkflowTarget refs (cycle across nested workflows rejected). Raise one typed `WorkflowValidationError(YantraError)` with a generic message; never echo user strings.
- Predicates: a tiny typed AST, NOT a string language: `FieldRef{task_id, path: tuple[str,...] (<=8 segments)}`, `Compare{op: eq|ne|lt|le|gt|ge|in, left: FieldRef, right: JSON literal}`, `All/Any/Not` with bounded nesting (<=8) and node count (<=64). Provide `evaluate_predicate(pred, results: Mapping[str, JsonValue]) -> bool`, missing field => False, type mismatch => False. No eval/exec, no regex from input.
- Provide `topological_order(defn) -> tuple[str,...]` deterministic (ties by id).
- Also accept the YAML-shaped example in §15.1 as a dict via `WorkflowDefinition.model_validate` (agent: "mail-reader@1", condition: a predicate object). Do not add a YAML dependency.

# Scope
May create/edit only: src/yantra/workflows/__init__.py, definition.py, predicates.py, tests/unit/test_v1_workflow_definition.py, docs/architecture/workflows.md (new, Implemented vs Planned clearly). Another worker will later add src/yantra/workflows/schedule.py — do not create it. Off-limits everything else and dream_build.md. Do not stage or commit.

# Red first
Tests: §15.1 example validates; cycle, missing dependency, duplicate id, fan-out>32, nested depth>max_depth, steps over budget, predicate referencing a non-dependency each raise WorkflowValidationError; predicate evaluation truth table incl. missing field False; deterministic topological order.

# Checks
uv run pytest -q tests/unit/test_v1_workflow_definition.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
