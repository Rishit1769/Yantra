FORCE-Task: T-F09-recovery-journal-admission
FORCE-Domain: effect-recovery

# Goal
Connect verified journal snapshots to the existing recovery admission contract. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and relevant sources. Do not commit, push or deploy.

## Decisions already made
d92282e verifies safe checkpoint, epoch, retained evidence, original run and new budget. c29e992 reads complete owner/tenant/run journal snapshots, distinguishing before-B proof and accepted/unknown attempts. Approved dream_build.md lines 2634–2688 and 2750–2776. Add a narrow trusted pure binding layer accepting a complete verified snapshot and invoking existing propose_recovery without letting caller-supplied attempt classifications override it. Match snapshot scope to checkpoint and authority. Map every supported journal status explicitly; missing or accepted/unknown/outbound without receipt all hold recovery. Use only opaque digest references backed by the joined verified snapshot, and require current explicit evidence/approval input where retention or choice requires it. Snapshot grant metadata must not act as a fresh permit or copy old authority into the new run. No automatic retry, writer, database schema change, network query, or execution. The caller still needs a fresh scoped lifecycle read and admission CAS before running.

## Scope and checks
Only new src/yantra/runtime/recovery_journal.py, tests/unit/test_v1_recovery_journal_admission.py and docs/architecture/recovery-journal-admission.md. Include real SQLite read fixture integration if reuse is straightforward. Test wrong scope, incomplete/over-bound evidence, accepted/unknown denial, proven non-dispatch and legitimate linked recovery. Run relevant tests, Ruff and strict Pyright. Report exact checks and concise LANE NOTES.
