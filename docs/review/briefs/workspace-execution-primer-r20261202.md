Domain: workspace-execution
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:1889–2073 · Restricted workers and scoped filesystem, process, browser and controlled desktop adapters
Initial scope: src/yantra/tools/workspace.py, tests/unit/test_v1_workspace.py, docs/architecture/scoped-workspace.md
Use the approved task's acceptance checks and verify current state before implementation.

F06 scoped workspace primitives are in src/yantra/tools/workspace.py with tests/unit/test_v1_workspace.py. Trusted owner identifies one canonical root by device/inode. POSIX dirfd and no-follow operations bound regular file reads, stage writes in the parent, revalidate target and parent/root identity at commit, and use atomic link or replace. A process-local bounded lease serializes writes by owner/root including filesystem aliases. Unsupported capabilities deny. Verified on macOS arm64; Windows needs a separate native backend and validation. The workspace API is a filesystem primitive, not an execution isolation backend or an effect journal.


IsolationAdmission verifies current owner/workspace-specific evidence, complete controls, lease time, backend identity and activation revision. Deactivation/reactivation cannot restore a prior admission. Trusted fixed-handler subprocesses cannot satisfy the isolated-code contract. No backend is wired to launch yet.


Scoped HTTP reads use httpcore pinning with certificate hostname verification, exact HTTPS authority plus path/query, bounded redirect and response data, and one in-flight resolver call per client. An OS DNS call may continue after caller timeout, with same-client fan-out prevented. Next HTTPS integration must respect trusted host scope and untrusted response data. This is not browser egress proof.


Trusted workspace read registrations pin WorkspaceRoot owner metadata. Engine hides foreign-owner schemas and rejects direct proposals by foreign principals. Only bounded UTF-8 file reads are installed explicitly; no writes, shell, or Windows native capability is exposed.


Fixed allowlisted handler subprocesses now use a private per-invocation working directory. A failed directory removal yields a typed cleanup failure. Existing direct child teardown/structured JSON behavior remains. This is not a native isolation backend.


The optional HTTPS text ToolDefinition pins an owner and exposes only bounded UTF-8 text/plain, status and content evidence. Headers, cookies, route internals and unsupported content are withheld. Uses the committed pinned HTTPS client and normal registry/engine boundary.
