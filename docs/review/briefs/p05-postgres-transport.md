FORCE-Task: T-F08-postgres-transport
FORCE-Domain: postgres-persistence

# Goal
Add a bounded Node HTTPS listener for the existing optional persistence service handler. Repository: /Users/rishitsingh/Coding /Yantra. Check current Git status and relevant code first. Do not commit, push or deploy.

## Decisions already made
31c934b provides createServiceHandler, injected workload identity verifier, and PrismaPersistenceStore. Approved dream_build.md lines 2545–2568 require scoped credentials over TLS and authenticated owner. Keep the listener optional and require injected verifier and caller-owned server TLS key and certificate. TLS 1.2 minimum. Default to loopback. Preserve existing handler and route behavior. No external identity provider, new dependency, schema, new persistence operations, or client is needed for this task.

## Code map and scope
Allowed files infra/persistence-service/src/{https-server,index}.ts, infra/persistence-service/tests/https-server.test.mjs, docs/database/persistence-service.md. Wrap the current handler, with bounded streaming bytes, headers, request time and connection count, cleanup on abort, and stable error envelope. Keep raw request bodies, tokens, credential values and exception details out of logs. Respect exact method/path and the existing body limit. Review handler request/response contract first. Update existing documentation live test status (PostgreSQL 16.16: 27 pass) and document listener usage and remaining deployment concerns.

## Red first and checks
Test real HTTPS on a loopback ephemeral port with a disposable test certificate. Cover configured test identity, denied missing identity, over-limit streaming request, and valid request; ensure listener close and fixture teardown. Never add private key material to repository; generate test material or use an in-memory test facility. Run npm run check and npm test from infra/persistence-service. Keep code scoped and readable. Report checks, limitations, changed files and concise LANE NOTES.
