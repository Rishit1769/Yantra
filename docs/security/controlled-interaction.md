# Controlled Interaction Admission

`yantra.tools.interaction` implements the fail-closed admission and exact
target-revalidation contract for optional browser and desktop operation from
the approved specification (§9.4 browser tools; §9.5 browser resource
lifecycle; §9.6 controlled computer operations; §9.7 host isolation; §8.5 and
§1.6 draft-only mail). It decides whether evidence reported by a trusted
operator/controller is sufficient to admit one interaction request. It does
**not** launch a browser, start Playwright, drive a desktop, capture a screen,
hold credentials, open a socket or read a live profile, and it is not wired
into the runtime.

Status: implemented and unit-tested as an admission contract with two explicit
observation tool registrations. Positive cases use trusted-host fixtures only.
No browser backend, desktop adapter or platform capability is implemented or
claimed.

## Scope and non-claims

* No desktop driver, Playwright launcher, shell, synthetic input, screenshot
  capture, live network access or new dependency exists in this module or its
  tests.
* Browser and desktop capability are distinct surfaces with disjoint mandatory
  controls. A browser record cannot claim desktop permissions and vice versa;
  a mixed record is rejected by the data contract.
* Trusted controller evidence is data. A caller that fabricates a record is
  outside the trust boundary, exactly as with workspace and isolation evidence.
* Model output is recorded, never consulted: `model_target_hint` and
  `model_coordinates` cannot supply identity, scope or permission, and cannot
  change a decision.
* A `VERIFIED` record means a trusted probe asserted the listed controls and OS
  permissions. It is not proof that the host actually enforces them.

## Flow

```mermaid
flowchart TD
  Probe["Trusted operator/controller probe"] --> Record["record_evidence(surface, target, state, controls)"]
  Record --> Activate["activate(evidence_id)"]
  Activate --> Decide["InteractionAdmission.decide(request)"]
  Decide -->|prohibited delivery| Deny["Deny before any evidence is read"]
  Decide -->|observation passes| Allow["Observation admitted"]
  Decide -->|consequential| Preview["mint_preview + record_approval"]
  Preview --> Decide
  Decide -->|preview/approval/journal missing| Deny
  Decide -->|all present| Prepared["Prepared; dispatch still withheld (P05)"]
  Allow --> Revalidate["revalidate immediately before acting"]
  Revalidate -->|same evidence and state| Act["Trusted adapter may observe"]
  Revalidate -->|replaced or changed| Deny
```

## Surfaces, backends and operations

| Surface | Backend | Observation (dispatchable) | Consequential (preview only) |
|---|---|---|---|
| `browser` | `isolated_browser_context` | `observe_page`, `capture_screenshot` | `navigate`, `fill_form`, `submit_form`, `click`, `upload_file`, `download_file`, `send_message` |
| `desktop` | `controlled_desktop_target` | `observe_window`, `capture_screenshot` | `click`, `invoke_app_action` |

`capture_screenshot` belongs to both surfaces but is only admitted with that
surface's own evidence and controls. An operation proposed for the wrong
surface denies with `unsupported_surface_operation`.

Prohibited operations — `mail_delivery`, `scheduled_mail_delivery`,
`smtp_submit`, `alternate_mail_delivery` — are rejected before the evidence,
preview or approval fields are examined, so no grant, approval, configuration
or product setting can lift the denial. This is a non-overridable effect, not a
policy choice. Sequence-level mail-send detection across several adapter steps
remains the adapter's obligation; this contract denies the delivery step and
documents the residual trust limit.

## Required controls

One set per surface; a caller cannot reduce either set.

