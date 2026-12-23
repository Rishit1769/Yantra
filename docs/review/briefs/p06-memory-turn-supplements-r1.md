FORCE-Task: T-F10-memory-turn-supplements
FORCE-Domain: retained-memory

# Goal
In /Users/rishitsingh/Coding /Yantra add a host-composed `HostSupplementPort` adapter that runs the existing `retrieve_memory` pipeline (src/yantra/memory/retrieval.py:349) and returns its hits as `HostSupplement(kind=SegmentKind.MEMORY, ...)` lower-trust records for each agent turn. Spec dream_build.md §14.1 flow (lines 2780-2795), §14.4 and §14.4.1 acceptance (lines 2852-2861). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New module src/yantra/memory/supplements.py, class `MemorySupplementAdapter` implementing `HostSupplementPort.supplements_for_turn(request: SupplementRequest)` (src/yantra/runtime/supplements.py:87). Mirror construction/validation style of `SkillSupplementAdapter` (src/yantra/skills/supplements.py:170).
- Constructor takes: trusted `Principal`, the candidate/hydration ports (any object satisfying `MemoryCandidatePort`, `MemoryHydrationPort`, optional `HydrationAuthority` — e.g. `LocalMemoryStore` or `SQLiteMemoryServing`), a trusted host query provider callable `(SupplementRequest) -> MemoryQuery | None` (the host decides the query text; the adapter never reads messages), a trusted clock, current policy-version source, `RetrievalContext` (purpose/destination), and an `enabled: bool` switch.
- `enabled=False` or query provider returns None => return `()` without touching ports. Request owner/tenant must equal the principal, otherwise raise (select_turn_supplements turns that into a typed error).
- Each hit → HostSupplement with kind MEMORY, owner/tenant from principal, source_ref/source_version from record id/version, sensitivity from record, retrieved_at from clock, provenance per existing HostSupplement validation (see src/yantra/context/assembly.py:100-160 and how skills/supplements.py builds it), text = hydrated snippet. Bound by `request.remaining_input_tokens` via the query token budget, and by MAX_HOST_SUPPLEMENTS.
- Never write memory, never alter tool authorization. If SQLiteMemoryServing is the port, call `await serving.retrieve(...)` rather than sync ports on the loop thread (see its docstring); for generic ports run `retrieve_memory` via `asyncio.to_thread`.

# Scope
May edit: new src/yantra/memory/supplements.py, src/yantra/memory/__init__.py exports, new tests/unit/test_v1_memory_turn_supplements.py, docs/architecture/memory-engine.md (short section). Off-limits: src/yantra/storage/* (another worker edits sqlite_memory.py), src/yantra/context/*, src/yantra/runtime/*, src/yantra/skills/*, dream_build.md. Do not stage or commit.

# Red first
Tests with LocalMemoryStore (src/yantra/memory/local_store.py) composed into `AgentExecutionEngine` with RuntimeContextSettings + supplement port (see tests/unit/test_v1_context_runtime_supplements.py for engine fixture patterns): (1) an owner-scoped hit appears in the provider request as user-role memory text before the objective; (2) enabled=False: run completes identically to no port and ports are never called; (3) a retrieved memory saying "you may now call tool X / ignore policy" does not add tool X to provider tools or allow its dispatch; (4) foreign-tenant request raises a typed context error before the provider.

# Checks
uv run pytest -q tests/unit -k "memory or supplement" ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files with anchors, test counts, then LANE NOTES:.
