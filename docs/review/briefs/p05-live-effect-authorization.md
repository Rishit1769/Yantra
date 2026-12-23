FORCE-Task: T-F09-live-effect-authorization
FORCE-Domain: effect-recovery

# Goal
Close exactness and authority sampling gaps in transaction A before writer integration. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and relevant source. Do not commit, push or deploy.

## Delta
64f8483 added A, 6277840 sampled current authority under the lock for B, c3edd57 added C. Approved dream_build.md lines 2490–2508 and 2712–2737 require exact proposal target/account/operation and current policy/fence/deadline before dispatch. A currently checks a pre-lock TrustedAuthority snapshot and requires exact equality with prebuilt request timestamp, making a trustworthy dynamic sampling path unavailable. Add an internal bounded local sampler under BEGIN IMMEDIATE. Preserve request digest semantics while deriving effective persisted timing and claim expiry from trusted state. Reject future caller time, and ensure a backdated request cannot bypass expired approval, fence or live policy. Verify the LogicalEffect target and operation against the exact approved GrantProposal before creating outbound intent. The proposal supplies resource and tool_name; use a documented exact canonical operation binding, with no enum translation from caller input. Fixture-only mail operations should use draft creation names instead of send-like names. Add regressions to show mismatched resource and operation fail before approval consumption. Keep all external delivery unavailable.

## Scope and checks
Only effect_sql.py, effect_contract.py, their targeted authorize/redeem/settle/contract tests and relevant effect architecture docs. No writer, SQLite host, approval minting, runtime or network edits. Fixture updates preserve prior test intent. Run A/B/C and contract suites, Ruff check/format, strict Pyright and full suite if clean. Report results and concise LANE NOTES.
