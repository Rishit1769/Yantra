# Worker Isolation Admission

`yantra.tools.isolation` implements the fail-closed admission contract for
isolated worker capability from the approved specification (§9.1 execution
classes and isolation; §9.2 verified cross-platform isolation contract; §9.7
verified host isolation). It decides whether a trusted host's probe evidence is
sufficient to admit untrusted code. It does **not** implement, launch, sandbox
or supervise an isolation backend, and it does not integrate with the runtime.

Status: implemented and unit-tested as an admission contract. No isolation
backend is implemented or claimed. The positive test case uses a mock trusted
host record; it proves the decision path only.

## Scope and non-claims

* The existing interpreter subprocess boundary
  (`SubprocessExecutionBoundary`) is a fixed, trusted handler boundary. It runs
  reviewed handlers with structured argv, bounded JSON IPC and child cleanup;
  it is a lifecycle separation, not an OS sandbox. It is not an
  `IsolationBackend`, and a restricted-worker request is denied here.
* Trusted in-process handlers are governed by their own boundary. They never
  receive an isolation grant from this module.
* No VM, namespace, container, AppContainer, Job Object or sandbox helper is
  created, controlled or contacted.
* No network activity, credential access, process launch or file write occurs
  in this module or its tests.
* A `VERIFIED` capability means a trusted probe asserted the listed controls.
  It is not proof of resilience against an arbitrary hostile process; that
  requires the backend and negative tests named under integration
  prerequisites.

## Flow

```mermaid
flowchart TD
  Probe["Trusted platform probe"] --> Record["record_capability(status, controls, workspace, generation)"]
  Record --> Activate["activate(capability_id)"]
  Activate --> Decide["IsolationAdmission.decide(request)"]
  Decide -->|any check fails| Deny["Deny before launch (typed reason)"]
  Decide -->|all checks pass| Allow["Allowed (mock contract)"]
  Allow --> Revalidate["revalidate immediately before launch"]
  Revalidate -->|same active capability| Launch["Trusted launcher may start backend"]
  Revalidate -->|backend replaced or state changed| Deny
```

## Required controls

Every isolated-code request requires the full mandatory set; a caller cannot
reduce it. Admission intersects this set with the active capability's proven
controls and reports every missing control in canonical order.

| Control | What the probe must have verified |
|---|---|
| `filesystem_workspace` | Worker sees only the explicit workspace mount/boundary |
| `network_egress` | Egress denied by default or restricted to an explicit policy |
| `credential_exclusion` | No host credentials, token environment or key store |
| `cpu_limit` | CPU time or share is enforced outside the worker |
| `memory_limit` | Memory ceiling is enforced outside the worker |
| `process_limit` | Process/thread creation is bounded |
| `disk_limit` | Workspace storage or quota is bounded |
| `descendant_termination` | Whole process tree/group/job is killed on timeout |
| `cleanup_confirmation` | Temp workspace teardown is confirmed, not assumed |

## Capability evidence

`TrustedIsolationHost` is constructed by trusted bootstrap code and is the only
writer of evidence. It records, per probe:

* backend (`native_restricted` or `virtual_machine`) and the platform;
* the concrete `backend_instance_id` the probe ran against;
* the configuration generation current at probe time;
* the mandatory-control set actually verified and a SHA-256 evidence digest;
* the canonical workspace binding: owner UUID plus root device/inode;
* a `candidate`, `verified` or `revoked` status and an expiry instant.

The host tracks the active capability and the current configuration
generation. `rotate_configuration()` advances the generation without touching
existing records, so old evidence becomes `stale_generation` rather than being
silently reused after a configuration change. `deactivate()` withdraws the
active backend; `revoke()` permanently marks one record unusable.

## Decision order

`IsolationAdmission.decide()` is pure and synchronous; it never launches
anything. It denies on the first failing condition:

1. execution class is not `isolated_code` → `trusted_handler_only`
2. caller deadline already passed → `deadline_exceeded`
3. no active capability → `no_supported_backend`
4. capability is `candidate` → `candidate_capability`
5. capability is `revoked` → `capability_revoked`
6. request or capability generation differs from the host's → `stale_generation`
7. evidence expired on the host clock → `expired_capability`
8. different workspace owner → `owner_mismatch`
9. same owner but different root device/inode → `workspace_mismatch`
10. any mandatory control missing → `missing_control` (all of them listed)

