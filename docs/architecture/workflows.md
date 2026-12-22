# Workflows — Typed Definition Model and Validation

Status: **Implemented** — typed, versioned workflow definition model, bounded
predicate AST and definition validation (`src/yantra/workflows/definition.py`,
`predicates.py`); bounded asynchronous DAG execution with host-supplied ports
(`src/yantra/workflows/execution.py`); pure schedule occurrence computation
with DST gap/fold policies and bounded catch-up classification
(`src/yantra/workflows/schedule.py`); durable principal-scoped schedule
admission, atomic occurrence claims, restart recovery and earliest-due wake
calculation on SQLite (`src/yantra/storage/sqlite_schedule.py`, migration 7).
**Planned** — recurring task/notification runtime delivery and the host timer
loop (§15.4); the executor itself performs no I/O and no run timer exists.

Specification anchors: dream_build.md §15.1–§15.6, §15.5.1 bullet 1
("Invalid graph, missing dependency and excessive depth are rejected before
work starts"), bullet 2 (bounded concurrent execution with deterministic
join), bullet 3 ("Schedule restart does not duplicate a firing; missed runs
obey configured catch-up limit") and bullet 4 (automated email delivery is
denied; scheduled draft only within an authorized grant). The schedule
computation and admission store are pure/durable units; workflow execution is
composed only from host-supplied async ports; no timer loop or scheduled email
sending exists.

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

## Schedule occurrence computation

`src/yantra/workflows/schedule.py` is pure (no I/O or storage):

- `ScheduleDefinition` is a frozen, bounded pydantic model with schedule UUID,
  positive version, owner/tenant UUIDs, IANA timezone validated via
  `ZoneInfo`, a typed `Recurrence` (`Daily`, `Weekly` with ISO weekdays,
  `Interval` in 5–10080 minutes anchored to a naive local time), enabled flag,
  overlap policy (`no_overlap` default, `skip`, `defer`), gap policy (`skip`
  default, `shift_forward`), fold policy (`first` default, `second`, `both`),
  catch-up cap 0–3 (default 3), catch-up window up to 7 days (default 1 day)
  and a pinned `name@version` target. Validation failures raise
  `ScheduleValidationError(YantraError)` with generic messages.
- `next_occurrence(defn, after_utc)` returns the first occurrence strictly
  after an aware UTC time; `occurrences_between(defn, start_utc, end_utc,
  limit)` returns up to 1000 occurrences in the inclusive interval;
  `due_occurrences(defn, last_evaluated_utc, now_utc)` returns
  `DueResult{run, missed}` where at most the most recent `catch_up_cap`
  in-window occurrences are runnable and all other due occurrences are reported
  as missed. Disabled schedules produce nothing; naive or non-UTC inputs raise.
- DST gaps skip nonexistent local times or shift forward to the first valid
  instant after the gap; repeated fall-back times select the first, second or
  both distinct UTC instants.
- `Occurrence` has a deterministic `occurrence_id`: SHA-256 over canonical JSON
  binding schedule id, version, canonical local ISO time, fold and UTC ISO
  time. It is stable across calls and changes when the version changes.

Durable admission is provided separately by
`yantra.storage.sqlite.SQLiteScheduleStore` (`storage.schedules`, SQLite
migration 7): persisted definitions, atomic unique occurrence claims linked to
fresh run ids, restart recovery within the bounded catch-up window, overlap
handling and earliest-due/next-wake calculation. See
[sqlite-storage.md](sqlite-storage.md).

## Bounded DAG executor (`execution.py`)

`execute_workflow(definition, *, runner, authority, classifier, run_id=None,
resolver=None)` runs a validated definition over three async host ports:
`WorkflowTaskRunner.run(request) -> TaskOutcome`,
`WorkflowTaskAuthority.authorize(request) -> bool` (called before every task
start and every repeat iteration) and `TaskClassifier.mail_operation(target)
-> MailOperationKind | None`.

- **Admission before any work:** `validate_workflow` re-runs first; every task
  target is classified and any prohibited delivery kind (`DELIVER`,
  `SCHEDULED_DELIVERY`, `AUTOMATED_REPLY`, `AUTOMATED_FORWARD`,
  `BULK_DELIVERY`, `SMTP_SUBMIT`, `ALTERNATE_DELIVERY`) raises
  `WorkflowDeniedError` with no authority or runner call. Draft kinds proceed
  only when the per-start authority approves. Classification errors fail
  closed.
- **Deterministic scheduling:** ready tasks (all dependencies terminal, join
  policy satisfied, predicate true; false predicate marks `SKIPPED`) start in
  `topological_order`; concurrency is limited to `budget.max_parallel` by an
  `asyncio.Semaphore`. `TaskRunRequest` carries fresh `run_id`/`child_task_id`
  values, typed resolved inputs, optional dependency-status metadata,
  `allocated_steps` and an aware UTC `deadline`.
- **Atomic step reservation:** each start reserves `budget_steps` from the
  shared budget counter before the runner call; exhaustion marks
  `BLOCKED_BUDGET` without calling the runner and counts as a failure. Per-call
  `steps_used` reported by a runner reduces aggregate `used`, never `reserved`.
- **Join/failure policy:** `fail_fast` cancels running tasks (cancellation
  awaited with a bounded timeout) and marks not-started tasks `CANCELLED`;
  `skip_dependents` skips the failed task's branch and lets independent
  branches continue; `continue_partial` runs the dependent with omitted failed
  dependency outputs and `input_metadata[dep_id] == {"status": "<state>"}`.
  The failed task's non-default policy or, under `fail_fast`, the dependent's
  policy governs each dependent. A later node never receives a failed
  prerequisite's output as a success.
- **Bounds and classification:** per-start timeout via
  `asyncio.timeout(timeout_seconds)` yields `TIMED_OUT`; runner and authority
  exceptions are caught and reduced to a bounded `error_class` token, never
  re-raised raw or echoed. External cancellation cancels children and
  propagates `CancelledError`.
- **Repeat and nesting:** `BoundedRepeat` runs up to `max_iterations`
  sequentially while the condition holds, re-evaluating the condition each
  iteration and reserving steps per iteration. A `WorkflowTarget` is passed to
  the runner unchanged; the executor never recurses into nested workflows.
- **Result:** `WorkflowResult` contains `workflow_id`, `version`, `run_id`,
  aggregate `status` (`succeeded`, `partial`, `failed`, `cancelled`, `denied`),
  `nodes` in deterministic topological order (`NodeResult` with `task_id`,
  `state`, `output`, `error_class`, `child_task_ids`, `steps_used`) and
  `budget {reserved, used}`. `partial` is reported when failures coexist with
  at least one success; a task authority denial yields status `denied`.

## Not implemented (Planned)

Recurring task/notification runtime delivery (§15.4) and the host timer loop
that consumes `earliest_due`/`next_wake_delay` remain unimplemented. No
runtime engine, provider, tool or agent I/O is performed by
`src/yantra/workflows`; workflow execution is composed purely from
host-supplied ports.
