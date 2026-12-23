Domain: workspace-execution
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:1889–2073 · Restricted workers and scoped filesystem, process, browser and controlled desktop adapters
Initial scope: src/yantra/tools/workspace.py, tests/unit/test_v1_workspace.py, docs/architecture/scoped-workspace.md
Use the approved task's acceptance checks and verify current state before implementation.

F06 scoped workspace primitives are in src/yantra/tools/workspace.py with tests/unit/test_v1_workspace.py. Trusted owner identifies one canonical root by device/inode. POSIX dirfd and no-follow operations bound regular file reads, stage writes in the parent, revalidate target and parent/root identity at commit, and use atomic link or replace. A process-local bounded lease serializes writes by owner/root including filesystem aliases. Unsupported capabilities deny. Verified on macOS arm64; Windows needs a separate native backend and validation. The workspace API is a filesystem primitive, not an execution isolation backend or an effect journal.
