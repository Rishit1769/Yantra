FORCE-Task: T-F06-workspace
FORCE-Domain: workspace-execution

## Goal
Implement the F06 bounded workspace file access and checked atomic-write primitives from approved dream_build.md §9.3 and §9.7 in /Users/rishitsingh/Coding /Yantra.
## Decisions already made
Use owner-selected canonical roots, stable root identity, a narrow data-only Python API and trusted dir-relative opens with no symlink following where verified. Unsupported safe-write semantics must fail closed. The operation accepts an expected content digest and explicit create/replace choice, performs same-filesystem staging, rechecks file identity and digest at commit, and reports before/after hashes and bytes. A bounded path lease coordinates callers through the same owner. Avoid claiming protection against arbitrary concurrent hostile same-user processes or unconditional cross-platform behavior. Durable orchestration/reconciliation and registry integration are later scopes.
## Code map
Read src/yantra/core/identity.py and serialization.py for existing identity and bound patterns, and src/yantra/tools/execution.py for structured limits. Use pathlib for operator root selection only, with OS-relative mechanisms at point of use. Place the workspace implementation in src/yantra/tools/workspace.py.
## Scope
Only src/yantra/tools/workspace.py, tests/unit/test_v1_workspace.py and docs/architecture/scoped-workspace.md. Implement root-relative bounded regular-file reads and bounded replacement/create. Reject dot components, traversal, absolute/drive/UNC paths, unsafe aliases, symlinks at every component, changed root, devices/FIFOs and overwrites without the matching expected hash. Keep staging scoped, clean unsuccessful staging, report cleanup/durability facts. Prefer one atomic file operation. Do not add packages, general process execution, shell, network or remote publishing. Preserve approved spec, existing changes and Git index. Do not commit, push or deploy.
## Red first
Validate data limits, opaque error messages, root replacement, traversal and encoded platform aliases, intermediate symlinks, target symlinks, changed file, same-file competing writes, create-only effects, temp cleanup, enforced expected hash and explicit fail-closed when platform primitives are unavailable.
## Checks
Run focused and related tests, Ruff lint/format, and source Pyright with active uv interpreter. Temporary roots only.
## Parity
Document which controls are actually available/tested on this macOS host. A mock or local POSIX check does not establish Windows guarantees.
## Reply
List exactly what changed, tests run and their outcome, and any remaining verification limits. Do not share real workspace data or credentials.
