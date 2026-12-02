# Scoped Pinned HTTP Read

`yantra.tools.http_read` implements the read-only HTTP extraction primitive from
the approved specification (§9.4 HTTP extraction and browser tools; §9.7
verified workspace/host isolation), restricted to what can be enforced in a
trusted in-process handler without a browser or a live egress firewall.

It answers one question: *can this exact, host-approved HTTPS request target be
read once, with the request provably pinned to a validated address, under hard
resource bounds?* Approval is per request target (authority plus an exact path
and query), not per host: naming a host and port does not grant access to any
path on it. It is not a browser, not a fetcher for arbitrary URLs, and not an
OS sandbox.

```mermaid
flowchart TD
  URL["Candidate URL"] --> Policy["Exact endpoint + approved target lookup"]
  Policy -->|reject| Deny1["No socket opened"]
  Policy --> Resolution["Resolve host"]
  Resolution --> Validate["Validate every address is public"]
  Validate -->|mixed/private/mapped| Deny2["Reject before connect"]
  Validate --> Pin["Pick one validated numeric address"]
  Pin --> Connect["Connect to that literal address, verify peer"]
  Connect --> TLS["TLS with original hostname for SNI + cert check"]
  TLS --> Read["Bounded read by deadline and bytes"]
  Read --> Redirect{"3xx + Location?"}
  Redirect -->|yes| Policy2["Revalidate same origin + approved target, bounded count"]
  Policy2 --> Resolution
  Redirect -->|no| Result["Bounded HttpReadResult"]
```

## Public surface

Data-only and synchronous: callers pass `HttpEndpoint` values and a URL string,
and receive an immutable `HttpReadResult`. No sockets, hooks, or callbacks cross
the boundary.

* `HttpEndpoint(host, port=443, targets=("/path", "/path?query"))` — one exact
  approved authority plus the exact request targets readable on it. At least
  one target is required. Targets are literal, validated at construction, and
  matched by equality; no normalisation or decoding is applied at match time.
* `HttpReadLimits(...)` — URL length, body bytes, header count/bytes, redirect
  count, total seconds, and DNS answer count.
* `HttpReadClient(endpoints, *, limits, resolver, backend_factory, clock, ssl_context)` —
  builds the pinned transport; tests inject a synthetic resolver and a scripted
  backend.
* `HttpReadClient.read(url) -> HttpReadResult` — performs exactly one bounded
  GET (plus explicit same-origin, approved-target redirects).
* `resolve_public_addresses(host, port, *, resolver, limits)` — the reusable
  address policy check: every answer must be publicly routable or the request
  is denied.

`HttpReadResult` carries `requested_url`, `final_url`, `status_code`, bounded
response headers, `content_type`, body, `sha256`, `byte_count`,
`redirect_count`, the `pinned_address` actually connected to, and the
`tls_server_name` used for SNI.

## Enforcement points

| Control | Where | Behavior |
|---|---|---|
| Exact allowed authority | `_validate_url` lookup | Only `https` + an exact `(host, port)` in the approved set. |
| Exact approved target | `_validate_url` membership | The validated path and query must equal an approved target literally; naming an authority grants no path or query. Initial and redirect targets use the same check. |
| Userinfo / fragment / backslash / non-ASCII / whitespace / control | `_validate_url` | Rejected before any resolution or socket. |
| Encoded / ambiguous path aliases | `_validate_request_target` | Rejects empty segments, dot segments (raw or percent-encoded), path parameters (`;`), empty query markers, malformed escapes, and percent escapes for `/`, `\`, `?`, `#`, `%`, or control bytes. |
| Port | `_validate_url` | Parsed port must equal the endpoint port; invalid ports raise. |
| Public addresses only | `resolve_public_addresses` / `_is_public_ip` | Rejects loopback, private, link-local, multicast, reserved, unspecified, IPv4-mapped private, 6to4/Teredo, deprecated IPv4-compatible, and any mixed DNS answer. |
| Pin one address | `_PinnedBackend.connect_tcp` | Ignores the resolved-by-name path; connects to one literal validated address and rejects a foreign authority or port. |
| Peer verification | `_PinnedStream` | Compares `getpeername()` to the pinned address before and after TLS. |
| SNI + certificate | `_PinnedStream.start_tls` | Requires `server_hostname` to equal the approved host; uses a `CERT_REQUIRED`, `check_hostname=True` context. |
| Redirects | `_validate_redirect` | Rejects scheme, origin, userinfo, backslash, whitespace, and fragment changes; the redirected path and query must be an approved target on the same endpoint; re-resolves and re-validates each hop; bounded count. |
| Total deadline | `_BoundedResolver` + `_PinnedStream` + body loop | The absolute deadline caps the caller's DNS wait, every socket read/write, and the body loop, so a slow-drip server cannot extend total time per chunk. |
| Body / headers / results | `_read_body`, `_bound_headers` | Fail closed on limit overflow; no truncation. |
| Decompression | `_reject_encoding` | Sends `Accept-Encoding: identity` and rejects any non-identity `Content-Encoding`; the client never decompresses. |
| Ambient credentials / proxy | `_request_headers`, direct `httpcore` use | Fixed headers only; no `Authorization`, `Cookie`, `Proxy-*`, netrc, or environment proxy handling. |

