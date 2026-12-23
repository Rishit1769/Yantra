FORCE-Task: T-F09-effect-journal-writer
FORCE-Domain: sqlite-persistence

# Goal
Wire the reviewed effect journal to the real SQLite adapter and verified reserved writer. Repository: /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant files first. Do not commit, push or deploy.

## Decisions already made
Approved spec dream_build.md lines 2288–2341, 2491–2509, 2580–2600 and 2712–2737. bdc3718 adds same-volume reserve admission; 14f0cd4 gates main schema migration; committed HEAD effect_sql.py has reviewed A, B, C, approval/fence provisioning and predispatch proof. Another lane is currently editing effect_sql.py only for evidence reads. Use its committed schema baseline; do not edit/stage effect_sql.py. Add an immutable additive main SQLite ledger migration with complete current effect tables, not a live reference to a future mutable DDL list. Guard old fixture schemas, preserve v1/v2 checksums, and keep sqlite_backup table-set verification in sync. Typed principal-bound adapter operations route grants, lease and A/B through ordinary capacity and settlement/predispatch through the protected critical lane. Require configured measured reserve to declare or admit new consequential work. Settling previously authorized effects must remain possible under emergency headroom. Keep external dispatch, provider queries, retry-authority provisioning and recovery reads outside this unit. Do not allow arbitrary callbacks from public trust boundaries.

## Scope and checks
Allowed sqlite.py, sqlite_backup.py, new sqlite_effects.py or immutable SQL module, narrowly related SQLite fixture updates if necessary, tests/unit/test_v1_sqlite_effect_writer.py and relevant SQLite storage docs. Verify v2→v3 backup and immutable checksums, effect schema reopen, typed owner-scoped A/B/C flow using real writer and injected fixtures, no capability/dispatch when reserve unproved, pressure behavior, awaits outside transactions, and guarded critical settlement. Run applicable SQLite/effect tests, Ruff check/format and strict Pyright. Report exact checks, provenance of migration SQL, and concise LANE NOTES.
