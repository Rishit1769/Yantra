FORCE-Task: T-F09-effect-reconcile
FORCE-Domain: effect-recovery

# Goal
In /Users/rishitsingh/Coding /Yantra review exact existing draft first, then close its caller-authority defect. Approved 2644–2653 and 2727–2777.

# Decisions already made
EffectReconciliation.trusted=True is caller controlled. Source enum and digest strings do not prove evidence. Remove the trust flag, require a separate host-owned verification input at propose_journal_recovery (outside deserializable requests) authenticating the exact canonical reconciliation and journal snapshot, authority scope and current epoch. Default absent/negative/mismatched proof fails closed. Retain strict scope, time, terminal-effect denial, linked run and separate explicit allocation. Preserve ordinary no-reconciliation callers. No network, released restore, or replay. Record host composition limits honestly.

# Code map
Current recovery.py, recovery_journal.py and tests/unit/test_v1_recovery_journal_admission.py. Follow established SQLite trusted authority pattern without touching it.

# Scope
Only the two runtime modules, focused recovery tests and the two existing modified recovery docs. No staging, commits, pushes, deployments, or credentials. Preserve spec.

# Red first
A caller can construct a canonical forged digest; no such assertion may succeed without a host verifier attesting the exact scope and semantics. Cover absent, negative and mismatched attestation and exact attested recovery.

# Checks
Focused recovery tests and Ruff/Pyright.

# Parity
Do not accidentally let pure request model instances grant authority.

# Reply
Record counts, limitations and LANE NOTES.
