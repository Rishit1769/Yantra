"""Frozen migration-5 tables and additive migration-6 index for retained memory.

Scope
-----
This module is the durable on-disk baseline for retained memory
(dream_build.md §14.2-§14.5) and *only* schema: no read, write, ranking,
tombstone-enforcement or restore path is wired here. A public serving surface
must wait for the separately verified authorization, rehydration, lineage and
restore-release units.

Keyword baseline
----------------
§14.3 permits "SQLite FTS5 or bounded indexed keyword search". This schema uses
the portable second option: a normal ``memory_keyword`` table with an
owner/tenant-prefixed index, not an FTS5 virtual table. FTS5 is a compile-time
option of the host SQLite library, so depending on it would make the durable
default unavailable on builds that omit it; a plain index works on every
supported build, and FTS5 remains an optional later acceleration.

Migration 6 adds only the covering ``(owner_id, tenant_id, token, memory_id)``
term-lookup index. It is additive and leaves every migration-1 to migration-5
statement and recorded checksum byte-for-byte unchanged.

Deletion evidence
-----------------
§14.5 requires minimal operational evidence kept independently of sensitive
payloads, and a tombstone ledger that restore re-applies before serving.
``memory_tombstone`` is append-only evidence keyed by owner, tenant and memory
id, with no foreign key to ``memory_record``: it must outlive the physical
record. ``memory_epoch`` is the per-owner/tenant deletion epoch that a later
writer increments atomically with a tombstone. ``memory_record.state`` makes an
invalidated record unavailable to any future search predicate immediately,
while ``memory_content`` and ``memory_keyword`` cascade away only when the
record row itself is physically purged.

Content bounds
--------------
``memory_content`` stores the bounded user-facing snippet separately from
metadata so metadata scans never read payload text. The column checks mirror
:data:`yantra.memory.contracts.MAX_SNIPPET_CHARS` (1024 characters) and the
ephemeral store's byte ceiling (4096 bytes); the writer is still responsible
for tokenizing only admitted content.

Checksum contract
-----------------
Migration 5 records a checksum over exactly this text, so no statement below
may be edited once applied. An edit makes every existing v5 database fail
closed by design.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

#: Bounded snippet limits mirrored by column checks.
MAX_MEMORY_SNIPPET_CHARS: Final = 1024
MAX_MEMORY_SNIPPET_BYTES: Final = 4096
MAX_MEMORY_TOKEN_CHARS: Final = 64
MAX_MEMORY_TOMBSTONE_REASON_CHARS: Final = 64

MIGRATION_5_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS memory_record (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        memory_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK (kind IN ('episodic', 'semantic', 'procedural')),
        content_ref TEXT NOT NULL,
        content_version INTEGER NOT NULL CHECK (content_version >= 1),
        content_size INTEGER NOT NULL CHECK (content_size >= 0),
        content_media_type TEXT NOT NULL,
        content_lineage_id TEXT NOT NULL,
        source_refs TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        expiry TEXT,
        sensitivity TEXT NOT NULL,
        confidence REAL NOT NULL CHECK (confidence >= 0 AND confidence <= 1),
        retention_consent TEXT NOT NULL
            CHECK (retention_consent IN ('not-granted', 'explicit-opt-in')),
        retention_policy_ref TEXT NOT NULL,
        retention_policy_version INTEGER NOT NULL CHECK (retention_policy_version >= 1),
        record_digest TEXT NOT NULL,
        embedding_ref TEXT,
        embedding_model TEXT,
        provenance_owner_id TEXT NOT NULL,
        provenance_account_id TEXT,
        provenance_source_kind TEXT NOT NULL,
        provenance_source_ref TEXT NOT NULL,
        provenance_source_version TEXT NOT NULL,
        provenance_classification TEXT NOT NULL,
        provider_policy_version INTEGER NOT NULL CHECK (provider_policy_version >= 1),
        purposes TEXT NOT NULL,
        destinations TEXT NOT NULL,
        provenance_expires_at TEXT,
        provenance_content_digest TEXT,
        deletion_dependency_ids TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('active', 'tombstoned')),
        tombstoned_at TEXT,
        tombstone_reason TEXT,
        PRIMARY KEY (owner_id, memory_id),
        UNIQUE (owner_id, tenant_id, memory_id),
        CHECK ((embedding_ref IS NULL) = (embedding_model IS NULL)),
        CHECK (
            (state = 'active' AND tombstoned_at IS NULL AND tombstone_reason IS NULL)
            OR (
                state = 'tombstoned'
                AND tombstoned_at IS NOT NULL
                AND tombstone_reason IS NOT NULL
            )
        )
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS memory_record_scope
        ON memory_record (owner_id, tenant_id, state, kind, updated_at)
    """,
    """
    CREATE INDEX IF NOT EXISTS memory_record_expiry
        ON memory_record (state, expiry)
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_content (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        memory_id TEXT NOT NULL,
        content_text TEXT NOT NULL
            CHECK (length(content_text) BETWEEN 1 AND 1024),
        content_bytes INTEGER NOT NULL
            CHECK (content_bytes BETWEEN 1 AND 4096),
        content_sha256 TEXT NOT NULL,
        PRIMARY KEY (owner_id, tenant_id, memory_id),
        FOREIGN KEY (owner_id, tenant_id, memory_id)
            REFERENCES memory_record (owner_id, tenant_id, memory_id)
            ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_keyword (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        memory_id TEXT NOT NULL,
        token TEXT NOT NULL CHECK (length(token) BETWEEN 1 AND 64),
        PRIMARY KEY (owner_id, tenant_id, memory_id, token),
        FOREIGN KEY (owner_id, tenant_id, memory_id)
            REFERENCES memory_record (owner_id, tenant_id, memory_id)
            ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS memory_keyword_lookup
        ON memory_keyword (owner_id, tenant_id, token)
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_tombstone (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        memory_id TEXT NOT NULL,
        tombstoned_at TEXT NOT NULL,
        reason TEXT NOT NULL CHECK (length(reason) BETWEEN 1 AND 64),
        evidence_digest TEXT NOT NULL,
        source_epoch INTEGER NOT NULL CHECK (source_epoch >= 0),
        PRIMARY KEY (owner_id, tenant_id, memory_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS memory_tombstone_cleanup
        ON memory_tombstone (tombstoned_at)
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_epoch (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        epoch INTEGER NOT NULL CHECK (epoch >= 0),
        updated_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, tenant_id)
    )
    """,
)

