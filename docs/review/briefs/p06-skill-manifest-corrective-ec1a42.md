FORCE-Task: T-F07-skill-manifest-validation
FORCE-Domain: skill-registry

# Goal
At /Users/rishitsingh/Coding /Yantra inspect exact existing draft, then fix directory-load security and true resource bounds. Approved lines 2118–2123.

# Decisions already made
Current list(scandir()) can allocate a whole directory before its cap. Stream entries and count before advancing. Full-path scandir/open permits root/intermediate substitution between stat and use and can block if a file becomes a FIFO. Use pinned descriptor-relative traversal with no-follow and bounded nonblocking opens where supported; verify final regular file/type/identity and refuse directory loader on hosts lacking protected primitives, preserving immutable in-memory mapping. Reuse existing artifact descriptor safety patterns as guidance without changing them. No archive extraction or executable payload.

# Scope
Only new skill package/manifests source, focused tests and existing skill docs. No staging, commit, deployment, changes to other lanes or approved spec.

# Red first
Directory entry cap bounds actual consumption; symlink/intermediate replacement and special file never read outside root; documented fail-closed hosts and mapping unchanged.

# Checks
Focused tests, Ruff and Pyright.

# Parity
No unverified Windows support claim.

# Reply
Exact verification, decisions and LANE NOTES.
