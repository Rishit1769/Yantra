# V1 end-to-end scenarios (offline evidence)

These offline, deterministic integration tests live in `tests/scenarios/` and
compose the real YANTRA modules for the four approved scenarios of
`dream_build.md` chapter 28. Mocking is limited to model providers
(`MockProvider`), fake external platform adapters (Gmail/calendar/relay) and
explicit clocks. No live account, provider credential, network call, or
external service is used.

## Scenario A — local coding and verification

File: `tests/scenarios/test_scenario_a_local_coding.py`

What the tests prove:

- A host-selected workspace root with granted scopes is opened with real
  `WorkspaceRoot` primitives; registered `workspace.read_file` tools return a
  bounded typed observation (relative path, text, SHA-256, byte count) rather
  than a host path.
- A root workflow DAG with `read`, `implement` and `verify` tasks executes via
  `execute_workflow`, while a real `DelegationTree` reserves and settles the
  same child tasks with bounded budgets and evidence refs.
- The implement step uses the scoped `WorkspaceRoot.write` replace primitive
  with the expected content digest and produces a real `git diff` in a
  temporary repository.
- An approved test command (`pytest`) runs against the temporary repository;
  the verifier uses its actual exit code. A passing run yields a succeeded
  workflow, while a failing run yields `PARTIAL` workflow status, a failed
  verify node, and a receipt evidence ref derived from the real exit code and
  output.
- No pull-request proposal is produced without a configured registered GitHub
  tool and an explicit approved decision; missing tool, denied approval and
  missing approval all return no proposal.

Known gap (strict xfail):

- `test_approved_test_command_runs_in_restricted_worker` is marked
  `xfail(strict=True)`: the repository's fixed-handler restricted worker
  boundary (`SubprocessExecutionBoundary` and `tools/_worker.py`) has no
  handler that executes an approved test command. Adding arbitrary command
  execution is a security-sensitive source change outside this scenario lane.

## Scenario B — phone email and calendar assistant

File: `tests/scenarios/test_scenario_b_phone_assistant.py`

What the tests prove:

- A Telegram remote request is accepted by the host `RemoteIngress` with replay
  protection and yields an untrusted restricted `Principal`.
- A calendar create effect requires independent local owner approval:
  `LocalApprovalBroker` issues a single-use challenge; the remote hint contains
  only the host alias and opaque reference (no timezone, attendees or preview
  content); only an authenticated local owner session with the correct nonce
  and action digest can approve.
- The trusted calendar preview (`build_event_preview`) includes the IANA
  timezone, attendees and notification consequence; the approval preview binds
  those facts and the exact proposal digest.
- The approved calendar effect is journaled through the real SQLite durable
  effect journal and `DurableEffectCoordinator`: lease fence and trusted
  approval are provisioned, transactions A/B/C run, the fake calendar backend
  is invoked once with the exact effect id, and the settlement row is persisted
  with an accepted provider acknowledgement.
- The reply draft is authorized by `authorize_mail_operation` under a bounded
  `MailDraftGrant`, saved by the real Gmail connector's draft-only boundary,
  and only the provider draft reference (not body content) is returned.
- No mail send is possible: delivery is denied with `denied_delivery` even
  with a valid draft grant, draft states contain no SENT/DELIVERED value, and
  the pinned Gmail connector semantics contain no send operation.
- When the host instance is offline, the relay router returns `UNAVAILABLE`
  (or `QUEUED`/pending when bounded queueing is enabled) and never delivers or
  settles the task; the envelope remains undelivered/unread.

Live-only remaining:

- Real Telegram/Discord bot tokens, webhook signatures and network delivery.
- Real Google/Microsoft OAuth accounts, mailbox read/search and real calendar
  event creation.
- Real host IPC transport authenticating the local owner session (this test
  uses the documented fake authenticator and clock).
- Real provider UI verification that a saved draft is visible and manually
  sent or discarded by the user.

## Scenario C — scheduled workflow and recovery

File: `tests/scenarios/test_scenario_c_schedule_recovery.py`

What the tests prove:

- A pinned schedule definition targets a pinned workflow (`mail-summary@1`).
  The SQLite schedule store claims a due occurrence exactly once, even across
  repeated claims, restarts and extra time within the same due window.
- The claimed occurrence runs the pinned workflow definition version with the
  claimed run id and succeeds.
- Disabling the schedule stops all future admissions (`earliest_due` is `None`
  and later due times claim nothing).
- Bounded catch-up after a restart claims at most `catch_up_cap` occurrences
  (3) and records the remaining occurrences (7) as `missed`; missed never
  implies success.
- A crash after the provider accepted a notification leaves the journaled
  effect in `accepted` with an attempt that conservatively requires
  reconciliation. Recovery admission refuses the unresolved attempt; while the
  prior occurrence is still claimed, the next occurrence is not repeated and
  is recorded missed. After exact host-attested reconciliation evidence is
  supplied, recovery produces only a linked new run, the original run is never
  reopened, and the occurrence can be settled before a later occurrence claims
  a fresh run.

Live-only remaining:

- A real timer/daemon/sleep-aware host loop; these tests use an explicit clock
  and claim calls on demand.
- Real mailbox read/summarization and real private notification transport.
- Crash injection at the OS process level; the test models the post-acceptance
  crash state in the durable journal.

## Scenario D — evaluated strategy and skill reuse

File: `tests/scenarios/test_scenario_d_evaluated_skill.py`

What the tests prove:

- The offline `EvaluationRunner` runs fixed model routing and an adaptive
  candidate on a held-out suite with `MockProvider`, records deterministic
  success, safety outcomes, result counts and candidate config digests, and
  `compare_candidates` shows the adaptive candidate scoring higher with no
  safety block.
- A candidate adaptation is validated, evaluated against held-out evidence,
  cannot activate before explicit human approval, and after review/activation
  only new runs resolve the new epoch: an already-pinned run keeps its baseline
  epoch and parameters.
- An adaptation skill candidate containing executable content is quarantined
  pending permission review and cannot validate.
- A skill package candidate is manifest-validated (unsupported schema version
  and unknown fields rejected), offline-evaluated with exact evidence, imported
  into the skill registry as `QUARANTINED`, and cannot be resolved before review.
- Reverting to the pinned baseline changes new-run resolution only; previously
  pinned runs keep their older epochs, and the host provider data policy
  decisions are unchanged.

Live-only remaining:

- Opt-in live evaluation cases against real providers (task quality, latency
  and estimated cost), which require explicit live opt-in and credentials and
  are intentionally not enabled here.
- Real human reviewer identity systems and host persistence for adaptation and
  skill review records (the tests use the reviewed in-memory/host seams).
- Automatic synthesis of skill drafts from retained workflows and live skill
  execution/tool calls.

## Coverage summary

| Scenario | Test file | Tests |
|---|---|---|
| A — local coding and verification | `test_scenario_a_local_coding.py` | 3 passed, 1 strict xfail (restricted-worker command execution gap) |
| B — phone email and calendar assistant | `test_scenario_b_phone_assistant.py` | 3 passed |
| C — scheduled workflow and recovery | `test_scenario_c_schedule_recovery.py` | 2 passed |
| D — evaluated strategy and skill reuse | `test_scenario_d_evaluated_skill.py` | 2 passed |
