FORCE-Task: T-F08-postgres-transport
FORCE-Domain: postgres-persistence

# Goal
Correct independently reviewed listener lifecycle issues. Repository: /Users/rishitsingh/Coding /Yantra. Check existing uncommitted changes and keep good prior work. Do not commit, push or deploy.

## Delta
Approved dream_build.md lines 2555–2568 require reliable authenticated persistence. Current handleRequest can time out or lose a client while handler/store promise still runs. The connection cap releases when the socket closes and does not bound still-running handlers; HTTP pipelining can also start overlapping handlers per socket. Add a finite listener-wide handler admission cap (can reuse maxConnections if suitable). Hold it until the handler actually settles even when the client timed out/disconnected, reject excess promptly with stable 503, and document ambiguous mutation outcomes after timeout. Ensure timed-out/aborted body buffering is released. Avoid swallowing successful-handler slot release. Make close concurrent/idempotent with bounded socket teardown, including pre-handshake sockets if Node closeAllConnections does not cover those. Avoid checkContinue silently accepting an oversized declared body by default if practical. Review Node timer range settings and make invalid config fail closed.

## Scope and checks
Existing HTTPS listener and test files and docs only. Add regression with a deferred store promise, client timeout/disconnect, and new authenticated request at admission ceiling; verify overload and subsequent recovery. Test concurrent close or half-open socket if affected. Run npm run check and npm test. Report exact results and concise LANE NOTES.
