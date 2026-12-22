# Remote approval boundary (YANTRA-remote v1.0.0 baseline)

Implements approved specification `dream_build.md` §22.4 and §21.5 for
remote-originated consequential actions.

## Contract

- A Telegram/Discord callback, relay signature or chat "yes" is an untrusted
  request hint only. It never creates, consumes or changes an approval.
- The host renders the exact `ApprovalPreview` from host state. The digest of
  that preview (`approval_preview_digest`) is bound into a single-use random
  `LocalApprovalChallenge` together with owner ID, host ID, approval ID,
  policy version, grant version, expiry (at most five minutes) and a 32-byte
  nonce.
- Remote channels receive only an opaque reference plus generic text
  (`Local confirmation required on <host alias> [ref:<challenge_id>]`). Preview
  content and reusable claims never leave the host.

## Decision path

`LocalApprovalBroker.decide` requires a `LocalOwnerSession` verified by an
injected `LocalOwnerAuthenticator`. Real transport is host composition:
OS owner-authenticated local IPC (Unix domain socket peer-credential check on
macOS/Linux, owner-only named pipe ACL on Windows). A stub
`UnavailableAuthenticator` fails closed, so `prepare` still works but every
`decide` is denied when no trusted local UI is composed.

Verification checks, in order: authenticator availability and session validity,
session host/owner match, constant-time nonce match, constant-time action digest
match, unchanged policy and grant versions (`update_versions` rotates them and
invalidates older challenges), expiry against the injected clock, then an atomic
single-use consume through `ApprovalStore.consume` (CAS). Any mismatch leaves
the challenge unusable and revokes the stored request. A second decision for
the same challenge fails. An explicit local `deny` returns a DENIED
`ApprovalDecision` and revokes the request.

`invalidate(approval_id)` and `invalidate_for_binding(binding_id)` make
outstanding challenges unusable immediately (binding revocation). Callers may
pass an optional `binding_id` to `prepare` to associate a challenge with a
channel binding.

## Configuration

`local_only_required` defaults to `True`. An absent local UI suspends or denies
rather than bypassing local approval. A separately authenticated mobile
approval mechanism is a prototype-only candidate and is not implemented.

## Known limitations

- Real local IPC transport (Unix socket / Windows named pipe server) is out of
  scope; only the authenticator Protocol, session model and fail-closed stub are
  implemented.
- The in-memory `InMemoryApprovalStore` records only approved consumption via
  `ApprovalStore.consume`; denials revoke the request and return the decision.
- Version state is tracked per owner in the broker instance (process-local).
