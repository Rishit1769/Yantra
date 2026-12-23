## 1. Goal
Implement the bounded versioned canonical JSON and event reader contracts specified in §3.3. Evidence: “Unknown enum variants fail closed at authority boundaries; forward-compatible event consumers can preserve unknown event types without executing them. Hashes are computed over deterministic canonical encoding with version and normalized fields.”

## 2. Decisions already made
Provide a reusable core helper for new versioned canonical JSON objects: stable sorted keys, UTF-8, compact separators, strict finite JSON primitives, schema version included in the encoding, fail clearly for over-limit bytes, nested depth or collection size. Use deterministic ordering without sorting arrays. Treat application-specific strings/numbers as already normalized by schema validators; document this scope. For decoded input, reject duplicate object keys, malformed UTF-8, invalid constants and over-limit data. Integrate bounded validation into the existing event deserializer; known event schema version is exactly "1", and legacy payloads that omit it retain version-one behavior. Existing deserialize_event remains strict. Provide a separate explicitly observational reader for unknown event tags and supported schema version, using a distinct result type never accepted as ExecutionEvent. Unknown version must fail closed, known malformed events must still fail, and no event carries execution authority. Do not change existing authorization signatures, live effects, tools digest imports or Message API in this task.

## 3. Code map
Repo /Users/rishitsingh/Coding /Yantra. Approved dream_build.md:1045–1078. Read src/yantra/core/events.py, tests/unit/test_contracts.py, existing deterministic encoding settings in src/yantra/tools/execution.py:238. Other workers own identity/storage or lineage; their files are outside this task.

## 4. Scope
Only src/yantra/core/serialization.py, src/yantra/core/events.py, tests/unit/test_v1_serialization.py, docs/specifications/compatibility-policy.md. Do not commit, modify permissions, change the approved spec or change existing dirty files. No dependencies.

## 5. Red first
Add tests for same digest across equivalent differently ordered UTF-8 JSON, different digest across schema versions, rejected malformed/oversized/deep data using test limits, strict event rejection of unknown type/version, observational preservation of unknown tags, and unchanged known event round trip. Demonstrate failure before changes.

## 6. Checks
Use a worker-specific UV_PROJECT_ENVIRONMENT under /tmp, not the repository .venv. Run uv sync --locked, uv run pytest tests/unit/test_v1_serialization.py tests/unit/test_contracts.py, and Ruff on changed Python files. Report any specific failure.

## 7. Parity
Deterministic offline Python 3.12+, no locale-dependent serialization or network. Keep JSON error handling bounded and independent of platform.

## 8. Reply
Maximum eight lines: relevant file anchors, red and green results, limitations and session evidence.
