# Workflows — Typed Definition Model and Validation

Status: **Implemented** — typed, versioned workflow definition model, bounded
predicate AST and definition validation (`src/yantra/workflows/definition.py`,
`predicates.py`). **Planned** — graph scheduling, resource reservation,
execution, result aggregation, persistent schedule admission and recurring
tasks (§15.2–§15.6); none of that exists in this package yet and no scheduling
code is imported or invoked by these contracts.

Specification anchors: dream_build.md §15.1–§15.2, §15.5.1 bullet 1
("Invalid graph, missing dependency and excessive depth are rejected before
work starts"). No execution or storage is performed here.

## Implemented model

All models are Pydantic v2 frozen models with `extra="forbid"`.

- `WorkflowDefinition` carries `workflow_id`, `version`, a `WorkflowBudget`
  (`max_steps`, `max_parallel`, `max_depth`) and an ordered tuple of
  `WorkflowTask` values. `WorkflowDefinition.model_validate` accepts the
  YAML-shaped dict from §15.1 directly, including the `agent: "name@version"`
  task shorthand and a typed predicate object as `condition`. No YAML parser
  is added.
- `WorkflowTask` carries `id`, `depends_on`, optional `condition`, a typed
  `target` (`AgentTarget`, `ToolTarget` or `WorkflowTarget`), bounded `inputs`,
  `timeout_seconds`, `budget_steps`, `join_policy` (default `fail_fast`;
  alternatives `skip_dependents`, `continue_partial`) and optional
  `repeat: BoundedRepeat`. `inputs` maps bounded keys to either a `FieldRef`
  reference to a transitive dependency's output field or an explicit
  `LiteralInput` JSON value; raw JSON values are normalized to `LiteralInput`.
  The input mapping is exposed read-only via `MappingProxyType`.
- Bounds are module constants: `MAX_WORKFLOW_TASKS = 256`,
  `MAX_FAN_OUT = 32`, `MAX_DEPTH = 8`, `MAX_REPEAT_ITERATIONS = 16`,
  `MAX_TASK_TIMEOUT_SECONDS = 86400`. Task and workflow identifiers match
  `^[a-z][a-z0-9_-]{0,63}$`.

## Validation

Validation runs when a `WorkflowDefinition` is constructed and again through
`validate_workflow(defn, resolver=None)`. Semantic failures raise one typed
`WorkflowValidationError(YantraError)` with a fixed, generic message; caller
strings are never echoed.

- Task ids are unique and count is at most `MAX_WORKFLOW_TASKS`.
- Every `depends_on` entry exists, dependency lists are duplicate-free, self
  dependencies are rejected and cycles are rejected (Kahn's algorithm through
  `topological_order`). Repetition is only via `BoundedRepeat`, never a cycle.
- Per-task dependency count and per-task dependent count are both at most
  `MAX_FAN_OUT`.
- The sum of task `budget_steps` does not exceed `budget.max_steps`;
  `budget.max_parallel >= 1`; `budget.max_depth` is between 1 and `MAX_DEPTH`.
- Every predicate field reference and every `FieldRef` input binding names a
  transitive dependency of the task (not itself, a sibling or a successor).
- `topological_order(defn)` returns a deterministic topological order of task
  ids with ties broken lexicographically by id.

### Nested workflow validation

`WorkflowTarget` references a pinned `workflow_id@version`. Passing an optional
trusted `resolver(workflow_id, version) -> WorkflowDefinition | None` to
`validate_workflow` recursively validates nested definitions, rejects
unresolved or mismatched resolutions, rejects cycles across nested workflows,
and rejects nesting beyond either the referencing definition's
`budget.max_depth` or the hard `MAX_DEPTH` cap. Without a resolver, only the
outer definition is structurally validated.

## Bounded predicate AST

`src/yantra/workflows/predicates.py` defines a typed AST, not a string
language and not `eval`/`exec`:

- `FieldRef{task_id, path}` with at most 8 path segments.
- `ComparePredicate{op, left, right}` with `op` in `eq`, `ne`, `lt`, `le`,
  `gt`, `ge`, `in`; `right` is a JSON literal.
- `AllPredicate`, `AnyPredicate`, `NotPredicate` combinators bounded to depth
  8 and 64 nodes (`MAX_PREDICATE_DEPTH`, `MAX_PREDICATE_NODES`).

`evaluate_predicate(pred, results) -> bool` evaluates against a mapping of task
id to prior result. A missing task, missing field or mismatched JSON type
family yields `False`; comparisons are type-family aware (booleans are not
numbers, ordering applies only to numbers or strings, `in` requires a JSON
array right-hand side). Composite nodes apply ordinary boolean logic to child
results.

## Not implemented (Planned)

Graph scheduling and execution semantics (§15.2), join execution and partial
failure propagation (§15.5), schedule admission, occurrence claims and
catch-up policy (§15.3, §15.6), and recurring task/notification handling
(§15.4). No runtime engine, storage, provider, tool or agent call exists in
`src/yantra/workflows`; a future `schedule.py` and execution engine are
separate tasks.
