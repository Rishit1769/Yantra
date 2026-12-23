FORCE-Task: T-F08-postgres-python-wire-client
FORCE-Domain: postgres-persistence

# Goal
Correct the reviewed Python HTTP client bounds and error semantics. Repository: /Users/rishitsingh/Coding /Yantra. Check Git and preserve the uncommitted client work. Do not commit, push or deploy.

## Delta
Approved dream_build.md lines 2525–2568. Include async token supplier waits within one absolute request deadline; a supplier timeout before send is typed and known non-commit. Sync suppliers are trusted and must be documented local/nonblocking. Enforce the service's ASCII bearer syntax and length before header construction, with generic redacted error. Request identity encoding and bound raw response bytes before decoding; reject compressed responses instead of allowing HTTPX to allocate expanded payload before the limit. Confirm oversized or malformed responses after transmit on a mutation report uncertainty, including response envelope/shape validation where possible. Preserve stable 401/403/404/409 shapes. Do not change routes. If supporting explicit private trust roots, use a verified SSLContext with active hostname/certificate validation; arbitrary transport is a trusted fixture seam.

## Scope and checks
Only the existing client, tests and its docs. Add targeted cases for delayed supplier, token format/length, compressed response, and malformed successful mutation response. Run focused pytest, strict Pyright and Ruff. Report exact results and concise LANE NOTES.
