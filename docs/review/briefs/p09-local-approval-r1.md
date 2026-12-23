FORCE-Task: T-F14-local-approval
FORCE-Domain: remote-approval

# Goal
In /Users/rishitsingh/Coding /Yantra implement the v1.0.0 baseline independent local approval for remote-originated consequential actions. Spec dream_build.md §22.4 (lines 3880-3921) and §21.5 last paragraphs. Reuse existing approval contracts in src/yantra/tools/approvals.py (ApprovalPreview, approval_preview_digest, ApprovalRequest, ApprovalDecision, ApprovalStore). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New file src/yantra/remote/approval.py. `LocalApprovalChallenge{challenge_id, owner_id, host_id, approval_id, action_digest (approval_preview_digest of host-rendered preview), policy_version, grant_version, expires_at, nonce (32 bytes)}`; `LocalApprovalBroker(host_id, store: ApprovalStore, clock, rng)`:
  - `prepare(request: ApprovalRequest, preview: ApprovalPreview, *, owner_id, policy_version, grant_version, ttl<=5min) -> (challenge, notification_hint)` — preview is rendered from host state only; the hint for remote channels contains only an opaque reference and generic text ("Local confirmation required on <host alias>"), never preview content or reusable claims.
  - `decide(challenge_id, decision: allow|deny, *, local_session: LocalOwnerSession, presented_nonce, presented_action_digest)` — requires a `LocalOwnerSession` produced by an injected `LocalOwnerAuthenticator` Protocol (OS owner-authenticated local IPC; e.g. peer-credential check on a Unix socket / named pipe ACL on Windows — implement the Protocol and a stub `UnavailableAuthenticator` that always fails; real IPC transport is out of scope and documented as host composition). Verify owner/host/approval/action digest/policy+grant versions unchanged, not expired, nonce constant-time match, single use (CAS consume; second decision fails), then record ApprovalDecision in the store.
  - `remote_hint(approval_ref, channel_payload)` — always returns `LocalApprovalRequired` and never changes approval state (remote "yes" cannot approve).
  - If no authenticator is available: `prepare` still works but `decide` denies; configuration flag `local_only_required=True` default.
- Revocation: `invalidate_for_binding(binding_id)` / `invalidate(approval_id)` makes outstanding challenges unusable.

# Scope
May create/edit only: src/yantra/remote/approval.py, tests/unit/test_v1_remote_local_approval.py, docs/architecture/remote-approval.md (new). Do NOT edit src/yantra/remote/__init__.py (another worker owns it; I will add exports). Off-limits: other remote files, src/yantra/tools/* (read only), dream_build.md. Do not stage or commit.

# Red first
Tests: remote hint never approves; decide without authenticated local session denied; modified preview (digest mismatch), changed policy/grant version, wrong owner/host, expired, replayed nonce/second decide all denied; valid local decide records exactly one decision; invalidate makes challenge unusable; hint text contains no preview content.

# Checks
uv run pytest -q tests/unit/test_v1_remote_local_approval.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