| Surface | Control | What the probe must have verified |
|---|---|---|
| browser | `isolated_browser_profile` | Separate temporary profile; no host password store or profile reuse |
| browser | `egress_enforcement_all_subresources` | DNS/IP, redirect, WebSocket and download egress enforced for every subresource, not just the top-level navigation |
| browser | `download_quarantine` | Downloads remain quarantined until policy and type checks |
| browser | `credential_exclusion` | No ambient host credentials or cookies injected into the context |
| desktop | `os_accessibility_permission` | The required OS input/accessibility permission is actually granted |
| desktop | `os_screen_capture_permission` | The required OS screen-capture permission is actually granted |
| desktop | `target_window_verified` | The concrete application/window was identified and verified |
| desktop | `protected_content_excluded` | Protected/secure windows are excluded from observation and input |

Missing controls deny with `missing_control` and list every missing control in
canonical order. In particular, browser evidence without verified egress
control over subresources, or desktop evidence without the required OS
permission, is refused rather than simulated.

## Evidence

`TrustedInteractionHost` is the only writer. Per probe it records:

* surface, backend, owning principal and the canonical target:
  `context_id` (isolated browser context or desktop session), `target_id`
  (concrete tab/window), and `state_sha256` (bounded actual-state fingerprint);
* the mandatory controls and OS permissions actually verified;
* the configuration generation and authority epoch in force at probe time;
* a SHA-256 evidence digest, `candidate`/`verified`/`revoked` status and expiry.

One record is active per surface; browser and desktop can be active
independently. `rotate_configuration()` and `rotate_authority()` make older
records stale rather than silently reusable. `deactivate()` withdraws a
surface; `revoke()` marks one record permanently unusable. There is no path,
window title, CSS selector, URL or application name in target identity.

## Previews and approvals

Consequential operations are only *prepared* here.

* `mint_preview()` is a host-only operation over the active, verified evidence.
  It binds owner, surface, operation, canonical target, state fingerprint,
  configuration generation, authority epoch, issue time and expiry into a
  canonical digest.
* `record_approval()` binds one trusted approval to exactly one host-minted
  preview: preview ID, target, state, operation, generation, epoch and expiry.
* A request must present the exact stored preview and the exact stored
  approval. Fabricated, altered, stale-epoch, expired or cross-preview records
  deny; a changed target or state fingerprint denies before the preview is
  considered.

Even when preview, approval and the P05 durable journal are all present, the
decision carries `dispatch_permitted = false` for every consequential
operation. This contract never dispatches a consequential action; a later
P05 integration must obtain its own single-use dispatch claim.

## Decision order

`InteractionAdmission.decide()` is pure and synchronous; it never acts. It
denies on the first failing condition:

1. prohibited mail-delivery operation → `denied_mail_delivery`
2. operation not supported by the surface → `unsupported_surface_operation`
3. caller deadline passed → `deadline_exceeded`
4. no active evidence for the surface → `no_supported_backend`
5. `candidate` evidence → `candidate_evidence`; `revoked` → `evidence_revoked`
6. request or evidence generation differs from the host's → `stale_generation`
7. request or evidence authority epoch differs → `stale_authority_epoch`
8. evidence expired on the host clock → `expired_evidence`
9. different owner → `owner_mismatch`
10. different isolated context → `context_mismatch`
11. different concrete target → `target_mismatch`
12. changed state fingerprint → `stale_target_state`
13. any mandatory control missing → `missing_control`
14. consequential: preview missing/mismatched/expired → `preview_required`,
    `preview_mismatch`, `preview_expired`
15. consequential: approval missing → `approval_required` (effect
    `approval_required`); mismatched/expired → `approval_mismatch`,
    `approval_expired`
16. durable journal unavailable → `durability_unavailable`
17. observation: `allow` with `dispatch_permitted = true`; consequential:
    `allow` with `dispatch_permitted = false`

`require()` returns only a dispatchable observation and otherwise raises
`InteractionNotAdmittedError` carrying the decision. `revalidate(decision,
request)` re-evaluates an admitted observation immediately before the adapter
acts and denies when the evidence was deactivated, replaced or the target state
changed (`evidence_replaced`, or the specific stale/mismatch reason).

## Diagnostics and privacy

