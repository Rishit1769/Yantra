FORCE-Task: T-F15-runtime-service
FORCE-Domain: runtime-service

# Goal
In /Users/rishitsingh/Coding /Yantra implement the owner-scoped persistent runtime service boundary: OS single-instance lock, protected discovery metadata, and an authenticated local IPC server/client with versioned handshake and per-method authorization, exposing the verified SDK facade (commit 1c4ca59, src/yantra/sdk/runtime.py) to CLI/TUI/desktop clients. Spec dream_build.md §23.2 and §23.6 (lines 3955-4058), AC §23.5.1 bullet 4. Run `git status --short` / `git log -3 --oneline` first. No new dependencies.

# Decisions already made
- New package files: src/yantra/runtime/service/ (__init__.py, lock.py, discovery.py, ipc.py, server.py, client.py).
- lock.py: `InstanceLock(path)` exclusive non-blocking OS lock acquired BEFORE opening the writer: POSIX `fcntl.flock(LOCK_EX|LOCK_NB)`, Windows `msvcrt.locking(LK_NBLCK)` on a lock file created with 0o600; second acquisition raises `InstanceAlreadyRunningError`; release in finally/close. Import fcntl/msvcrt conditionally by `sys.platform`.
- discovery.py: `InstanceMetadata{instance_id, protocol_version (e.g. "1.0"), schema_version, endpoint_kind: unix|loopback, endpoint (socket path or 127.0.0.1:port), pid, process_start_marker, created_at}` written atomically (temp + os.replace) with 0o600 into a per-owner state dir (dir 0o700; verify ownership/permissions on read on POSIX and refuse world/group-readable files); NO secrets in metadata. On Windows/loopback the random 32-byte session secret is stored via an injected `SecretStore` Protocol (default: keyring CredentialManager reference) never in metadata.
- ipc.py: length-prefixed JSON frames (4-byte big-endian, max 1 MiB) over asyncio streams. Handshake: client sends {protocol: major.minor, client_kind}; server rejects different MAJOR with explicit error (client must not start a second kernel). Auth: POSIX Unix domain socket at owner-only path (socket file 0o600 inside 0o700 dir) plus peer credential check where available (`SO_PEERCRED` on Linux, `getpeereid` via `socket.getsockopt(LOCAL_PEERCRED)` on macOS if feasible — else rely on 0o700 dir and document); loopback mode (Windows, or forced in tests) requires HMAC challenge-response with the session secret (constant-time compare). No unauthenticated listener ever; binding only 127.0.0.1.
- server.py: `RuntimeService(runtime: YantraRuntime, principal, lock, metadata_writer)`: methods `sessions.create`, `runs.start`, `runs.status`, `runs.cancel`, `runs.events` (cursor-based page: after_sequence, limit<=256, redacted), `approvals.resolve` (requires expected_digest), `health`. Every method authorizes against the service principal and session ownership (reauthorize each read). Unknown method => error. Shutdown: stop admission (new starts refused), cancel/drain bounded, close runtime, remove socket + metadata, release lock.
- client.py: `RuntimeServiceClient.connect(state_dir)` reads metadata, verifies protocol major, authenticates, and calls methods; `events(run_id, session_id, from_cursor)` async iterator re-polling pages — reconnect resumes from cursor, never starts a duplicate run.
- Headless: the service runs without UI. OS service installation (launchd/systemd/Windows task) is NOT implemented here — document as Planned requiring explicit user consent.

# Scope
May create/edit only: src/yantra/runtime/service/*.py, tests/unit/test_v1_runtime_service.py, docs/architecture/runtime-service.md (new). Off-limits: engine/sdk semantics (read only; small additive helper in sdk allowed only if needed and tested), cli.py, dream_build.md. Do not stage or commit.

# Red first
Tests (tmp_path state dir): second InstanceLock raises; metadata written 0o600 and rejected if chmod 0o644 (POSIX only, skip on win32); client with protocol major 2 refused; loopback mode wrong secret refused; Unix socket mode end-to-end: start offline deterministic run (reuse SDK test wiring / yantra.devtools.quickstart components) via client, page events by cursor, reconnect from cursor gets only later events, cancel works; foreign principal session read refused; shutdown removes socket/metadata and releases lock; unknown method error.

# Checks
uv run pytest -q tests/unit/test_v1_runtime_service.py tests/unit/test_v1_sdk_runtime.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
