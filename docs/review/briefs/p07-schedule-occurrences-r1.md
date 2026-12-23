FORCE-Task: T-F11-schedule-occurrences
FORCE-Domain: scheduling

# Goal
In /Users/rishitsingh/Coding /Yantra implement pure (no I/O, no storage) schedule occurrence computation in new file src/yantra/workflows/schedule.py. Spec dream_build.md §15.3, §15.4, §15.6 (lines 2936-2989). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- Stdlib `zoneinfo` + `datetime` only. Windows lacks a system tz database: add dependency `tzdata>=2024.1; sys_platform == "win32"` to pyproject.toml `dependencies` and run `uv lock` (update uv.lock). Nothing else in pyproject.
- `ScheduleDefinition{schedule_id (UUID), version:int>=1, owner_id, tenant_id, timezone: IANA name validated via ZoneInfo (reject unknown/"localtime"), recurrence: Recurrence, enabled: bool, overlap: OverlapPolicy(no_overlap default | skip | defer), gap_policy: GapPolicy(skip default | shift_forward), fold_policy: FoldPolicy(first default | second | both), catch_up_cap: int default 3 max 3... allow 0..3 (prototype cap 3), catch_up_window_seconds bounded (default 86400, max 7 days), target: pinned agent or workflow ref string "name@version"}` frozen pydantic.
- `Recurrence` typed, not RFC5545 text: `Daily{times: tuple[time,...] (1..24, naive local wall times, unique sorted)}`, `Weekly{weekdays: 1..7 set, times}`, `Interval{every_minutes: 5..10080, anchor_local: datetime naive}`. Bounded.
- `Occurrence{schedule_id, schedule_version, local_time (naive), fold: 0|1, utc: aware UTC datetime, occurrence_id: str}` where occurrence_id = sha256 hex of canonical JSON `{"schedule_id","version","local":iso,"fold":n,"utc":iso}`.
- Functions: `next_occurrence(defn, after_utc) -> Occurrence|None` (strictly after), `occurrences_between(defn, start_utc, end_utc, limit) -> tuple[Occurrence,...]` bounded by limit<=1000, `due_occurrences(defn, last_evaluated_utc, now_utc) -> DueResult{run: tuple[Occurrence,...], missed: tuple[Occurrence,...]}` applying catch-up cap (most recent `catch_up_cap` within window run, older ones reported missed, never implied success), and disabled => nothing. DST: nonexistent local time => skip or shift to first valid instant after gap; ambiguous => fold first/second/both (both yields two unique UTC instants). All inputs must be aware UTC; naive input raises.
- Errors: typed `ScheduleValidationError(YantraError)` generic messages.

# Scope
May create/edit only: src/yantra/workflows/schedule.py, tests/unit/test_v1_schedule_occurrences.py, pyproject.toml (the one dependency line), uv.lock. Do NOT create or edit src/yantra/workflows/__init__.py (another worker creates it concurrently; import via `yantra.workflows.schedule` — if the package dir does not exist yet, create only an empty-free namespace by making the directory with schedule.py; the other worker adds __init__.py). Off-limits everything else and dream_build.md. Do not stage or commit.

# Red first
Tests with America/New_York and Europe/London: spring-forward 02:30 skipped (gap skip) vs shifted to 03:00 (shift_forward); fall-back 01:30 first/second/both distinct UTCs and distinct occurrence ids; occurrence id stable across calls and changes with version; restart after 10 missed daily occurrences runs at most 3 and reports the rest missed; outside window all missed; naive datetime raises; unknown zone rejected.

# Checks
uv run pytest -q tests/unit/test_v1_schedule_occurrences.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright ; uv sync --locked

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
