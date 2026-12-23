FORCE-Task: T-F06-approved-commands
FORCE-Domain: workspace-execution

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Add the missing "run approved build/test commands" tool from dream_build.md §9.3 (lines 1977-1990), under the §9.1 execution boundaries (lines 1900-1936) and §9.2 fail-closed isolation. Scenario A (§28.1) currently has a strict xfail: tests/scenarios/test_scenario_a_local_coding.py::test_approved_test_command_runs_in_restricted_worker. Make it pass by implementing the feature, never by weakening it. Do not edit dream_build.md.

# Decisions
- New module src/yantra/tools/command_tools.py with an `ApprovedCommand` (frozen) holding an id, absolute executable path, a fixed argv prefix, optional allowed extra-argument patterns (strictly validated, no shell metacharacters needed since there is no shell), env allowlist, timeout, max stdout/stderr bytes and the required execution class.
- The owner-approved allowlist is supplied by trusted configuration, never by the model.
- The model-facing tool takes only `command_id`, optional extra args and an optional workspace-relative cwd. It is resolved through the existing workspace primitive (src/yantra/tools/workspace.py) so traversal and symlinks are rejected.
- Execution uses asyncio subprocess with an argv vector (never shell=True), cwd inside the approved workspace root, env limited to the allowlist, a timeout with direct-child kill and cleanup, and bounded stdout/stderr.
- Results report exit code, bounded output (truncation flagged), duration, changed files (workspace digest before/after) and artifact refs if an artifact port is available. Never infer success except from the exit code.
- Execution class:
  - Each ApprovedCommand declares RESTRICTED_WORKER or ISOLATED_CODE.
  - ISOLATED_CODE must pass the existing IsolationAdmission (src/yantra/tools/isolation.py) and is denied fail-closed when unavailable.
  - RESTRICTED_WORKER is allowed only when the owner's approval entry explicitly marks the command as trusted repository tooling. Document that a subprocess is not a sandbox (spec wording).
- Side-effect class: treat it as a workspace mutation requiring approval per the existing tool policy/approval preview (src/yantra/tools/policy.py, approvals.py). The preview shows the exact argv and cwd. Register it via the registry the same way workspace_tools does.
- Draft-only: commands cannot be used as a mail-delivery path. Deny executables on a denylist (sendmail, mail, msmtp, curl/wget unless the owner explicitly approves them; network is not granted by this tool), and keep tests/security passing.
- Cross-platform: resolve executables with explicit absolute paths and handle Windows (.exe; no POSIX-only signals without a fallback).

# Scope
src/yantra/tools/command_tools.py, src/yantra/tools/__init__.py (exports), tests/unit/test_v1_command_tools.py, tests/scenarios/test_scenario_a_local_coding.py (remove the xfail marker and make it use the new tool), docs/features/ (the existing tools/workspace doc; append a section).

# Red first
- No shell expansion (an argument with `;` or `$(...)` is passed literally or rejected).
- Unknown command_id is denied.
- cwd traversal is denied.
- The env allowlist strips other vars, including seeded secrets.
- Timeout kills the process and reports it.
- Output bounded and flagged as truncated.
- A non-zero exit code yields a failed status.
- ISOLATED_CODE is denied without verified isolation.
- A denylisted executable is rejected.
- Changed-file detection works.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k "command or workspace" tests/scenarios tests/security && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
