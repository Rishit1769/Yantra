FORCE-Task: T-F09-recovery-effect-evidence
FORCE-Domain: effect-recovery

# Goal
Read a complete bounded owner/tenant/run-scoped snapshot of effect evidence for safe recovery and classify uncertain attempts conservatively. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git and related files. Do not commit, push or deploy.

## Decisions already made
d92282e defines a pure recovery gate requiring explicit scope and all attempts. a572c57 and prior effect_sql.py commits provide exact A/B/C and predispatch evidence. Spec dream_build.md lines 2634–2688 and 2710–2776. Add a read-only journal operation under one consistent SQLite transaction, or documented existing connection boundary. A failed, interrupted, incomplete or over-limit read must make recovery unavailable; never infer empty from inaccessible scope. Use explicit authenticated scoped run binding and bounded max+1 retrieval. Preserve distinct granted/claimed, outbound-intent, accepted, confirmed, partial, failed, predispatch and unknown evidence. Use exact joined persisted rows; missing/contradictory proof must become unresolved or integrity failure. An after-A claim is unresolved until revocation proof, an after-B claim with no committed receipt remains unknown, and accepted requires reconciliation before it is treated as completed. No provider lookup, mutation, credential exposure, active runtime wiring or automatic replay in this unit.

## Scope and checks
Only effect_sql.py, new tests/unit/test_v1_effect_recovery_evidence.py, docs/architecture/sqlite-effect-recovery-evidence.md. Use local fixture DB and established types, with no raw sensitive values. Test owner scoping, bounded completeness, counts/order, before-A/B/C crash classifications, proven no-external-request, accepted-versus-confirmed, mismatched/incomplete receipt evidence and no writer changes. Run focused A/B/C/recovery/evidence tests, Ruff and strict Pyright. Report exact checks and concise LANE NOTES.
