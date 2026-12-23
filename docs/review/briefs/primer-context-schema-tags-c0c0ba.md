Context compiler uses approved §§7.1–7.4. compile_context is pure and immutable, keeps mandatory segments and indivisible validated tool schemas, returns deterministic omission order/digest. HOST provenance required for trusted roles; runtime must derive provenance itself. Fallback one token per UTF-8 byte plus configured safety margin, with provider estimator injection. Test tests/unit/test_v1_context_compiler.py. Runtime and retrieval integration pending.


Runtime explicit RuntimeContextSettings opt-in compiles real gateway model-window and remaining-run capacity into safe provider messages with exact call-result pairing. Pass actual max output no larger than compiled reserve or scheduler limit. Unknown capacity fails prior to dispatch. Test tests/unit/test_v1_context_runtime.py. Bounded retrieval/cache/redaction remain separate.


DefinitionCache is a process-local LRU of verified immutable host tool/skill definitions. Construct it from the trusted Principal; DefinitionKey requires owner UUID, tenant UUID, version and canonical payload digest. Foreign keys read as absent, cannot be inserted and cannot be enumerated. Retain no authorization decisions or protected retrieval content. Cache is an explicit seam, with runtime caller integration pending. Focused checks: tests/unit/test_v1_context_definition_cache.py.


Bounded runtime uses only live authorized schemas. RuntimeContextSettings.required_tool_names makes eligible names mandatory; standalone None preserves legacy all-required. Optional complete schemas rank by objective/host metadata, cost, name; optional rank IDs break priority ceiling ties. Forwarding preserves original authorized order without modifying dispatch authority. Focused runtime checks: tests/unit/test_v1_context_runtime.py.


assemble_host_request_context compiles bounded HostSupplement skill, memory and summary only. Host must already authorize retrieval; owner and tenant checked again. Revalidate instance, reject credential class and host/model provenance. Only retained lower-trust user-role content renders before objective, without tool payload. Frozen digest carries source ref/version, owner, sensitivity, retrieval time and provenance. No automatic loading. Tests in tests/unit/test_v1_context_supplements.py.


AgentExecutionEngine optional HostSupplementPort is trusted composition only and requires RuntimeContextSettings. Query once per turn with minimal scoped metadata and after real positive model/run input capacity; no message/tool payload. Iteration capped and failures sanitized before compile and provider. Concrete skill/memory adapter pending. Focused: tests/unit/test_v1_context_runtime_supplements.py.


4b7a1a1 preflight bounds raw history to 4096 entries before iteration and schemas before ranking, then enforces combined segment cap and raw byte limits before rendering or estimation. Preserve pending/linked groups, mandatory budget and stable ordinary digest. tests/unit/test_v1_context_input_bounds.py. Indexed history source remains separate.


27ae8d7 ScopedDefinitionCache reuses existing bounded cache; exact admission, host-only TTL clock, current boolean authorization plus digest on both fetch/list. Denial and callback failure are misses. Invalidation uses all exact provided selectors. One current admission per immutable definition key, replacing prior without widening disclosure. No cache for protected retrieved content or decisions. tests/unit/test_v1_context_scoped_definition_cache.py.


Indexed SQLite history (b8f4c74, §§7.1–7.5): sqlite_history.read_session_history_window is a private principal-bound transaction seam. LIMIT pages traverse messages_session_order by exclusive ordinal. SQL omits oversized values before decoding, windows preserve linked tool results, and unsupported cursors fail closed. The returned cursor is the last emitted ordinal. No runtime entry point uses this seam yet. Tests: tests/unit/test_v1_sqlite_history_window.py.


Bound SQLite access (3d941bc): SQLiteStorage and BoundSQLiteStorage expose async read_session_history_window through existing principal-bound reader pool operations. Calls use bound scope, exclusive ordinal, and optional limits. Tests include foreign tenant/owner and closed storage. Generic storage protocol and runtime composition are separate.


Derived summaries (c440fce, §§7.1–7.5): context.summaries validates bounded confidence, exact ordered original references, revision, owner/tenant, and expiry. Live authority checks the exact digest and references; time is sampled again before release. Authorized output is an optional untrusted summary using the existing HostSupplement entry; the host record retains full evidence. test_v1_context_summaries.py.


Runtime history (4dab0a9): SupplementRequest carries the actual optional session id; host may compose HistorySupplementAdapter. Pre-read authorization sees the exact scoped selection; final authorization sees ordered record IDs only. One bounded window becomes optional untrusted visible user/assistant text, with deterministic provenance and strict rejection of mixed protocol/privileged content. test_v1_context_runtime_history.py.


Scoped cache freshness (540f16f): fetch/keys recheck time and entry identity after live authority; keys additionally rechecks earlier entries after later callbacks. Denial or expiry discards only the observed entry, never a reentrant replacement. Exact scope and bounded LRU semantics remain. test_v1_context_scoped_definition_cache.py.


Schema tags (017903c): RuntimeContextSettings tool_capability_tags are bounded host metadata, validated again before indexed optional ranking. Only authorized candidates enter the index. Provider wire and absent-tag ranking remain unchanged. test_v1_context_runtime.py.