## Transport

The primitive constructs `httpcore.HTTPConnection` directly with a custom
`NetworkBackend`, one connection per hop, HTTP/1.1 only, and no connection
reuse. Using `httpcore` rather than `httpx.Client` is deliberate: `httpx` reads
`HTTP_PROXY`/`HTTPS_PROXY`/`NO_PROXY` and `.netrc`; the pinned path never does.
`httpcore` is already installed as an `httpx` dependency, so no dependency was
added or changed.

## Bounds

Defaults: 2048-byte URL, 2 MiB body, 100 headers / 32 KiB header bytes, 5
redirects, 30-second total deadline, 16 DNS answers. All are configurable via
`HttpReadLimits` and validated as non-negative/positive at construction. A
per-connection wire budget (header bytes + body bytes + 64 KiB framing slack) is
enforced in the pinned stream, so a response cannot make `httpcore` buffer more
than that before the post-parse header and body checks apply.

## Proof status and limits

Verified by the offline suite (`tests/unit/test_v1_http_read.py`) using synthetic
DNS and a scripted `httpcore` backend:

* exact allow/deny of endpoints for initial URLs and redirects; a different path
  or query on an approved host is rejected before any resolver or transport
  call;
* rejection of encoded separators, percent-encoded dot segments, path
  parameters, empty query markers, and malformed escapes, both as approved
  targets and as requested URLs;
* private, mixed, reserved, mapped, and deceptive-host resolution failures;
* the validated address is the one passed to the backend and the approved host
  is the SNI value;
* same-origin, approved-target path redirects are followed; scheme/origin/
  userinfo/backslash/whitespace/fragment changes, unapproved paths or queries,
  and loops are rejected;
* body, header, redirect, and deadline bounds; stream cleanup on cancellation
  and on oversize input;
* a resolver that blocks forever is bounded by the caller's remaining deadline,
  and a second read fails closed without starting a second resolver thread;
* no ambient credential or proxy header reaches the wire.

**Not verified here, and not claimed:**

* No real socket, DNS, or TLS handshake is exercised by the tests; the
  certificate and peer checks are verified structurally, not against a live
  endpoint.
* No egress network firewall. `_is_public_ip` validates DNS answers, but the
  module cannot prevent a route change to a non-public address after resolution,
  nor DNS rebinding at a lower layer; pinning to the validated numeric address
  is the mitigation for the latter.
* No protection against a hostile process running as the same user, or against a
  kernel/OS-level compromise.
* DNS runs in a daemon thread and is bounded from the caller's side, but
  `socket.getaddrinfo` cannot be forcibly cancelled. A stuck lookup keeps its
  daemon thread alive until the platform resolver returns; while it is
  outstanding, this client refuses further resolutions rather than spawning
  unbounded threads, so subsequent reads fail closed with a timeout. The
  abandoned thread is not joined at shutdown.
* Redirects are limited to the original origin even when another endpoint is
  approved; cross-endpoint navigation is intentionally not supported.
* HTTP/2, compression, client certificates, cookies, authentication, browser
  affinity, and any external write are out of scope for this unit.
* Cross-platform behavior is the same Python/`httpcore` path on every OS; this
  unit was exercised only on the macOS development host.
