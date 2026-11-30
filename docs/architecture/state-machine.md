# Runtime State Machine

Contract source: `src/yantra/core/states.py`, implementing dream_build.md 4.2-4.3.

## v1 states

`CREATED`, `READY`, `RESOURCE_BLOCKED`, `RUNNING`, `WAITING_FOR_MODEL`, `WAITING_FOR_TOOL`, `WAITING_FOR_APPROVAL`, `WAITING_FOR_CHILDREN`, `WAITING_FOR_RETRY`, and the six terminals `COMPLETED`, `FAILED`, `CANCELLED`, `BUDGET_EXHAUSTED`, `DEADLINE_EXCEEDED`, `OUTCOME_UNKNOWN`.

| From | Valid next states | Conditions |
|---|---|---|
| CREATED | READY, RESOURCE_BLOCKED, FAILED | READY after validated admission; RESOURCE_BLOCKED when admitted but not yet fitting; FAILED if invalid |
| READY | RUNNING, RESOURCE_BLOCKED | RUNNING only after atomic permit acquisition; RESOURCE_BLOCKED if demand no longer fits |
| RESOURCE_BLOCKED | READY, FAILED | READY when resources fit; FAILED if impossible |
| RUNNING | WAITING_FOR_MODEL, WAITING_FOR_TOOL, WAITING_FOR_APPROVAL, WAITING_FOR_CHILDREN, WAITING_FOR_RETRY, READY, COMPLETED, FAILED, BUDGET_EXHAUSTED, OUTCOME_UNKNOWN | Wait save, yield, or terminal decision |
| WAITING_FOR_MODEL | READY, WAITING_FOR_RETRY, FAILED, OUTCOME_UNKNOWN | READY after response committed; retry on retryable failure; FAILED or OUTCOME_UNKNOWN for unresolved charge/outcome |
| WAITING_FOR_TOOL | READY, WAITING_FOR_RETRY, OUTCOME_UNKNOWN, FAILED | READY after settled observation; retry only for authorized safe retry; OUTCOME_UNKNOWN on unresolved effect |
| WAITING_FOR_APPROVAL | READY, FAILED | READY on valid decision (including denial observation); FAILED on expiry or invalidated approval with no replanning path |
| WAITING_FOR_CHILDREN | READY | Required children settled or join policy triggered; descendants are cancelled before parent terminal settlement |
| WAITING_FOR_RETRY | READY, FAILED | READY on bounded timer plus fresh admission; FAILED when retry budget is exhausted |
| COMPLETED, FAILED, CANCELLED, BUDGET_EXHAUSTED, DEADLINE_EXCEEDED, OUTCOME_UNKNOWN | none | Terminal; recovery uses a new linked run |

Additionally, every nonterminal state may settle as `CANCELLED` or `DEADLINE_EXCEEDED` when no unresolved external effect exists. If an external attempt is unresolved, the later runtime settlement boundary records `OUTCOME_UNKNOWN` instead (and the requested stop reason is retained there). Effect tracking and that settlement boundary are not implemented in this module.

A terminal state never reopens. A nonterminal restart first reconciles attempts and restores a safe READY or wait state by CAS; process-local permits and claims are not restored. Parent join uses child terminal outcomes, so partial or unknown child outcomes are explicit results rather than silent success.

## Legacy compatibility

`QUEUED` and `SUSPENDED` remain in the enum with their serialized values unchanged so older records still parse. Every transition that was legal before v1 remains legal: `CREATED -> QUEUED`, `QUEUED -> RUNNING`, `RUNNING -> SUSPENDED`, waiting states back to `RUNNING`, `WAITING_FOR_APPROVAL -> QUEUED`, and `SUSPENDED -> QUEUED`. New code should use the v1 states; the legacy edges exist for replay and compatibility only.

## Version and concurrency rules

`RunStateRecord.version` is a monotonic per-run counter. `transition_state(record, target, expected_version=...)` rejects a mismatch with `StorageConflictError` and increments the version on success. The helper is pure validation only: it does not lock, reload, or compare-and-set. A mutable writer must load the record and check `expected_version` under its own lock or transaction before persisting the transition, and the storage layer must append the transition event atomically with the state/version update. Invalid state edges raise `InvalidStateTransitionError`.

## Runtime wiring status

Implemented: the enum, terminal set, transition table, `is_terminal_state`, and the pure version-checked `transition_state`. The runtime engine currently emits the legacy path (`CREATED -> QUEUED -> RUNNING -> WAITING_FOR_* -> terminal`) and does not yet emit `READY`, `RESOURCE_BLOCKED`, `WAITING_FOR_CHILDREN`, `WAITING_FOR_RETRY`, `BUDGET_EXHAUSTED`, `DEADLINE_EXCEEDED`, or `OUTCOME_UNKNOWN`. Dispatcher, admission and settlement wiring for those states is a separate integration task; no concurrency control is claimed by this pure contract.
