# Local Runtime Service Boundary

Status: implemented and tested on macOS in-process tests. The owner-scoped
service exists in `src/yantra/runtime/service/` and exposes the verified
`YantraRuntime` SDK facade (see `src/yantra/sdk/runtime.py`) to CLI/TUI/desktop
clients without letting any UI touch storage or tools directly.

References: `dream_build.md` §23.1, §23.2, §23.5.1, §23.6.

## Purpose

- One owner-scoped persistent runtime instance per local state directory.
- An OS-enforced single-instance lock is acquired before opening the runtime
  writer.
- Discovery publishes versioned endpoint metadata with restrictive permissions
  and never publishes reusable credentials.
- Clients connect over authenticated local IPC, verify the protocol major and
  schema version, and reauthorize each method call.
- A headless service runs the same runtime; no presentation dependency is
  imported.

## Components

### `lock.py` — owner single-instance lock

`InstanceLock(path)` acquires an exclusive, non-blocking OS lock before a
service may start:

- POSIX: `fcntl.flock(fd, LOCK_EX | LOCK_NB)` on a lock file created with mode
  `0o600` and `O_NOFOLLOW` where available.
- Windows: `msvcrt.locking(fd, LK_NBLCK, 1)` over the first byte of a lock file
  created with mode `0o600`.

A second acquisition raises `InstanceAlreadyRunningError`. `release()` is
idempotent and is called during shutdown. The OS releases the lock if the
process exits unexpectedly.

### `discovery.py` — protected metadata and secret store

`InstanceMetadata` contains:

- `instance_id`
- `protocol_version` (currently `1.0`)
- `schema_version` (currently `1`)
- `endpoint_kind` (`unix` or `loopback`) and `endpoint`
- `pid` and `process_start_marker`
- `created_at`

Metadata is written atomically (`tempfile.mkstemp` in the state directory,
fsync, `os.replace`) with mode `0o600` into a state directory with mode
`0o700`. No secret, token or credential is written to metadata.

On POSIX, `read_metadata` refuses metadata or state directories that are
symbolic links, owned by another user, or accessible by group/other
(`mode & 0o077 != 0`), raising `MetadataPermissionError`. Discovery metadata
is verified before a client connects.

The loopback session secret (32 random bytes, hex encoded) is generated at
service start and stored only through the injected `SecretStore` protocol. The
default `KeyringSecretStore` uses the existing `CredentialManager` OS-keyring
backend under `keyring://yantra-runtime/<instance_id>`. Tests and embedders may
inject `InMemorySecretStore` explicitly. The secret is deleted on shutdown.

### `ipc.py` — framing, handshake and peer checks

- Frames are a 4-byte big-endian length followed by a UTF-8 JSON object, with
  a hard 1 MiB maximum.
- First client frame: `{"type": "hello", "protocol": "1.0", "client_kind": ...}`.
- A differing protocol **major** is refused with an explicit
  `protocol_major_mismatch` error before any request is served. A client that
  cannot negotiate a compatible major raises `ProtocolVersionError` and never
  starts a second kernel.
- Unix domain socket transport: owner-only socket (`0o600`) inside an
  owner-only directory (`0o700`), plus peer credential verification where
  available (`SO_PEERCRED` on Linux, `LOCAL_PEERCRED` on macOS). If the
  platform/transport does not expose peer credentials, the service documents
  reliance on the owner-only directory and socket permissions.
- Loopback transport (Windows or forced mode): binds only `127.0.0.1`, sends a
  random challenge, and requires an HMAC-SHA256 response using the protected
  session secret, compared in constant time. No unauthenticated listener is
  ever created.

### `server.py` — `RuntimeService`

`RuntimeService(runtime, principal, lock, metadata_writer=None, *, state_dir=...,
endpoint_kind=..., secret_store=..., instance_id=...)` requires an already
acquired `InstanceLock`. `async with service:` (or `start()` / `aclose()`)
starts the listener, publishes metadata, and on shutdown:

1. stops admission (new session/run work is refused with
   `service_unavailable`; `health` remains answerable while the listener is
   open);
2. closes the listener and client connections;
3. cancels/drains the runtime with a bounded timeout (`YantraRuntime.aclose`);
4. removes the socket file and metadata;
5. deletes the loopback session secret; and
6. releases the instance lock.

Methods (all except `health` reauthorize the service principal against the
runtime principal and session ownership on every call):

| Method | Parameters | Result |
|---|---|---|
| `health` | none | sanitized status, instance id, protocol/schema, admission flag, principal ids |
| `sessions.create` | none | `{"session_id": ...}` |
| `runs.start` | `session_id`, `config` (JSON `AgentRunConfig`) | `{"run_id", "session_id", "cursor"}` |
| `runs.status` | `session_id`, `run_id` | run snapshot (`done`, `state`, `cursor`, termination reason when known) |
| `runs.cancel` | `session_id`, `run_id` | `{"run_id", "cancelled": true}` |
| `runs.events` | `session_id`, `run_id`, `after_sequence`, `limit` (1..256) | redacted event page, `cursor`, `has_more` |
| `approvals.resolve` | `approval_id`, `expected_digest` (64 lowercase hex), `decision` | resolved decision |

Unknown methods return a typed `unknown_method` error. Event pages are
redacted by the SDK before crossing IPC and never expose raw payloads.

The `runs.events` method uses the additive SDK helper
`YantraRuntime.read_events(...)` for non-blocking cursor pages.

### `client.py` — `RuntimeServiceClient`

`await RuntimeServiceClient.connect(state_dir, client_kind=..., secret_store=...,
protocol_version=...)`:

1. reads and verifies protected metadata;
2. refuses an incompatible protocol major or schema version before connecting;
3. opens the Unix socket or loopback connection and completes the handshake
   (including HMAC authentication for loopback); and
4. returns a client exposing `create_session`, `start_run`, `run_status`,
   `cancel_run`, `events_page`, `resolve_approval`, `health` and generic
   `call`.

`client.events(run_id, session_id, from_cursor)` is an async iterator that polls
cursor pages. If the connection drops it reconnects from metadata and resumes
strictly after the last yielded sequence, refetching the current status only
when a page is empty. It never starts a duplicate run. Applications reconnecting
through a new client pass the last seen sequence as `from_cursor` (or use
`runtime.attach` on the embedded SDK).

## Security properties

- Owner-only lock and state directory; metadata and socket are `0o600`.
- Work only starts after the lock is held and after metadata is published.
- Secrets live only in the injected `SecretStore`; metadata holds no
  credentials.
- Every method authorizes the fixed service principal; a mismatched/foreign
  principal is refused even for session reads.
- Protocol major/schema checks happen both at metadata verification and in the
  handshake.
- Error frames carry sanitized codes/messages; unexpected internal errors
  return a generic message.

## Known limitations and planned work

- OS background service installation through launchd, systemd user units or
  Windows user services/tasks is **planned**, not implemented. It requires
  explicit user consent before installation.
- Windows named pipes with ACL/peer identity are **planned**; Windows currently
  uses the authenticated loopback transport (not exercised on Windows in this
  change).
- On POSIX platforms without peer-credential support the service falls back to
  owner-only directory/socket permissions, as documented above.
- A client auto-reconnect whose service instance is gone fails after bounded
  attempts with `connection_closed`; it does not spawn a replacement kernel.
