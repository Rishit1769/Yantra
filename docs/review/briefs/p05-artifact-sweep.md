FORCE-Task: T-F08-artifact-sweep
FORCE-Domain: artifact-persistence

# Goal
Implement bounded local sweeping for staged orphans and eligible tombstoned artifact blobs in /Users/rishitsingh/Coding /Yantra. Before editing confirm Git status, HEAD contains verified artifact writer, reads, and backup, and inspect only the named modules.

# Decisions already made
Spec 2601–2607. Reuse the protected artifact root, exact content-addressed names, and shared single SQLite writer. A bounded trusted-host sweep accepts no caller path or authority. Recheck store-wide live leases, committed active references across owners, tombstone age, and unresolved deletion dependencies before any unlink. Compute and act under an exclusive fresh boundary preventing a compliant publication or lease writer from interleaving. An orphan with no metadata is separate from tombstone cleanup; it is removable only when its protected entry is older than grace and no reference or live lease exists. Missing, corrupt or tampered evidence fails closed or defers cleanup. Use no-follow directory-relative operations and verify exact node identity, privacy and regular-file type; never remove symlinks, unknown filenames, side files or roots. Be crash/retry safe and retain durable tombstones. Bounded batch and sanitized report with no private paths or other owners' data. No periodic scheduler, transport, restore changes, or external calls.

# Code map
src/yantra/storage/artifact_bytes.py trusted stager and directory APIs; artifact_leases.py evaluate_artifact_cleanup_eligibility and fresh evidence; sqlite_artifacts.py single writer composition; SQLiteStorage.artifacts.

# Scope
Only src/yantra/storage/{artifact_cleanup.py,artifact_bytes.py,artifact_leases.py,sqlite_artifacts.py}, tests/unit/test_v1_artifact_sweep.py, docs/architecture/artifact-sweep.md. Preserve existing APIs and migration hashes. No commits or push.

# Red first
Exercise real disposable writer and roots. One retained active duplicate or live cross-owner lease prevents physical deletion, exact old orphan/tombstone becomes eligible, newer orphan and dependency-blocked content survive, symlink and layout changes refuse, repeated cleanup is idempotent. No live user data. Confirm the rollback/error path leaves conservative pending state.

# Checks and parity
Targeted sweep, existing writer/lease/read suites, Ruff and strict Pyright. Report actual results and LANE NOTES.
