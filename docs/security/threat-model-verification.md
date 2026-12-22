# Threat-model verification (dream_build.md chapter 27)

This document maps the chapter 27 threat model and hardening register to the
cross-cutting negative suite in `tests/security/`. Tests use real repository
modules; only external network/provider edges are faked. Passing these tests
is evidence about the implemented controls, not a security certification.

## 27.1 Threat model and residual risk

| Threat | Test coverage | Residual / explicit limitation (verbatim, unresolved) |
|---|---|---|
| Prompt injection via email, page, skill or tool output | `test_untrusted_injection.py`, `test_malicious_skill_import.py` | Model can still produce misleading content; verify outcomes. |
| Credential exposure | `test_redaction.py`, `test_malformed_input.py` (`RawSecretRejectedError`), `test_no_email_delivery.py` | Compromised host/admin or provider can still expose data. |
| Host escape / unsafe code | `test_malicious_skill_import.py` (executable payload, symlink escape), `test_egress.py` (in-process egress boundary) | Subprocess/container alone not complete sandbox; platform-dependent isolation. |
| SSRF / DNS rebinding | `test_egress.py` (private/mixed DNS, private redirect, origin change) | Browser subresources need enforced network boundary. |
| Cross-owner data access | `test_cross_owner.py` (memory, accounts, inspector, runtime service, distributed), `test_replay_and_stale.py` (effect journal) | Misconfigured shared infrastructure must be treated as risk. |
| Approval replay / race | `test_replay_and_stale.py`, `test_uncertain_effects.py`, `test_cancellation_race.py` | External action may occur before cancellation is observed. |
| Bot hijack / stolen pairing | `test_malformed_input.py` (relay ingress schema, body digest, replay-facing validation); pairing lifecycle itself is not re-tested in this suite | Compromised chat account can request permitted actions; sensitive actions local-confirmable. |
| OAuth consent abuse | `test_no_email_delivery.py` (send scope refused for Gmail/Outlook), `test_cross_owner.py` (account binding owner scope) | Tenant/provider policy can deny access; Google assessment obligations may apply. |
| Data exfiltration | `test_egress.py`, `test_redaction.py`, `test_no_email_delivery.py` | Third-party model/chat data handling is not under full local control. |
| Supply-chain compromise | `test_malicious_skill_import.py` | No absolute guarantee against malicious dependencies. |
| Denial of service / budget abuse | `test_malformed_input.py` (bounded IPC/JSON-RPC/HTTP/config inputs), `test_cancellation_race.py` | Provider billing may exceed local estimates for ambiguous requests. |

## 27.5 Cross-cutting hardening threat register

| Threat | Test coverage | Required control and residual risk (verbatim residual) |
|---|---|---|
| Email delivery bypass | `test_no_email_delivery.py` (AC-R-NO-EMAIL-DELIVERY across draft policy, registry, Gmail, Outlook, MCP and scheduled workflow) | Hard policy and registry deny, scoped network/credentials, no arbitrary shell/browser send; unconfined third-party code outside controlled boundary residual. |
| Relay compromise | `test_malformed_input.py` (relay ingress negative validation) | Independent host confirmation for high-risk effects; routine principal narrowly scoped; relay can still suppress/alter messages. |
| Nested deadlock / resource starvation | `test_cancellation_race.py`, `test_malformed_input.py` (bounded frames and requests) | Release execution slot on wait; atomic vector reservation, fair queues, emergency capacity; OS pressure can still force rejection. |
| Stale approval / effect replay | `test_replay_and_stale.py`, `test_uncertain_effects.py` | Exact digest, epoch, one-use claim, fence and journal; in-flight external call may still be unknown. |
| Lineage loss / revoked data restored | `test_cross_owner.py` (owner/tenant-scoped memory read, hydration and deletion); full restore/tombstone parity is exercised by existing unit suites | Purpose/destination intersection, tombstone and derived deletion, quarantine backup; immutable copies outside control residual. |
| Concurrent workspace mutation | No dedicated scenario in this cross-cutting suite | Expected digest, scoped lease, safe path resolution, atomic replacement, explicit conflict; external editor race residual. |
| MCP server-originated escalation | `test_no_email_delivery.py` (MCP send tool refused/hidden), `test_untrusted_injection.py` (untrusted content is not a tool schema) | Version-pinned schema, bounded sampling/elicitation, audience and trusted UI; untrusted server remains data source. |
| Disk exhaustion / WAL growth | No dedicated scenario in this cross-cutting suite; `test_uncertain_effects.py` exercises the durable journal with reserve configuration | Actual reserve, bounded writer, fail closed and reconciliation; unrelated processes can exhaust volume. |
| Supply-chain compromise | `test_malicious_skill_import.py` | Pinned dependencies, signatures/SBOM, review, verified update; signer or upstream compromise residual. |
| Browser SSRF / approval drift | `test_egress.py`, `test_untrusted_injection.py` | Egress enforcement for all subresources, target revalidation, no delivery automation; unsupported isolation denies. |

## Draft-only email (§8.5 / AC-R-NO-EMAIL-DELIVERY)

`test_no_email_delivery.py` verifies the hard, non-overridable deny end to end:
closed operation classification denies every delivery kind even with
`approval_present=True`; adapter registration refuses every prohibited class
before mutation; Gmail and Outlook refuse send tools/scopes/routes before any
provider request; an MCP tool named `send` is refused or hidden; and a
scheduled workflow classified as delivery is denied before the runner is
called. Residual risk from the hardening register remains as listed above:
unconfined third-party code outside the controlled boundary is not solved by
these tests.

## Known verification gap

`test_cross_owner.py::test_distributed_worker_cannot_claim_another_owners_task`
is `xfail(strict=True)`: the distributed coordinator currently does not compare
`worker.identity.owner_id` with `task.definition.owner_id` when claiming.
Enforcing that comparison requires aligning existing distributed unit-test
fixtures; the test is left failing-strict rather than weakened.

## Source-adjacent hardening notes

During suite development, inline `Authorization: Bearer <token>` redaction was
found to leave the token visible because the sensitive-key pattern replaced the
word `Bearer` before the bearer-token pattern could run. The redaction order was
corrected in `yantra/observability/logging.py` and `yantra/core/errors.py`; this
is a small in-scope fix, not a documented residual risk.
