# Filesystem Tools

## Overview
Optional tools expose narrowly scoped file read/write/list operations inside declared roots.
## Motivation
Applications need controlled local artifacts without giving models ambient host filesystem access.
## Functional requirements
1. `YANTRA-FS-001`: Resolve paths beneath an allowlisted root and prevent traversal, symlink, race, and special-file escapes.
2. `YANTRA-FS-002`: Declare read/write/delete permissions and enforce byte/count limits.
3. `YANTRA-FS-003`: Require approval for destructive or broad changes by policy.
## Non-functional requirements
Security: deny ambient host access. Performance: bounded streaming IO. Reliability: atomic writes where supported. Scalability: per-run quotas. Maintainability: platform-specific tests.
## Architecture
Filesystem tool adapter with directory capability handles and sandbox option.
## Data flow
Authorize root/scope -> canonical safe open -> bounded operation -> validate result -> audit.
## Interfaces
Schema-based tools; paths are untrusted input.
## Persistence
Artifacts stored by application policy; tool output metadata only by default.
## Configuration
Roots, operations, symlink policy, size/count limits, approval rules.
## Security
No arbitrary paths, credentials, device files, or parent traversal; mitigate TOCTOU using safe APIs.
## Error handling
Permission/path/race/size errors normalized without disclosing host paths unnecessarily.
## Observability
Root identifier, operation, bytes, result category; omit file content.
## Testing
Traversal, symlink races, hard links, platform path forms, permissions, large files, concurrent writes.
## Acceptance criteria
Adversarial paths cannot access outside roots; configured size/operation limits hold; destructive action policy is enforced.
## Dependencies
Tool engine, OS safe-open support, optional sandbox.
## Priority
P1.
## Implementation status
Proposed.
## Open questions
Portable safe-open baseline across supported operating systems.

## Approved command execution (`yantra.tools.command_tools`)

Status: implemented as a narrow opt-in tool over one owner-scoped
`WorkspaceRoot`, and verified on macOS arm64. Windows native workspace
primitives remain unverified, so the tool is not claimed compatible there.

`ApprovedCommand` is a frozen host configuration record containing a command
id, an absolute executable path, a fixed argv prefix, optional full-match
regular-expression patterns for extra arguments, an environment-variable
allowlist, a timeout, bounded stdout/stderr byte limits and a required
execution class (`RESTRICTED_WORKER` or `ISOLATED_CODE`). The model never
supplies the executable, pattern, allowlist, timeout or limits.

`build_command_tool(root, commands, ...)` and `register_command_tool(...)`
construct/register the single model-facing tool `workspace.run_command`
(scope `workspace:execute`, side effect `reversible`, risk `high`, owner pinned
to the root). Its input schema has only `command_id`, optional `extra_args`
and an optional workspace-relative `cwd`. Construction and import perform no
filesystem operation, spawn no process and register nothing implicitly.

Behavior:

- Commands execute through an argv vector (`create_subprocess_exec`); no shell
  is used, so metacharacters such as `;`, `$(...)` and backticks are literal
  argument bytes (or rejected by the host's argument patterns).
- `cwd` is validated and resolved through the scoped workspace primitives:
  traversal, absolute/drive-letter/backslash forms, symlinked components,
  non-directories and changed roots are denied.
- The child environment contains only allowlisted variables present in the
  host environment; every other inherited variable, including seeded secrets,
  is excluded.
- Stdout/stderr are read concurrently and capped at the configured byte
  limits; excess bytes are drained and reported via `stdout_truncated` /
  `stderr_truncated`, not buffered without bound.
- A timeout kills the direct child and reports `timed_out` with
  `cleanup_confirmed`. A non-zero exit code yields `failed`; only exit code 0
  yields `succeeded`. Output text never determines success.
- Results include exit code, bounded output, truncation flags, duration,
  `changed_files` from bounded before/after workspace SHA-256 snapshots, and
  bounded artifact references from an optional host-supplied
  `CommandArtifactPort`.
- Mail-delivery executables (`sendmail`, `mail`, `msmtp`, `mailx`, `exim`, ...)
  are always rejected. `curl`/`wget` require an explicit
  `allow_network_executable` host opt-in; the tool grants no network access.
- `RESTRICTED_WORKER` commands are accepted only when the owner's record sets
  `trusted_repository_tooling=True`. A subprocess is **not an OS sandbox**; it
  adds no filesystem, network or credential isolation and descendant cleanup
  beyond the direct child is not guaranteed.
- `ISOLATED_CODE` commands are denied fail-closed. Without a verified admission
  host the denial is `command_isolation_not_admitted`; even with verified
  admission evidence this module has no verified isolation execution backend
  wired, so it denies with `command_isolation_unavailable` rather than running
  the command as a plain subprocess.

Approval: the tool is an ordinary `ToolDefinition` with a workspace-mutation
side effect and requires the host policy to request approval for its scope
(for example `PolicyContext(approval_required_scopes={"workspace:execute"})`).
The composed `ApprovalPreview` shows the validated `command_id`, `extra_args`,
`cwd` and the computed exact `argv`; the derived `argv` field is not part of
the model-facing input schema and cannot be supplied by the model.
