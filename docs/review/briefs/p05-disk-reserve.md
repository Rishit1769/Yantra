FORCE-Task: T-F08-disk-reserve
FORCE-Domain: sqlite-persistence
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Disk reserve lifecycle is a separate module and does not edit the concurrent SQLite adapter foundation.

## Goal
Implement safe local emergency reserve file lifecycle for P05 in /Users/rishitsingh/Coding /Yantra. Read current Git and approved §12.8. The SQLite foundation worker owns separate files.

## Decisions already made
Use an explicit trusted database/workspace directory policy, actual same-volume allocated reserve, bounded writes and fsync, safe closed behavior on unavailable allocation evidence, and truthful ENOSPC outcomes. Charge required dataset growth and margin before admitting consequential writes. Release reserve once under controlled pressure, prevent new consequential operations until safely recreated, and test near-capacity behavior with injections. Ownership, filesystem identity and change checks remain trusted. Do not fill the host disk or touch real user databases.

## Code map
src/yantra/tools/workspace.py has no-follow safe filesystem patterns. Scope to new store helper module; transactional writer wiring and backup/restore come later.

## Scope
Only src/yantra/storage/disk_reserve.py, tests/unit/test_v1_disk_reserve.py, docs/architecture/sqlite-emergency-reserve.md. No actual disk exhaustion, arbitrary path removal, SQLite changes, network, dependencies, deployment, credential data or other files. Preserve the approved spec. Do not commit or push.

## Red first
Verify allocated byte evidence on a small temp file, denied on insufficient space or unproven allocation, release once and guarded recreation, cross-root/symlink rejections, injected allocation/stat/fsync failures and no writes outside the trusted temp root.

## Checks
Focused pytest, Ruff and strict source Pyright with uv. Report platform facts.

## Parity
Inject disk pressure; do not run host-wide stress. No claimed Windows parity unless directly verified.

## Reply
List changes, checks and remaining writer integration obligations.
