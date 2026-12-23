FORCE-Task: T-F10-memory-keyword-retrieval
FORCE-Domain: retained-memory

# Goal
In /Users/rishitsingh/Coding /Yantra, check exact draft and fix boundedness and post-hydration authority. Approved §14.2–14.5.

# Decisions already made
Do not tuple-materialize a candidate iterable beyond its cap; take at most cap + 1, then refuse before hydration. Count UTF-8 bytes as conservative fallback (analogous to verified context) and truncate on valid code point boundaries. Do not use malformed/mismatched or over-limit hydration output. Revalidate exact current host authorization after hydration before returning content. Preserve ranking and keyword filter responsibility of the trusted candidate adapter. Document that contractual responsibility accurately. No persistence or network.

# Scope
Existing memory draft/test/doc only. No staging, commits, push or credentials. Preserve approved spec.

# Red first
Overlong streaming feed consumes at most cap+1; revocation during hydrate yields no hit; multibyte snippets do not exceed total budget.

# Checks
Focused memory tests plus Ruff/Pyright.

# Parity
Preserve bounded host-only source interface and fail closed.

# Reply
Actual tests, gaps and LANE NOTES.
