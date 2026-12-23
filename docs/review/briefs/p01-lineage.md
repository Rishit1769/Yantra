## 1. Goal
Implement typed lineage, payload references and config epochs for approved section 3.4. Evidence: “A derived payload takes the intersection of purposes and destinations, shortest expiry and strongest classification of its inputs; transformations never remove source lineage.”

## 2. Decisions already made
Use immutable Pydantic models with extra fields forbidden and bounded collections/fields. Model one immutable per-source record carrying the declared fields and a separately derived aggregate preserving each source record (including account, version and deletion dependencies). Verify same owner across derivation; reject empty input, cross-owner or over-limit aggregate. Explicitly distinguish local, account-bound and unknown source. Represent deterministic permitted purposes/destinations; missing or unknown provenance must prevent authority. Use the §27.3 classification order public, user-private, sensitive, credential; credential data cannot be disclosed into model or remote context. Keep optional digest genuinely optional and never derive or retain one automatically. Enforce aware expiry and use explicit test clock values. PayloadRef is metadata only. Preserve immutable preference digest and typed ConfigEpoch versions; authorization from a snapshot is stale upon policy, grant or resource ceiling change (a fresh live authorization is required), and preference updates alone don't invalidate pinned runs. Add pure functions for derivation and a fail-closed access decision supplied with asserted current policy/epoch by trusted callers. Provide no I/O or runtime wiring here; later hydration/dispatch tasks must invoke the controls and verify the actual boundaries.

## 3. Code map
Repo /Users/rishitsingh/Coding /Yantra. Read dream_build.md:1079–1103 and :4507–4516. Reuse Pydantic conventions from src/yantra/core/agent.py. No existing lineage types. Identity worker owns core/identity.py, storage, its tests and persistence-contract.md. Do not import its unfinished code.

## 4. Scope
Edit only src/yantra/core/lineage.py, tests/unit/test_v1_lineage.py and docs/specifications/lineage-contract.md. Preserve approved specification and existing dirty files. Do not commit. No dependencies.

## 5. Red first
Create test_lineage_derivation_intersects_authority_and_preserves_sources and test_revoked_grant_epoch_denies_replay. Include conflicting scopes, exact expiry, unknown source, cross-owner and highest classification assertions. Demonstrate failure before implementation.

## 6. Checks
Use a worker-specific UV_PROJECT_ENVIRONMENT under /tmp so it does not rewrite shared .venv. Run uv sync --locked, uv run pytest tests/unit/test_v1_lineage.py, and uv run ruff check on changed Python files. Report counts or specific blocker.

## 7. Parity
Deterministic pure functions; no external services, OS identity or local clock dependency. UTC-aware comparisons with explicit now.

## 8. Reply
Maximum eight lines: code/test/doc anchors, red and green counts, skipped checks and reason, worker session evidence.
