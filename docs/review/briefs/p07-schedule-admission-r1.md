FORCE-Task: T-F11-schedule-admission
FORCE-Domain: scheduling

# Goal
In /Users/rishitsingh/Coding /Yantra add durable schedule admission on the SQLite adapter: persisted schedule definitions, atomic unique occurrence claims linked to a fresh run id, restart recovery within bounded catch-up, and an event-driven next-due computation. Builds on verified src/yantra/workflows/schedule.py (commit 39b9484). Spec dream_build.md §15.3, §15.4, §15.6 (lines 2936-2989) and AC §15.5.1 bullet 3 ("Schedule restart does not duplicate a firing; missed runs obey configured catch-up limit"). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- Additive SQLite migration 7 in a new frozen module src/yantra/storage/sqlite_schedule_schema.py (pattern: sqlite_memory_schema.py + how migration 6 was added in src/yantra/storage/sqlite.py `_MIGRATIONS`, `SCHEMA_VERSION`, and src/yantra/storage/sqlite_backup.py `_TABLES_BY_VERSION` — add version 7 table set). Never modify migrations 1-6 or their checksums. Tables: `schedule_definition(owner_id, tenant_id, schedule_id, version, definition_json, definition_digest, enabled, next_due_utc, last_evaluated_utc, updated_at, PK(owner,tenant,schedule_id))`, `schedule_occurrence(owner_id, tenant_id, occurrence_id PK-unique per scope, schedule_id, schedule_version, local_time, fold, due_utc, state CHECK IN ('claimed','missed','completed','failed','cancelled'), run_id UNIQUE NULL, claimed_at, settled_at)`. Index on (owner, tenant, next_due_utc) for earliest due.
- New module src/yantra/storage/sqlite_schedule.py with `SQLiteScheduleStore` bound to the principal (exposed as `storage.schedules` property in sqlite.py, mirroring `storage.memory`), all writes via the existing single writer and `BEGIN IMMEDIATE`: `upsert(defn: ScheduleDefinition)` (version must increase; on edit, unclaimed future occurrences are irrelevant since claims are only made when due; already-claimed rows are preserved), `disable(schedule_id)`, `earliest_due() -> datetime|None`, `claim_due(now_utc) -> tuple[ClaimedOccurrence{occurrence, run_id}]` which, per enabled schedule with next_due_utc<=now, calls `due_occurrences(defn, last_evaluated_utc, now)`, inserts `run` items as 'claimed' with fresh uuid4 run_id and `missed` as 'missed' using INSERT that ignores existing occurrence_id (unique key => restart/concurrent callers never duplicate), enforces overlap policy no_overlap/skip (if a previous claimed occurrence of the same schedule is still 'claimed', new ones are recorded 'missed' (skip) or left unclaimed for later (defer)), then sets last_evaluated_utc=now and next_due_utc=next_occurrence(defn, now). Returns only rows newly claimed in this call. `settle(occurrence_id, state)` for completed/failed/cancelled. Bounded: at most 64 schedules processed per claim call, ordered by next_due_utc.
- Clock: callers pass aware UTC `now`; no polling loop in this task. Provide `next_wake_delay(now) -> float|None` from earliest_due for the host timer (monotonic waiting is the host's job).
- No scheduled email sending is introduced; schedules only reference pinned targets.

# Scope
May create/edit: src/yantra/storage/sqlite_schedule_schema.py, src/yantra/storage/sqlite_schedule.py, src/yantra/storage/sqlite.py (migration registry + property only), src/yantra/storage/sqlite_backup.py (version map only), tests/unit/test_v1_sqlite_schedule.py, existing SQLite migration/version tests that assert SCHEMA_VERSION==6 (update to 7 only), docs/architecture/sqlite-storage.md and docs/architecture/workflows.md (schedule section). Off-limits: src/yantra/workflows/execution.py and __init__.py (another worker), schedule.py semantics, src/yantra/agents, dream_build.md. Do not stage or commit.

# Red first
Tests: v6 database upgrades to v7 with verified snapshot; claim_due twice / after reopen (restart) returns the occurrence only once; 10 missed daily occurrences after reopen => 3 claimed, 7 missed; no_overlap with an unsettled claim records new due as missed; version edit preserves already claimed row; foreign tenant cannot see/claim; earliest_due/next_wake_delay correct.

# Checks
uv run pytest -q tests/unit -k "sqlite or schedule" ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
