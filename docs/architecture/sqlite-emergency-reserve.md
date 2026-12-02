# SQLite Emergency Disk Reserve

Status: implemented and tested as a standalone store helper and wired into the
SQLite writer's admission, including the durable effect journal's declaration
and admission gate. Runtime dispatch and artifact byte demand remain separate
integration units.

This module implements the emergency-reserve mechanics of the approved
specification (dream_build.md §12.8). It provides one primitive: a preallocated,
actually allocated reserve file on the same volume as the trusted database
directory, with admission accounting, a single controlled release under critical
low space, and guarded recreation before writes may resume.

`yantra.storage.sqlite` imports this module and, when the host supplies a
`SQLiteReserveConfig`, opens the reserve with the database directory as
`expected_volume_of`. Free-space admission then runs on the single writer
thread; see [Writer integration](#writer-integration). The reserve is optional:
ordinary local databases keep working without it and without claiming
guaranteed effect durability.

## Public surface

```python
from yantra.storage.disk_reserve import DiskReserve, DiskReservePolicy

reserve = DiskReserve.open(
    workspace_dir,                  # trusted, operator-chosen absolute directory
    policy=DiskReservePolicy(),     # 64 MiB reserve, 128 MiB margin
    expected_volume_of=database_dir,  # optional same-volume enforcement
)

decision = reserve.admit(predicted_growth_bytes)
if not decision.admitted:
    # Do not start the consequential operation; report decision.reason.
    ...

reserve.release_once()   # critical low space: frees the reserve exactly once
reserve.recreate()       # must succeed before any further write is admitted
reserve.close()          # terminal, removes only the file this instance created
```

`DiskReserve` exposes `state`, `evidence`, `release_count`, `identity`,
`policy`, `pressure()`, `measure()` and `admit(demand_bytes)`.

`measure()` returns a device-verified free-space sample without charging a
demand or changing state, or `None` when evidence is unavailable, the volume
changed or the reserve is closed. The SQLite writer uses it to decide whether a
bounded critical settlement fits after a release.

### Lifecycle

```
READY --release_once()--> RELEASED --recreate()--> READY
  |                          |
  +---------- close() -------+--> CLOSED
```

* `READY` — the reserve file exists and its allocation is proven.
* `RELEASED` — the reserve was freed under pressure. Every admission is denied
  with `reserve_released` until `recreate()` returns fresh evidence.
* `CLOSED` — terminal. `close()` is idempotent and refuses further transitions.

`release_once()` is single-shot per pressure event: a second call while
`RELEASED` raises `DiskReserveStateError`. After a successful `recreate()` a new
pressure event may release once again.

### Admission accounting

Admission is conservative and matches the specification sentence "stop new
consequential actions when free space minus reserved demand is below safety
margin (candidate 128 MiB plus reserve)":

```
required = demand_bytes + safety_margin_bytes + reserve_bytes
admitted = free_bytes >= required
```

`demand_bytes` is the caller's predicted dataset plus WAL/journal growth for the
operation, bounded by `max_demand_bytes`. A denied decision is a normal result,
not an exception. Admission is denied (never allowed) when the state is
`RELEASED` or `CLOSED`, when free-space probing fails (`probe_unavailable`), or
when the probe reports a different device (`volume_changed`).

`pressure()` is an absolute classification, independent of any demand:

| Free space | Class |
|---|---|
| `>= safety_margin + reserve` | normal |
| `>= safety_margin` and `< safety_margin + reserve` | low |
| `< safety_margin` | critical |
| probe unavailable / other device | unknown |

## Policy and allocation evidence

`DiskReservePolicy` bounds every dimension: `reserve_bytes` (1 byte–1 GiB,
default 64 MiB), `safety_margin_bytes` (0–4 GiB, default 128 MiB),
`write_chunk_bytes` (1 byte–8 MiB, default 1 MiB) and `max_demand_bytes`
(1 byte–1 GiB, default 256 MiB). `file_name` must be one plain filename and
defaults to `.yantra-emergency-reserve`.

Allocation is proven, not assumed:

1. Free space is probed before creating the file; less than `reserve_bytes`
   raises `DiskReserveInsufficientSpaceError` without side effects.
2. The file is created with `O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW` relative to a
   verified directory descriptor.
3. Zeros are written in bounded chunks (no sparse seek), then the file is
   fsynced and the directory entry is fsynced.
4. `st_size` must equal `reserve_bytes` and `st_blocks * 512` must cover it.
   Otherwise `DiskReserveUnprovenAllocationError` is raised and the partial file
   is removed.

`ReserveEvidence` reports requested, allocated and size bytes, device, inode and
both fsync outcomes.

## Safety properties and limits

* The reserve directory is absolute, must exist, must be a directory, and must
  not be a symlink. Its device and inode are recorded and revalidated before
  every operation; a change raises `DiskReserveChangedError`.
* When `expected_volume_of` is supplied, the reserve directory must be on the
  same device as the trusted store directory.
* Only the configured filename is ever created. Removal verifies device and
  inode against the file this instance created; a replaced file raises
  `DiskReserveChangedError` and is left untouched for the operator.
* Free-space evidence comes from `statvfs` on the reserve directory. Hosts
  without `statvfs`, directory-relative file operations or block accounting fail
  closed (`unsupported` / `unproven allocation`) rather than simulating safety.
* This module cannot prevent unrelated processes from filling the volume, cannot
  encrypt the reserve file, and does not checkpoint or truncate WAL.
* Linux and Windows behaviour is unverified. The code only runs where the
  required primitives exist and is not claimed for either platform.

## Errors

| Error | Meaning |
|---|---|
| `DiskReserveInvalidRequestError` | bad policy, relative path, out-of-range demand |
| `DiskReservePathRejectedError` | symlink, missing/foreign entry, cross-volume directory |
| `DiskReserveChangedError` | recorded directory or file identity changed |
| `DiskReserveUnprovenAllocationError` | allocation, size or fsync evidence is missing |
| `DiskReserveInsufficientSpaceError` | the volume cannot hold the reserve |
| `DiskReserveUnsupportedError` | required host primitives are unavailable |
| `DiskReserveStateError` | lifecycle driven out of order |
| `DiskReserveIOError` | other filesystem failure |

None of these messages contain an absolute host path or file contents.

## Writer integration

`SQLiteStorage.open(..., emergency_reserve=SQLiteReserveConfig(...))` selects
the reserve. The adapter:

1. Opens the reserve in the configured absolute directory and passes the
   database's parent directory as `expected_volume_of`, so a reserve on another
   device or a host without verified directory operations fails the open with
   `SQLiteInitializationError` before any writer starts.
2. Charges one bounded predicted growth allocation per command. The ordinary
   and critical demand bounds must both fit `DiskReservePolicy.max_demand_bytes`.
   An ordinary write also needs the normal safety margin and reserve headroom.
3. Runs every space check on the single writer thread as each command is
   dequeued, so no `statvfs` call runs on the event loop and admission is
   serialized with the write itself.
4. Refuses an ordinary write with `SQLiteDiskReserveError` when the reserve does
   not admit it. The command stores nothing. While the reserve is `released`,
   the next ordinary command first attempts a guarded `recreate()`; if that
   allocation cannot be proven, admission stays refused and the reserve stays
   released.
5. Admits a reserved-lane settlement when measured free space covers `demand +
   safety_margin`. If it does not, the writer calls `release_once()` exactly
   once for that pressure event and measures again. With the reserve released,
   measured free space must cover the full predicted settlement demand.
   A second release requires a verified recreation first.

`SQLiteStorage.emergency_reserve_diagnostics()` returns a cached, writer-owned
`SQLiteReserveDiagnostics` (`configured`, `verified`, `state`, counts, last
reason) that never probes the host, so a host can poll it without blocking the
loop or taking a writer slot. `SQLiteGuarantees.emergency_reserve` is true only
when an allocation was actually proven at open;
`emergency_reserve_bytes` reports the configured reserve size.

The private `_run_settlement(operation, demand_bytes=...)` seam accepts an
optional per-settlement demand so later effect-receipt integration can charge
the exact bounded growth instead of the configured default. It remains private
and ordinary callers cannot mark their work critical.

## Remaining obligations

This unit intentionally does not:

* dispatch external effects or charge artifact byte demand; those are separate
  integration units (the effect journal itself is bound to the main ledger and
  gates new authorization/redemption on this reserve);
* checkpoint or truncate WAL around a release (the WAL-pressure unit owns safe
  checkpoints), so release ordering with WAL maintenance is a host concern;
* rotate backups or fence restore;
* prevent unrelated processes from filling the volume, encrypt the reserve file,
  or provide cross-platform parity. Linux and Windows remain unverified; hosts
  without `statvfs`, directory-relative file operations or block accounting fail
  closed instead of simulating safety.

Admission rechecks the reserve file identity, size and allocated blocks.
A missing or truncated reserve denies new writes. A failed directory flush
after unlink leaves the reserve released and reports the failed flush. A clean
`close()` removes only the file this instance created; a replaced file is left
untouched and a stale reserve from a crashed process fails the next open closed
rather than being assumed allocated.