`InteractionAdmissionDecision.as_diagnostics()` is JSON-safe and redacted. It
contains only the contract version, effect/reason, surface/operation/backend
enum values, control names, generation numbers, authority epochs, identity-
match booleans, preview/approval presence and `dispatch_permitted`. Evidence,
owner, context and target identifiers, state and evidence digests, model hints
and coordinates are excluded; error messages contain only the stable reason.

Unknown values are rejected, never coerced. Requests forbid extra fields,
bound deadlines to finite non-negative instants, bound coordinates, and reject
control characters in model hints. Evidence, preview and approval records
require lowercase 64-hex digests, finite ordered timestamps and matching
surface/backend/target shapes.

## Example

```python
from uuid import uuid4

from yantra.tools.interaction import (
    InteractionAdmission,
    InteractionBackend,
    InteractionOperation,
    InteractionRequest,
    InteractionSurface,
    InteractionTarget,
    REQUIRED_CONTROLS_BY_SURFACE,
    TrustedInteractionHost,
)

host = TrustedInteractionHost()  # trusted bootstrap only
evidence = host.record_evidence(
    surface=InteractionSurface.BROWSER,
    backend=InteractionBackend.ISOLATED_BROWSER_CONTEXT,
    owner_id=owner_id,
    target=InteractionTarget(
        surface=InteractionSurface.BROWSER,
        context_id=context_id,
        target_id=tab_id,
        state_sha256=observed_state_digest,
    ),
    controls=REQUIRED_CONTROLS_BY_SURFACE[InteractionSurface.BROWSER],
    evidence_sha256=probe_digest,
)
host.activate(evidence.evidence_id)

admission = InteractionAdmission(host)
decision = admission.require(request)  # observations only; raises on denial
# Immediately before the adapter acts:
admission.revalidate(decision, request)

preview = host.mint_preview(
    owner_id=owner_id,
    surface=InteractionSurface.BROWSER,
    operation=InteractionOperation.SUBMIT_FORM,
    target=evidence.target,
)
approval = host.record_approval(preview, approver_id=approver_id)
# decide() then yields at most a prepared outcome; dispatch stays false until P05.
```

## Registered observation tools

`yantra.tools.interaction_tools` wires the observation half of this contract to
ordinary read-only tool registrations. It exposes exactly two tools and
nothing else:

| Tool | Scope | Surface | Operation |
|---|---|---|---|
| `browser.observe_page` | `browser.observe` | `browser` | `observe_page` |
| `desktop.observe_window` | `desktop.observe` | `desktop` | `observe_window` |

No navigation, click, form, upload, download, message or mail tool is built or
registered. Consequential interaction remains disabled until the P05 durable
dispatch journal, exactly as in the admission contract.

Construction is an explicit, trusted host step. `build_interaction_observation_tool`
requires an active `verified` controller record for the selected surface whose
owner equals the host-supplied owner, and it fixes the canonical target and
state fingerprint from that record. The input model is empty: owner, surface,
backend, target, state, controls and limits are host facts and never appear in
the schema, so a model cannot select or widen any of them. The definition is
registered with an explicit `ToolRegistry.register` call and carries the own
scope and the fixed `owner_id`, so the engine's existing owner/scope ceiling
still applies before the executor runs.

The host supplies an `ObservationBackend` for one surface:

```python
class ObservationBackend(Protocol):
    surface: InteractionSurface

    def observe(
        self, *, target: InteractionTarget, max_text_bytes: int, deadline: float
    ) -> BackendObservation: ...
```

`BackendObservation` carries the text and the target/state the backend
*actually* observed. A backend for one surface cannot serve the other; a
missing, wrong-surface or non-conforming backend is rejected at construction,
so there is no useful runtime action without a real platform backend.

Per invocation the tool:

1. rejects a changed backend surface;
2. builds the admission request from the fixed target, the host's current
   configuration generation and authority epoch, and a bounded deadline;
3. requires an `allow` observation decision with dispatch permitted;
4. revalidates immediately before calling the backend;
5. calls `observe(target=..., max_text_bytes=..., deadline=...)`;
6. rejects any result that is not a `BackendObservation` or whose reported
   target/state differs from the admitted target, before reading its text;
