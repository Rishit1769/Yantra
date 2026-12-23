## Goal
Correct the outstanding P01 bounded canonical JSON defects under approved dream_build.md lines 1045–1078. Resume the existing dirty implementation.
## Decisions already made
Validate Unicode scalar strings in both decoded keys and values, rejecting escaped unpaired surrogates and retaining valid surrogate pairs. Make duplicate key and unexpected input errors payload-free. Reject oversized bytes before UTF-8 decode and wrap json.loads ValueError for integer conversion bounds in CanonicalJSONError, preserving specific CanonicalJSONError and JSONDecodeError handling. Preserve public event and encoder contracts.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. See src/yantra/core/serialization.py, tests/unit/test_v1_serialization.py, docs/specifications/compatibility-policy.md.
## Scope
Only those three files. Do not commit, push, deploy, expose credentials, alter other repositories, or change dream_build.md. Host execution, no isolation claims. Preserve other dirty work.
## Red first
Add negative escaped unpaired surrogate tests for key and value, positive paired escapes, and check duplicate key diagnostics exclude a sensitive fixture key. Run focused tests before edits.
## Checks
uv run pytest tests/unit/test_v1_serialization.py and Ruff lint/format on the two Python files.
## Parity
Pure Python offline. Keep finite-number and collection/depth limits and byte-stable valid encoding.
## Reply
Give changed files, red/green results and remaining issues in at most eight lines.
