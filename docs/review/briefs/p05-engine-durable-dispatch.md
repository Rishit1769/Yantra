FORCE-Task: T-F09-engine-durable-dispatch
FORCE-Domain: effect-recovery

# Goal
Connect one explicitly configured and exactly approved consequential tool path in the host-backed engine to committed A/B/C in /Users/rishitsingh/Coding /Yantra. Check git status, HEAD 0744639 or newer and the relevant files. Preserve all unrelated dirty worker outputs.

# Decisions already made
Approved spec 1205–1225, 1838–1885, 2490–2509, 2705–2737. Follow existing exact grant evaluation, scope ceiling, draft-only, fixed boundary/isolation and owner/policy/registration checks. Only a trusted host-supplied execution seam supports a concrete consequential operation; legacy, missing/unproven durability, privileged/unverified isolation or unsupported operations continue fail closed before dispatch. Agent or tool input supplies no new authority. Use one explicit existing exact trusted approval and a trusted exact run/task lease, persisted through SQLiteEffectJournal. A, not in-memory approval, is authoritative consumption. Exact registration and canonical validated arguments used in preview must be attached to the selected executor, and only the matching sealed post-B dispatch may invoke it. Do not grant credentials or add real provider calls. One existing run deadline plus bounded settlement allowance applies, including approval/lease persistence. Real cancellation after B must be reflected as unresolved rather than a safe replay. An UNKNOWN/uncertain C outcome cannot look like successful tool use or invite model continuation/retry. No retries or new integration types. Keep the existing safe in-process/worker paths for non-consequential tools.

# Code map
runtime/engine.py around run_with_host, execute_tool and _dispatch_authorization; runtime/durable_effects.py trusted A/B/C coordinator; runtime/host.py explicit effects support and live capability; storage/sqlite_effects.py persist_trusted_approval and provision_lease_fence; tools/execution.py and tools/approvals.py binding and preview. Existing exact playbook and transaction docs in domain primer. Preserve tool name/version, approval digests, action/account/resource/argument hash, lease epoch and owner/tenant all the way to the sealed executor.

# Scope
Only src/yantra/runtime/engine.py, a small dedicated src/yantra/runtime/engine_durable_effects.py if needed, tests/unit/test_v1_engine_durable_effects.py and docs/architecture/engine-durable-effects.md. Do not touch common SQLite, checkpoint modules, host composition or the spec. No commit/push. If design limits require a small typed boundary, keep it there and document it. Prefer a scoped first unit whose real writer path proves one exact controlled draft fixture.

# Red first
Use a fake executor and real temporary SQLite: exactly approved draft triggers one sealed call only after A/B persisted and returns known outcome only after C. Mismatch/revocation/reserve-off/unknown/cancellation never fall through to direct executor or retry.

# Checks
Run targeted suite, ruff and strict Pyright. Compare existing engine exact tool/approval tests without editing them.

# Parity
Real local SQLite reserve-backed fixtures, no provider or real credential. Check both supported known and unknown receipt paths and absence of dispatch on unsupported modes.

# Reply
Actual scoped checks and concise LANE NOTES, including remaining gaps if implementation was narrowed.