7. revalidates the controller again, so a deactivation, replacement, state
   change or deadline expiry during the call denies the result;
8. accepts only strict UTF-8 text without NUL/control characters, within both
   the text byte ceiling and the declared canonical-JSON output ceiling, and
   returns it with a SHA-256 digest and byte count.

Every denial is one fixed code and message. No owner, context, target, evidence
identifier, backend name, credential, cookie, header, browser profile data or
raw OS/backend exception text is returned. Text is untrusted data; it is never
parsed, followed or treated as instructions.

Because the target and state are fixed at construction, a navigation or window
change makes the observation fail closed with `target_changed` until the host
re-probes the controller and rebuilds the registration. Restarting either side
does not restore authority.

## Integration prerequisites

This contract is not wired into the runtime. Before any adapter treats a
consequence as dispatchable or claims a platform capability:

* A real browser adapter (isolated Playwright context, per-surface resource
  bounds, download quarantine, egress enforcement for every subresource) that
  produces the evidence records described here and implements
  `ObservationBackend` with actual post-observation target reporting.
* A real desktop adapter per OS that verifies the concrete app/window, checks
  the actual OS permissions before each action and observation, excludes
  protected content, reports the actually observed window and fails explicitly
  when the platform has no supported control.
* The P05 durable effect journal and single-use dispatch claim, plus a later
  contract version that permits consequential dispatch. Nothing in this module
  debits an occurrence, issues a claim or records an effect.
* Runtime composition with policy, approvals, workspace leases and resource
  admission.
* Platform-specific validation. No cross-platform claim is made from a macOS
  unit run.

## Verification

Focused suites:

* `uv run pytest tests/unit/test_v1_interaction.py` — 59 tests covering
  observation admission for both surfaces, absent/deactivated/candidate/revoked
  evidence, surface-operation mismatch, every mandatory browser and desktop
  control, generation/authority/expiry/deadline denial, owner/context/target/
  state substitution, model hint and coordinate non-authority, preview and
  approval provenance, changed state, expiry, fabricated and cross-preview
  evidence, durability unavailability, no consequential dispatch, prohibited
  delivery precedence, revalidation, redacted diagnostics and strict data-
  contract rejection.
* `uv run pytest tests/unit/test_v1_interaction_tools.py` — 29 tests covering a
  normal engine-dispatched observation for both surfaces, empty input schema,
  foreign-owner and missing-scope denial before dispatch, absent/deactivated
  backend, changed target and state, missing control, expired evidence and
  authority rotation, non-conforming backend results, target mismatch, backend
  exception redaction, oversized and control-character text, output ceiling,
  deadline enforcement around the backend call, evidence change during the
  call, constructor/backend validation, explicit registration and the
  observation-only tool surface.

Static checks: `uv run ruff check`, `uv run ruff format --check` and
`uv run pyright` (strict) over the source modules.

## Known limitations

* Admission is only as sound as the trusted controller probe and backend
  report; this module cannot detect a false probe or a backend that lies about
  the target it observed. Returned text is whatever the trusted backend
  observed, so the backend must exclude credentials, headers, profile data and
  protected content; this contract cannot redact page-rendered secrets.
* Previews, approvals and evidence are process-local. A restarted process has
  no active capability until a new probe is recorded, which is intentional.
* A registered tool is pinned to the target/state observed at construction;
  any change requires a fresh probe and a rebuilt registration.
* Sequence-level mail-send detection is not modelled: a delivery operation is
  denied, but a chain of generic clicks that ends in a provider send UI is a
  residual adapter risk documented by §8.5.
* No browser backend, desktop driver, OS permission check, journal or runtime
  composition is implemented, so no macOS, Windows or Linux capability claim
  is made. The tests use fixture backends only.

A registered observation tool pins the evidence ID and activation revision.
Replacing or reactivating controller evidence requires a fresh registration.
