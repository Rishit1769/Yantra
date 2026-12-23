FORCE-Task: T-F04-indexed-context-history
FORCE-Domain: context-compiler

# Goal
Close actual payload working-bound and cursor/tool-pair gaps in the uncommitted SQLite history window. Repository /Users/rishitsingh/Coding /Yantra. Inspect Git and three existing draft files. Approved §§7.1–7.4, lines 1678–1740.

# Decisions already made
Keep exact scoped read transaction and existing session ordinal index. Current SQL fetchall retrieves payload values before the byte check, up to 64 full values even for tiny byte bounds. Have SQL omit oversized payload values before crossing the connection boundary and iterate without prefetching entire page payloads. Current arbitrary numeric cursor can begin inside a tool group and yield a tool-result-only window; refuse orphan/disconnected tool results and ensure a previously emitted cursor cannot expose a partial group. No broad table scan, no raw payload in errors. Preserve ordinary pagination and incomplete pending calls where no stored partner exists. Clean native API layering; actual storage view/runtime wiring remains separate.

# Code map
src/yantra/storage/sqlite_history.py HISTORY_WINDOW_QUERY, _iter_groups/_GroupBuilder and focused test. Keep sqlite.py unchanged while retained-memory is active.

# Scope
Existing three draft files only. No storage writer, runtime, creds, approved spec, staging, commit, push or deploy changes.

# Red first
Test exact cursor inside assistant/tool group refuses before rendering a standalone tool observation, ongoing legitimate paging remains linked, SQL does not load oversized values, indexed query parameters and bounded count verified.

# Checks
Run focused SQLite history/storage and context tests, Ruff lint/format and Pyright. Report actual counts.

# Parity
Maintain chronological ordering and existing whole-session storage interface.

# Reply
Changed files, exact checks and concise LANE NOTES. Do not stage.
