"""Frozen migration-7 tables for durable schedule admission (§15.3, §15.6).

Scope
-----
This module is schema only: it defines the persisted schedule definition and
occurrence tables, their column checks and the earliest-due index. The
principal-bound admission, claim and settlement operations live in
:mod:`yantra.storage.sqlite_schedule`. Migration 7 is additive and leaves every
migration-1 to migration-6 statement and recorded checksum byte-for-byte
unchanged.

Checksum contract
-----------------
Migration 7 records a checksum over exactly :data:`MIGRATION_7_STATEMENTS`, so
no statement below may be edited once applied. An edit makes every existing v7
database fail closed by design.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

#: Exact name of the migration-7 earliest-due index.
SCHEDULE_DEFINITION_NEXT_DUE_INDEX: Final = "schedule_definition_next_due"

#: Exact key columns and order the earliest-due index must own.
SCHEDULE_DEFINITION_NEXT_DUE_COLUMNS: Final[tuple[str, ...]] = (
    "owner_id",
    "tenant_id",
    "next_due_utc",
)

#: Exact ordered column shape of every v7 schedule table.
SCHEDULE_TABLE_COLUMNS: Final[Mapping[str, tuple[str, ...]]] = {
    "schedule_definition": (
        "owner_id",
        "tenant_id",
        "schedule_id",
        "version",
        "definition_json",
        "definition_digest",
        "enabled",
        "next_due_utc",
        "last_evaluated_utc",
        "updated_at",
    ),
    "schedule_occurrence": (
        "owner_id",
        "tenant_id",
        "occurrence_id",
        "schedule_id",
        "schedule_version",
        "local_time",
        "fold",
        "due_utc",
        "state",
        "run_id",
        "claimed_at",
        "settled_at",
    ),
}

#: Tables this migration owns, exported for the adapter's required-table check.
SCHEDULE_TABLES: Final[frozenset[str]] = frozenset(
    {
        "schedule_definition",
        "schedule_occurrence",
    }
)

#: Migration 7 additive statements; order is part of the recorded checksum.
MIGRATION_7_STATEMENTS: Final[tuple[str, ...]] = (
    """
    CREATE TABLE IF NOT EXISTS schedule_definition (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        schedule_id TEXT NOT NULL,
        version INTEGER NOT NULL CHECK (version >= 1),
        definition_json TEXT NOT NULL,
        definition_digest TEXT NOT NULL CHECK (length(definition_digest) = 64),
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        next_due_utc TEXT,
        last_evaluated_utc TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (owner_id, tenant_id, schedule_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS schedule_definition_next_due
        ON schedule_definition (owner_id, tenant_id, next_due_utc)
    """,
    """
    CREATE TABLE IF NOT EXISTS schedule_occurrence (
        owner_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL,
        occurrence_id TEXT NOT NULL CHECK (length(occurrence_id) = 64),
        schedule_id TEXT NOT NULL,
        schedule_version INTEGER NOT NULL CHECK (schedule_version >= 1),
        local_time TEXT NOT NULL,
        fold INTEGER NOT NULL CHECK (fold IN (0, 1)),
        due_utc TEXT NOT NULL,
        state TEXT NOT NULL
            CHECK (state IN ('claimed', 'missed', 'completed', 'failed', 'cancelled')),
        run_id TEXT UNIQUE,
        claimed_at TEXT,
        settled_at TEXT,
        PRIMARY KEY (owner_id, tenant_id, occurrence_id),
        FOREIGN KEY (owner_id, tenant_id, schedule_id)
            REFERENCES schedule_definition (owner_id, tenant_id, schedule_id)
            ON DELETE CASCADE
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS schedule_occurrence_schedule_state
        ON schedule_occurrence (owner_id, tenant_id, schedule_id, state)
    """,
)

__all__ = [
    "MIGRATION_7_STATEMENTS",
    "SCHEDULE_DEFINITION_NEXT_DUE_COLUMNS",
    "SCHEDULE_DEFINITION_NEXT_DUE_INDEX",
    "SCHEDULE_TABLES",
    "SCHEDULE_TABLE_COLUMNS",
]
