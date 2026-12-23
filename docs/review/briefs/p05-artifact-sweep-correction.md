FORCE-Task: T-F08-artifact-sweep
FORCE-Domain: artifact-persistence

# Goal
Correct bounded listing and progress of the existing sweep draft in /Users/rishitsingh/Coding /Yantra. Check current Git and partial implementation first. Keep the existing safety checks and useful tests.

# Decisions already made
Approved spec 2601–2607. The current sorted os.listdir allocates every name and truncates before later entries. Repeated SELECT ORDER BY LIMIT starts at old tombstones even after their content is permanently absent. Introduce a bounded private progress mechanism for one bound sweeper so repeated small passes eventually consider entries behind retained, absent, malformed, or recent candidates. Prefer bounded descriptor-relative scandir traversal with at most the configured scan window consumed each pass and explicit closure of retained iterators on wrap, close and failure. Keep progress host-local and do not expose names/paths. Use keyset progress for tombstone candidates, or avoid a separate tombstone scan by classifying encountered physical digests under the fresh exclusive SQLite transaction. No full-directory materialization or offset rescans that grow without bound. Recheck the sweeper's exact directory device/inode against the configured stager, including replacement of the configured path. A missing writer root fails closed. Preserve no-follow/sticky privacy and current exclusive lease/reference checks. No new migrations, policy knobs or periodic scheduler.

# Scope
Same scoped artifact sweep files. Do not edit engine.py, checkpoint_runtime.py, Prisma files or shared SQLite migration. No commit/push.

# Red first
Reuse one bound sweeper with limit one. A protected or absent earlier candidate must not stop later eligible cleanup across repeated calls. Exercise malformed/retained leading staging entries and a replaced same-path root. Assert bounded directory work via controlled iterator counting. Allow repeatable clean wrap and preserve existing corruption/missing/root/lease tests.

# Checks
Focused sweep and artifacts, Ruff and scoped strict Pyright. Report actual checks and LANE NOTES.