#: Exact name of the migration-6 covering keyword term-lookup index.
MEMORY_KEYWORD_TERM_LOOKUP_INDEX: Final = "memory_keyword_term_lookup"

#: Exact key columns and order the migration-6 index must own.
MEMORY_KEYWORD_TERM_LOOKUP_COLUMNS: Final[tuple[str, ...]] = (
    "owner_id",
    "tenant_id",
    "token",
    "memory_id",
)

#: Exact ordered column shape of every v6 retained-memory table.
MEMORY_TABLE_COLUMNS: Final[Mapping[str, tuple[str, ...]]] = {
    "memory_record": (
        "owner_id",
        "tenant_id",
        "memory_id",
        "kind",
        "content_ref",
        "content_version",
        "content_size",
        "content_media_type",
        "content_lineage_id",
        "source_refs",
        "created_at",
        "updated_at",
        "expiry",
        "sensitivity",
        "confidence",
        "retention_consent",
        "retention_policy_ref",
        "retention_policy_version",
        "record_digest",
        "embedding_ref",
        "embedding_model",
        "provenance_owner_id",
        "provenance_account_id",
        "provenance_source_kind",
        "provenance_source_ref",
        "provenance_source_version",
        "provenance_classification",
        "provider_policy_version",
        "purposes",
        "destinations",
        "provenance_expires_at",
        "provenance_content_digest",
        "deletion_dependency_ids",
        "state",
        "tombstoned_at",
        "tombstone_reason",
    ),
    "memory_content": (
        "owner_id",
        "tenant_id",
        "memory_id",
        "content_text",
        "content_bytes",
        "content_sha256",
    ),
    "memory_keyword": (
        "owner_id",
        "tenant_id",
        "memory_id",
        "token",
    ),
    "memory_tombstone": (
        "owner_id",
        "tenant_id",
        "memory_id",
        "tombstoned_at",
        "reason",
        "evidence_digest",
        "source_epoch",
    ),
    "memory_epoch": (
        "owner_id",
        "tenant_id",
        "epoch",
        "updated_at",
    ),
}

#: Migration 6 refuses to reuse any pre-existing object of this name, so a
#: same-name suspicious index fails closed instead of being silently adopted.
MIGRATION_6_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE INDEX memory_keyword_term_lookup
        ON memory_keyword (owner_id, tenant_id, token, memory_id)
    """,
)

#: Tables this migration owns, exported for the adapter's required-table check.
MEMORY_TABLES: Final[frozenset[str]] = frozenset(
    {
        "memory_record",
        "memory_content",
        "memory_keyword",
        "memory_tombstone",
        "memory_epoch",
    }
)

__all__ = [
    "MAX_MEMORY_SNIPPET_BYTES",
    "MAX_MEMORY_SNIPPET_CHARS",
    "MAX_MEMORY_TOKEN_CHARS",
    "MAX_MEMORY_TOMBSTONE_REASON_CHARS",
    "MEMORY_KEYWORD_TERM_LOOKUP_COLUMNS",
    "MEMORY_KEYWORD_TERM_LOOKUP_INDEX",
    "MEMORY_TABLES",
    "MEMORY_TABLE_COLUMNS",
    "MIGRATION_5_STATEMENTS",
    "MIGRATION_6_STATEMENTS",
]
