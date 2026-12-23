FORCE-Task: T-F08-sqlite-reserve-writer
FORCE-Domain: sqlite-persistence

# Goal
Integrate proven emergency storage allocation with SQLite writer admission and critical settlement. Repository: /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant source. Do not commit, push or deploy.

## Decisions already made
Approved dream_build.md lines 2310–2327 and 2580–2602. c67f2fb provides DiskReserve allocation/admit/release/recreate with proof, f64370a adds reserved queue slots/private settlement, 1dfe2ef adds WAL pressure. Use a trusted host-provisioned same-volume reserve when this durability guarantee is selected, positively verify it against the actual SQLite database directory/device, and expose truthful verification capability. Serialize space checks on the writer and account for bounded predicted SQL/receipt growth. Under pressure deny ordinary writes and new consequential admission; allow bounded critical settlement only according to measured capacity and release the reserve at most once when necessary. Keep ordinary admission stopped until reserve is recreated and pressure clears. Missing/unverified capacity must fail closed for consequential actions. Existing ordinary local database mode remains usable without declaring guaranteed effect durability. Actual effect schema binding, runtime dispatch and artifact demand use separate integration units.

## Scope and checks
Only src/yantra/storage/{sqlite,disk_reserve}.py, new tests/unit/test_v1_sqlite_reserve_writer.py, focused related SQLite tests if needed, docs/architecture/{sqlite-storage,sqlite-emergency-reserve}.md. Preserve one writer, critical fairness and exception/cancellation ownership. Prefer injected deterministic space evidence for pressure/ENOSPC fixtures, plus real allocation close/reopen where supported. Ensure scope-safe directory ownership and no unrelated file deletion. Test unsupported/mismatched reserve, positive normal admission, low-space refusal, critical release once, verified recreation/recovery and persistent ENOSPC uncertainty. Run focused SQLite suites, Ruff and strict Pyright, and report exact commands and LANE NOTES.
