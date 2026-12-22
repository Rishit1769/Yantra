"""Typed, bounded memory contracts for YANTRA retained memory (§14.1-§14.4).

This package currently defines the record, query and hit contracts plus the
pure admission gates for writes and retrieval. It deliberately contains no
storage, keyword index, embedding route or provider call: admission only
decides whether a caller-supplied record or query may proceed, and every
negative outcome is a typed denial.

Guiding invariants (approved specification 2780-2861):

* working memory is run-local and can never be admitted for retention;
* every retained record carries the exact authenticated owner and tenant,
  opaque content/source references, an explicit sensitivity label, explicit
  retention consent, a bounded expiry and compatible policy provenance;
* records never embed raw content, provider reasoning or credentials, only
  opaque references and bounded metadata;
* retrieval defaults to bounded keyword search over the caller's own scope and
  requires an explicit, unexpired grant plus a host-bound authority for any
  broader scope; a record's own consent flag never authorizes retention without
  the host-bound retention authority;
* immutable record digests are derived from the canonical JSON encoding so a
  stored reference can be re-verified without trusting the caller.
"""

from __future__ import annotations

from yantra.memory.admission import (
    MemoryDecision,
    MemoryDenialReason,
    RetentionAuthority,
    ScopeAuthority,
    admit_memory_query,
    admit_memory_write,
)
from yantra.memory.contracts import (
    MAX_QUERY_CHARS,
    MAX_RESULTS,
    MAX_RETENTION_DAYS,
    MAX_SCOPE_REFS,
    MAX_SNIPPET_CHARS,
    MAX_SOURCE_REFS,
    MAX_TOKEN_BUDGET,
    MEMORY_RECORD_SCHEMA_VERSION,
    MemoryHit,
    MemoryKind,
    MemoryQuery,
    MemoryRecord,
    MemoryScopeGrant,
    MemoryTimeFilter,
    RetentionConsent,
    RetentionPolicy,
    ScoreType,
    SearchStrategy,
    memory_record_digest,
)
from yantra.memory.local_store import (
    MAX_LOCAL_BYTES,
    MAX_LOCAL_RECORDS,
    MAX_LOCAL_TEXT_BYTES,
    MAX_LOCAL_TOMBSTONES,
    LocalMemoryStore,
    MemoryStoreError,
)
from yantra.memory.retrieval import (
    MAX_CANDIDATES,
    HydratedMemory,
    HydrationAuthority,
    MemoryCandidatePort,
    MemoryHydrationPort,
    MemoryRetrievalError,
    MemoryRetrievalResult,
    RetrievalContext,
    estimate_tokens,
    memory_provenance_digest,
    memory_retrieval_score,
    retrieve_memory,
)
from yantra.memory.supplements import (
    MemorySupplementAdapter,
    MemorySupplementError,
    MemorySupplementInvalidError,
)

__all__ = [
    "MAX_CANDIDATES",
    "MAX_LOCAL_BYTES",
    "MAX_LOCAL_RECORDS",
    "MAX_LOCAL_TEXT_BYTES",
    "MAX_LOCAL_TOMBSTONES",
    "MAX_QUERY_CHARS",
    "MAX_RESULTS",
    "MAX_RETENTION_DAYS",
    "MAX_SCOPE_REFS",
    "MAX_SNIPPET_CHARS",
    "MAX_SOURCE_REFS",
    "MAX_TOKEN_BUDGET",
    "MEMORY_RECORD_SCHEMA_VERSION",
    "HydratedMemory",
    "HydrationAuthority",
    "LocalMemoryStore",
    "MemoryCandidatePort",
    "MemoryDecision",
    "MemoryDenialReason",
    "MemoryHit",
    "MemoryHydrationPort",
    "MemoryKind",
    "MemoryQuery",
    "MemoryRecord",
    "MemoryRetrievalError",
    "MemoryRetrievalResult",
    "MemoryScopeGrant",
    "MemoryStoreError",
    "MemorySupplementAdapter",
    "MemorySupplementError",
    "MemorySupplementInvalidError",
    "MemoryTimeFilter",
    "RetrievalContext",
    "RetentionAuthority",
    "RetentionConsent",
    "RetentionPolicy",
    "ScopeAuthority",
    "ScoreType",
    "SearchStrategy",
    "admit_memory_query",
    "admit_memory_write",
    "estimate_tokens",
    "memory_provenance_digest",
    "memory_record_digest",
    "memory_retrieval_score",
    "retrieve_memory",
]
