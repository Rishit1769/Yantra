FORCE-Task: T-F09-runtime-reconcile-host
FORCE-Domain: effect-recovery

# Goal
At /Users/rishitsingh/Coding /Yantra, inspect current Git and compose runtime recovery on the explicit LocalHost lifecycle after 93df802. Approved dream_build.md 2644–2653 and 2727–2777.

# Decisions already made
Actual host entry must load/verify exact scoped repository checkpoint and appropriate durable journal evidence through current ports, sample fresh trusted authority/clock, invoke existing proposal admission with host-configured verifier, and preserve prior terminal run. Any missing trusted input refuses and creates no new run or replay. Reuse existing protected adapters and local effect config, avoid a default arbitrary request-sourced snapshot/clock. A linked proposal with explicit budget is enough for this unit; execution start, external adapters and authorized release are separate. If a needed read port does not exist, report the exact gap rather than spoofing composition.

# Code map
src/yantra/runtime/host.py, checkpoint_runtime.py, recovery_journal.py, sqlite effect reader/storage ports. Other lanes do not touch runtime host.

# Scope
Only src/yantra/runtime/{host,recovery_journal,checkpoint_runtime}.py, focused host recovery tests, and existing recovery architecture docs. No SQLite persistence changes, production connectors, staging, commit, push, deployment or credentials. Preserve approved spec.

# Red first
Host entry refuses closed/memory/unwired authority, mismatched checkpoint or journal and unavailable evidence. Exact verified input yields a linked proposal and demonstrably cannot reopen or replay.

# Checks
Focused host, checkpoint, and recovery tests, Ruff and Pyright.

# Parity
Host owns adapter and authority. Preserve existing LocalHost construction and close behavior.

# Reply
Actual checks, concrete remaining gaps and LANE NOTES.
