# Scoped Workspace File Access

`yantra.tools.workspace` implements the bounded, root-relative filesystem
primitives from the approved specification (§9.3 local filesystem and coding
tools; §9.7 workspace concurrency and verified host isolation). It is a
trusted in-process handler package, not an OS sandbox and not a process
isolation boundary.

```mermaid
flowchart TD
  Root["Owner selects canonical root"] --> Identity["Record device + inode"]
  Identity --> Op["read / write under lease"]
  Op --> Revalidate["Reopen root dirfd; compare identity"]
  Revalidate -->|changed| Deny["Reject: root changed"]
  Revalidate -->|stable| Walk["Walk components with O_NOFOLLOW"]
  Walk -->|symlink/alias| Deny2["Reject: symlink or non-directory"]
  Walk -->|regular file| Stage["Stage temp file in same directory"]
  Stage --> Check["Recheck target identity + expected digest"]
  Check -->|mismatch| Deny3["Reject: conflict / digest mismatch"]
  Check -->|match| Commit["Single atomic link (create) or replace"]
```

## Public surface

The API is data-only: callers pass a relative path string and bytes, and
receive immutable result records. File descriptors, handles, and callbacks
never cross the boundary.

* `WorkspaceRoot.open(root, owner_id=..., limits=...)` — canonicalizes an
  operator-chosen root with `Path.resolve(strict=True)`, records its
  `(st_dev, st_ino)` identity, and fails closed when the host cannot provide
  dir-relative, no-follow opens.
* `WorkspaceRoot.read(relative_path, max_bytes=...)` — returns
  `WorkspaceReadResult(relative_path, data, sha256, byte_count)`.
* `WorkspaceRoot.read_files(relative_paths, ...)` — batch read bounded by file
  count and aggregate bytes.
* `WorkspaceRoot.write(relative_path, data, mode=..., expected_sha256=..., max_bytes=...)`
  — returns `WorkspaceWriteResult` with before/after hashes and byte counts,
  commit, fsync, and staging-cleanup facts.
* `normalize_relative_path(...)` — the path validator used by every operation.
* `workspace_capabilities()` — what the current host verified.

`WorkspaceLimits` bounds read/write bytes, batch size, lease wait, lease table
size, and path depth/length. Limits are structured data, matching the
`ExecutionLimits` pattern in `yantra.tools.execution`.

### Create versus replace

* `WorkspaceWriteMode.CREATE` requires the target to be absent and accepts no
  expected digest. It commits with a single `os.link`, which is create-only: a
  concurrently appearing target produces a conflict rather than an overwrite.
* `WorkspaceWriteMode.REPLACE` requires an existing regular file and a
  lowercase hex SHA-256 in `expected_sha256`. A missing or mismatched digest
  is refused; the target is re-inspected and re-hashed immediately before the
  single `os.replace` commit.

## Security controls

* **Canonical root and stable identity.** The root is resolved once at
  selection. Every operation reopens it with `O_DIRECTORY | O_NOFOLLOW` and
  compares `fstat` device/inode against the recorded identity, so replacing
  the root directory is detected.
* **Trusted dir-relative, no-follow opens.** Components are opened one at a
  time with `dir_fd` relative to the verified parent and `O_NOFOLLOW`, so a
  symlink at any component (including the target) is rejected instead of
  followed. Regular files are opened with `O_NONBLOCK` and re-`fstat`ed so a
  device or FIFO swapped in after the initial `lstat` neither blocks nor is
  read.
* **Path validation.** Empty, absolute, drive-letter, UNC, backslash, colon,
  NUL, empty-segment, `.` and `..` forms are rejected even on POSIX, so a path
  that validates here cannot be reinterpreted as absolute or aliased on
  another platform.
* **Bounded reads.** Per-file and batch byte caps plus a batch file-count cap
  are enforced while reading, not after buffering.
* **Checked atomic writes.** Data is staged into a uniquely named temp file in
  the target's own directory (same filesystem), flushed with `fsync`, then the
  target's identity and expected digest and the parent directory identity are
  rechecked before one atomic commit. Cleanup only removes staging created by
  the current write.
* **Bounded workspace lease.** Writes to the same owner and filesystem root
  serialize through an in-process registry. This also covers case and Unicode
  aliases of a path on filesystems that treat them as equivalent. The wait and
  registry size are bounded.
* **Opaque errors.** Every failure maps to a bounded `WorkspaceError`
  subclass; messages name the relative path but never the absolute host root
  or raw OS paths.

## Reported facts

`WorkspaceWriteResult` records `atomic_commit`, `fsync_file`,
`fsync_directory`, and `staging_cleaned` so callers can distinguish a fully
durable commit from a committed write whose directory flush was unsupported or
failed (reported as `False`, not hidden). `atomic_commit` is always `True` for
a successful call because each mode commits with a single link or replace.

## Known limitations

* Not an OS sandbox. It does not isolate the process from the host and cannot
  protect against an arbitrary hostile process running as the same user.
* The lease is in-process only. An external editor cannot honor it; replacing
  a file behind the lease is caught by the expected-digest recheck, which is
  conflict detection, not a universal compare-and-swap.
* Replacing a file whose current size exceeds `max_write_bytes` is refused,
  because the existing content must be read to verify `expected_sha256`.
* Because `REPLACE` hashes the whole existing file within the byte cap, very
  large files are intentionally out of scope for this primitive.
* Durable orchestration, journaling/reconciliation across process restarts,
  and tool-registry integration are separate later scopes. This module does
  not persist a journal or reconcile an interrupted rename across crashes.

## Platform parity

Controls actually available and exercised on the macOS development host:

| Control | Mechanism | macOS status | Windows status |
|---|---|---|---|
| Dir-relative opens | `os.open(..., dir_fd=)` | Verified, exercised | Not available via `dir_fd`; fail closed |
| No symlink following | `O_NOFOLLOW` at every component | Verified, exercised | Not verified here; fail closed |
| Directory type check | `O_DIRECTORY` | Verified, exercised | Not verified here |
| Atomic replace | `os.replace(src_dir_fd, dst_dir_fd)` | Verified, exercised | Not verified here |
| Atomic create | `os.link(src_dir_fd, dst_dir_fd)` | Verified, exercised | Not verified here |
| File/directory fsync | `os.fsync` | Verified, exercised | Not verified here |

`WorkspaceRoot.open` refuses to construct when `os.open` is not in
`os.supports_dir_fd` or `O_NOFOLLOW`/`O_DIRECTORY` are absent, so a host
without these primitives fails closed instead of degrading to path-only
checks. A local POSIX pass does not establish Windows guarantees; Windows
support requires a verified handle-based backend and its own tests.