`IsolationAdmission.require()` raises `IsolationNotAdmittedError` carrying the
decision. `IsolationAdmission.revalidate(decision, request)` re-evaluates an
already-admitted decision immediately before launch and returns
`backend_not_active` when a different capability became active in between, or
the current denial when the host state changed. A launcher must not start an
isolated worker without a fresh, still-valid admission decision.

## Diagnostics and privacy

`IsolationAdmissionDecision.as_diagnostics()` is JSON-safe and redacted. It
contains only the contract version, allowed/reason, backend and platform enum
values, required and missing control names, both generation numbers and
`owner_match` / `workspace_match` / `evidence_present` booleans. Capability
identifiers, owner UUIDs, workspace paths and evidence digests are excluded,
and error messages contain only the stable denial reason.

Unknown values are rejected, never coerced: `IsolationBackend`,
`IsolationPlatform`, `CapabilityStatus` and `IsolationControl` accept only
their declared members, capability records forbid extra fields and require a
lowercase 64-hex evidence digest with `expires_at > verified_at`, and request
deadlines must be finite and non-negative.

## Example

```python
from uuid import uuid4

from yantra.tools.isolation import (
    IsolationAdmission,
    IsolationBackend,
    IsolationPlatform,
    IsolationRequest,
    REQUIRED_ISOLATION_CONTROLS,
    TrustedIsolationHost,
    WorkspaceBinding,
)

host = TrustedIsolationHost(platform=IsolationPlatform.MACOS)  # trusted bootstrap only
capability = host.record_capability(
    backend=IsolationBackend.VIRTUAL_MACHINE,
    backend_instance_id=uuid4(),
    workspace=WorkspaceBinding.from_root(workspace_root),
    controls=REQUIRED_ISOLATION_CONTROLS,
    evidence_sha256=probe_digest,
)
host.activate(capability.capability_id)

admission = IsolationAdmission(host)
decision = admission.require(request)  # raises IsolationNotAdmittedError on denial
# Immediately before launch:
admission.revalidate(decision, request)
```

## Integration prerequisites

This contract is deliberately not wired into the runtime. Before any execution
path treats an isolated worker as available, the following remain:

* A real backend crate/adapter per platform (Linux namespaces + seccomp +
  cgroup v2 + quota; Windows restricted token/AppContainer + Job Object; macOS
  sandboxed helper with supported entitlements or a bounded VM) that produces
  the evidence digests and controls recorded here.
* A startup and post-change capability probe harness that runs the negative
  tests from §9.2: file escape, outbound network, fork/process exhaustion,
  CPU/memory/disk exhaustion, cancellation, descendant escape, cleanup.
* A trusted launcher that calls `require`/`revalidate` and refuses to start a
  worker without a fresh decision, plus quarantine reporting when cleanup
  cannot be confirmed.
* Runtime composition with resource admission, the workspace lease and the
  effect journal. This module neither reserves resources nor records effects.
* Platform-specific validation. macOS native mechanisms are not accepted as a
  universal guarantee by §9.2; Windows and Linux each require their own
  evidence and tests. No cross-platform claim is made from a macOS unit run.

## Verification

Focused suite: `uv run pytest tests/unit/test_v1_isolation_admission.py`
(24 tests: denial paths for trusted handler classes, missing backend,
candidate/revoked evidence, incomplete controls, stale generation, expiry,
owner and workspace substitution, deadline, backend replacement on
revalidation, typed rejection of unknown values, redacted diagnostics, and one
mock positive contract case). Static checks: `uv run ruff check`,
`uv run ruff format --check` and `uv run pyright` (strict) over the module.

## Known limitations

* Admission is only as sound as the trusted probe that produced the evidence;
  this module cannot detect a false probe report.
* Evidence is process-local. A restarted process has no active capability until
  a new probe is recorded, which is intentional: stale proof is not retained.
* There is no effect journal, resource reservation or artifact retention here;
  those remain separate scopes.
* No real backend, launcher or runtime integration is implemented, so no
  platform isolation claim is made for macOS, Windows or Linux.

An admission records the active backend revision. Withdrawing and reactivating
evidence requires a fresh admission, even when the capability ID is unchanged.
