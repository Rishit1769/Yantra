FORCE-Task: T-F09-effect-journal-writer
FORCE-Domain: sqlite-persistence

# Goal
Finish the current SQLite writer integration after worker time limit. Repository: /Users/rishitsingh/Coding /Yantra. Inspect Git and preserve existing diff. Do not commit, push or deploy.

## Delta
The orchestrator ran 43 scoped tests plus lint successfully. Use existing implementation; no broad rediscovery. Approved dream_build.md lines 2288–2341 and 2491–2509. Independently check that persisted lease, approval and effect commands through the adapter refer to an existing run/session of the same authenticated owner and tenant, before writes on the same dedicated writer. If missing, add a small check via existing runs/sessions join and regression for foreign/absent run. Do not introduce a second connection or fake caller authority. Verify the immutable migration checksum and backup table map. Finish quickly with exact focused results and LANE NOTES. Preserve failed-to-start and reserve invariants; document remaining runtime dispatch.

## Scope
Existing effect-writer diff only. Do not edit effect_sql.py, artifact or PostgreSQL code. If existing fixture setup needs an actual run, update this task's fixture. Run focused SQLite and effect tests, Ruff, strict Pyright.
