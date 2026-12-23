FORCE-Task: T-F06-http-read
FORCE-Domain: workspace-execution

## Goal
Implement a bounded trusted HTTP read primitive for chapter 9.4 and 9.7 in /Users/rishitsingh/Coding /Yantra. Read dream_build.md lines 1996–2016 and 2062–2073, then inspect the current Git status and HTTPX dependency.

## Decisions already made
Only HTTP read effects using exact preconfigured HTTPS target authority. The host supplies the approved endpoints. Strip ambient credential behavior and proxy env. Reject userinfo, fragments, ambiguous host/path authority and non-public addresses (including mapped/reserved forms); validate every DNS address and bind the actual socket to one approved resolved address while retaining original TLS hostname/SNI. Re-validate explicit redirects, count them and keep them inside the approved set. No opaque external writes, browser, mail, shells, auth or raw credential surfaces. Bounded total deadline, body, headers where transport permits, decompression and results. If the connection cannot be provably pinned, fail closed.

## Code map
Existing HTTPX/httpcore are installed. Providers use a separate transport contract, which should remain unchanged. New module under src/yantra/tools owns the read path; tools/workspace.py is an unrelated local primitive.

## Scope
src/yantra/tools/http_read.py, tests/unit/test_v1_http_read.py, docs/architecture/scoped-http-read.md. No dependency change, adapters that may redirect without validation, live sockets, credentials, runtime wiring or separate generic execution capabilities. Preserve the approved spec. No commit, push or deployment.

## Red first
Cover exact endpoint allow/denial, private and mixed DNS, address pinning and SNI with test transport, redirects that change scheme/origin/path and loops, timeout and stream cleanup on cancellation and oversized inputs. Include invalid DNS and deceptive address representations using synthetic hosts.

## Checks
Focused offline tests, Ruff lint and format, source Pyright with the uv interpreter. Document any unverified transport guarantee precisely.

## Parity
Use synthetic DNS and mocked I/O or loopback unit fixtures without real external traffic. No public target probing. Keep browser affinity and enforcement out of this unit.

## Reply
List files, tests, exact enforcement points and any proof limits. No external traffic or private data.
