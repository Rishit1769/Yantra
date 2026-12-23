## 1. Goal
Enforce section 3.1 host-supplied ownership at the in-memory storage boundary and add negative tests. Approved evidence: “IDs are opaque globally unique identifiers and never grant access. An authenticated principal contains owner, tenant, instance, channel/device, granted policy and trust level; it is injected by the host, not supplied by a model.”

## 2. Decisions already made
Add an immutable host-supplied principal contract in core. Use UUIDs for owner, tenant and instance and bounded identifiers for channel or device, policy reference and trust classification. This task only enforces exact tenant and owner equality at storage, not policy grants for external effects. Preserve InMemoryStorage() for an isolated, explicitly local in-process usage with an instance-private principal. Provide a host-only way to obtain a principal-bound view of the same store, without accepting resource-supplied identity. A derived session belongs to the bound principal. Under the same effective owner and tenant, it can be read by a second authorized view. Return the same typed not-found result for absent and foreign session on every read or write; retain global duplicate-ID and event sequence invariants. Document the host trust requirement and the pre-release API change. No OS authentication implementation or remote host is introduced here. Do not add fields that let sessions claim or override authority. Keep current caller behavior and tests.

## 3. Code map
Repo /Users/rishitsingh/Coding /Yantra. Read dream_build.md:955–1022, storage/base.py at src/yantra/storage/base.py:15, storage/memory.py at src/yantra/storage/memory.py:14, tests/unit/test_storage.py and docs/specifications/persistence-contract.md. Reuse RecordNotFoundError and the asyncio lock. Runtime engine currently has no storage integration and is outside this task.

## 4. Scope
Edit only src/yantra/core/identity.py, src/yantra/storage/{memory.py,base.py,__init__.py}, tests/unit/test_v1_identity.py and docs/specifications/persistence-contract.md. Do not commit. Preserve approved specification and all existing dirty files. No dependencies.

## 5. Red first
Create test_bound_storage_rejects_foreign_owner_and_tenant in tests/unit/test_v1_identity.py. Create a session and event under one principal and exercise all storage read/write entry points under both a foreign owner and a foreign tenant using known IDs. Confirm failure prior to implementation. Include positive same-owner/tenant view and legacy default behavior.

## 6. Checks
Use the container's configured package access; do not change permissions. Run uv sync --locked, uv run pytest tests/unit/test_storage.py tests/unit/test_v1_identity.py, uv run ruff check on changed files. Report any blocked checks.

## 7. Parity
Pure Python API, deterministic offline tests, no live identity provider. Keep lock and event sequence semantics across shared views on supported OSes.

## 8. Reply
Maximum eight lines: changed files and behavior, red and green counts, skipped checks and reason, session evidence.
