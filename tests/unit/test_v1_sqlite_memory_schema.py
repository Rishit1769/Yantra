"""Schema and migration tests for durable retained-memory metadata (§14.2-§14.5).

Every fixture is a temporary local SQLite database under ``tmp_path``. The
tests pin the migration-5 baseline only: blank creation, upgrade from the
previous (v4) schema with existing data intact, transactional rollback of a
failed migration, owner/tenant-scoped keyword-index membership with cascading
derived rows, and durable tombstone/epoch evidence. No memory writer, reader,
ranking or restore path is exercised here, because none is wired in this slice.
"""

from __future__ import annotations

import asyncio
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from yantra.core.identity import Principal, TrustLevel
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.storage import sqlite as sqlite_module
from yantra.storage.base import SessionRecord
from yantra.storage.sqlite import (
    SQLiteInitializationError,
    SQLiteStorage,
    SQLiteStorageError,
)
from yantra.storage.sqlite_artifacts import MIGRATION_4_STATEMENTS
from yantra.storage.sqlite_backup import SQLiteBackupVerificationError, verify_snapshot
from yantra.storage.sqlite_effect_schema import MIGRATION_3_STATEMENTS
from yantra.storage.sqlite_memory_schema import (
    MAX_MEMORY_SNIPPET_BYTES,
    MAX_MEMORY_SNIPPET_CHARS,
    MAX_MEMORY_TOKEN_CHARS,
    MEMORY_TABLES,
    MIGRATION_5_STATEMENTS,
    MIGRATION_6_STATEMENTS,
)

OCCURRED_AT = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
OWNER = "123e4567-e89b-12d3-a456-426614174000"
TENANT = "223e4567-e89b-12d3-a456-426614174001"
OTHER_OWNER = "0f8fad5b-d9cb-469f-a165-70867728950e"
OTHER_TENANT = "0f8fad5b-d9cb-469f-a165-70867728950f"


def _principal(owner: str = OWNER, tenant: str = TENANT) -> Principal:
    from uuid import UUID

    return Principal(
        owner_id=UUID(owner),
        tenant_id=UUID(tenant),
        instance_id=uuid4(),
        channel="test",
        trust_level=TrustLevel.STANDARD,
        policy_ref="test:none",
    )


def _connect(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path, isolation_level=None)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    finally:
        connection.close()
    return {str(row[0]) for row in rows}


def _ledger(path: Path) -> list[tuple[int, str]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT version, checksum FROM yantra_schema_migration ORDER BY version"
        ).fetchall()
    finally:
        connection.close()
    return [(int(row[0]), str(row[1])) for row in rows]


def _rows(path: Path, sql: str, params: tuple[object, ...] = ()) -> list[tuple[object, ...]]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(sql, params).fetchall()
    finally:
        connection.close()
    return [(tuple(row)) for row in rows]


def _indexes_for(path: Path, table: str) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?",
            (table,),
        ).fetchall()
    finally:
        connection.close()
    return {str(row[0]) for row in rows}


def _index_columns(path: Path, index: str) -> list[str]:
    connection = sqlite3.connect(path)
    try:
        rows = connection.execute(f"PRAGMA index_info('{index}')").fetchall()
    finally:
        connection.close()
    return [str(row[2]) for row in rows]


def _write_database_at_version(
    path: Path, *, version: int, memory_id: str | None = None
) -> tuple[SessionRecord, Message]:
    """Create a valid legacy database using only frozen v1-v5 statements."""
    session = SessionRecord(metadata={"label": f"pre-v{version}"})
    message = Message(role=MessageRole.USER, content=(TextContent(text="keep me"),))
    statements_by_version = {
        1: sqlite_module._SCHEMA_STATEMENTS,  # pyright: ignore[reportPrivateUsage]
        2: sqlite_module._MIGRATION_2_STATEMENTS,  # pyright: ignore[reportPrivateUsage]
        3: MIGRATION_3_STATEMENTS,
        4: MIGRATION_4_STATEMENTS,
        5: MIGRATION_5_STATEMENTS,
    }
    connection = _connect(path)
    try:
        connection.execute("BEGIN EXCLUSIVE")
        for applied_version in range(1, version + 1):
            for statement in statements_by_version[applied_version]:
                connection.execute(statement)
            connection.execute(
                "INSERT INTO yantra_schema_migration (version, checksum, applied_at) "
                "VALUES (?, ?, ?)",
                (
                    applied_version,
                    sqlite_module._MIGRATIONS[applied_version][1],  # pyright: ignore[reportPrivateUsage]
                    datetime.now(UTC).isoformat(),
                ),
            )
        connection.execute(
            "INSERT INTO sessions (session_id, owner_id, tenant_id, created_at, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                str(session.session_id),
                OWNER,
                TENANT,
                session.created_at.isoformat(),
                session.model_dump_json(),
            ),
        )
        connection.execute(
            "INSERT INTO messages (session_id, ordinal, message_id, payload_json) "
            "VALUES (?, ?, ?, ?)",
            (str(session.session_id), 1, str(message.message_id), message.to_json()),
        )
        if memory_id is not None:
            _insert_record(connection, memory_id=memory_id)
            _insert_tokens(connection, memory_id=memory_id, tokens=("release", "checklist"))
        connection.execute("COMMIT")
    finally:
        connection.close()
    return session, message


def _write_v4_database(path: Path) -> tuple[SessionRecord, Message]:
    """Create a valid migration-4 database using only the frozen v1-v4 statements."""
    return _write_database_at_version(path, version=4)


def _insert_record(
    connection: sqlite3.Connection,
    *,
    owner_id: str = OWNER,
    tenant_id: str = TENANT,
    memory_id: str,
    kind: str = "episodic",
    state: str = "active",
    tombstoned_at: str | None = None,
    tombstone_reason: str | None = None,
) -> None:
    connection.execute(
        """
        INSERT INTO memory_record (
            owner_id, tenant_id, memory_id, kind, content_ref, content_version,
            content_size, content_media_type, content_lineage_id, source_refs,
            created_at, updated_at, expiry, sensitivity, confidence,
            retention_consent, retention_policy_ref, retention_policy_version,
            record_digest, embedding_ref, embedding_model, provenance_owner_id,
            provenance_account_id, provenance_source_kind, provenance_source_ref,
            provenance_source_version, provenance_classification,
            provider_policy_version, purposes, destinations, provenance_expires_at,
            provenance_content_digest, deletion_dependency_ids, state, tombstoned_at,
            tombstone_reason
        ) VALUES (
            ?, ?, ?, ?, 'content-a', 1, 128, 'text/plain', 'lineage-a', '["run-1"]',
            ?, ?, NULL, 'user-private', 0.75, 'explicit-opt-in', 'memory.default', 1,
            'digest-a', NULL, NULL, ?, NULL, 'local', 'run-1', '1', 'user-private',
            1, '["memory.retrieval"]', '["model"]', NULL, NULL, '[]', ?, ?, ?
        )
        """,
        (
            owner_id,
            tenant_id,
            memory_id,
            kind,
            OCCURRED_AT.isoformat(),
            OCCURRED_AT.isoformat(),
            owner_id,
            state,
            tombstoned_at,
            tombstone_reason,
        ),
    )


def _insert_content(connection: sqlite3.Connection, *, memory_id: str, text: str) -> None:
    connection.execute(
        "INSERT INTO memory_content "
        "(owner_id, tenant_id, memory_id, content_text, content_bytes, content_sha256) "
        "VALUES (?, ?, ?, ?, ?, 'sha')",
        (OWNER, TENANT, memory_id, text, len(text.encode("utf-8"))),
    )


def _insert_tokens(
    connection: sqlite3.Connection, *, memory_id: str, tokens: tuple[str, ...]
) -> None:
    for token in tokens:
        connection.execute(
            "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token) "
            "VALUES (?, ?, ?, ?)",
            (OWNER, TENANT, memory_id, token),
        )


@asynccontextmanager
async def _opened(path: Path, principal: Principal | None = None):
    storage = await SQLiteStorage.open(path, principal=principal or _principal())
    try:
        yield storage
    finally:
        await storage.close()


# ---------------------------------------------------------------------------
# Blank creation and portability of the keyword baseline
# ---------------------------------------------------------------------------


async def test_blank_database_applies_v6_memory_schema(tmp_path: Path) -> None:
    path = tmp_path / "fresh.db"
    async with _opened(path) as storage:
        assert storage.guarantees.schema_version == sqlite_module.SCHEMA_VERSION
        assert sqlite_module.SCHEMA_VERSION == 7

    assert _ledger(path)[-1] == (7, sqlite_module._MIGRATION_7_CHECKSUM)  # pyright: ignore[reportPrivateUsage]
    assert _ledger(path)[-2] == (6, sqlite_module._MIGRATION_6_CHECKSUM)  # pyright: ignore[reportPrivateUsage]
    assert MEMORY_TABLES <= _tables(path)

    report = verify_snapshot(path, expected_schema_version=7)
    assert report.ok is True
    assert report.schema_version == 7


async def test_keyword_baseline_uses_plain_index_not_fts5(tmp_path: Path) -> None:
    # The portable baseline must not depend on an optional SQLite compile-time
    # module, so no migration statement may create an FTS5 virtual table.
    combined = "\n".join((*MIGRATION_5_STATEMENTS, *MIGRATION_6_STATEMENTS)).lower()
    assert "fts" not in combined
    assert "virtual table" not in combined

    path = tmp_path / "portable.db"
    async with _opened(path):
        pass

    connection = _connect(path)
    try:
        virtual = connection.execute(
            "SELECT name FROM sqlite_master WHERE sql LIKE '%VIRTUAL TABLE%'"
        ).fetchall()
        assert virtual == []
        indexes = _indexes_for(path, "memory_keyword")
        assert "memory_keyword_lookup" in indexes
        assert "memory_keyword_term_lookup" in indexes
        assert _index_columns(path, "memory_keyword_term_lookup") == [
            "owner_id",
            "tenant_id",
            "token",
            "memory_id",
        ]
        plan = connection.execute(
            "EXPLAIN QUERY PLAN SELECT memory_id FROM memory_keyword "
            "INDEXED BY memory_keyword_term_lookup "
            "WHERE owner_id = ? AND tenant_id = ? AND token = ? "
            "ORDER BY memory_id ASC LIMIT ?",
            (OWNER, TENANT, "release", 512),
        ).fetchall()
    finally:
        connection.close()
    details = " ".join(str(row[-1]) for row in plan)
    # Bounded covering index access only: never a full scan, temp sort or FTS.
    assert "USING COVERING INDEX memory_keyword_term_lookup" in details
    assert "SCAN memory_keyword" not in details
    assert "TEMP B-TREE" not in details


# ---------------------------------------------------------------------------
# Upgrade from the previous schema and parity with existing data
# ---------------------------------------------------------------------------


async def test_v4_database_upgrades_to_v6_and_keeps_existing_data(tmp_path: Path) -> None:
    path = tmp_path / "v4.db"
    session, message = _write_v4_database(path)
    assert _ledger(path)[-1][0] == 4
    assert "memory_record" not in _tables(path)
    assert "memory_keyword_term_lookup" not in _indexes_for(path, "memory_keyword")

    async with _opened(path) as storage:
        assert storage.guarantees.schema_version == 7
        stored = await storage.get_session(session.session_id)
        assert stored == session
        messages = await storage.list_messages(session.session_id)
        assert [str(item.message_id) for item in messages] == [str(message.message_id)]
        block = messages[0].content[0]
        assert isinstance(block, TextContent)
        assert block.text == "keep me"

    assert _ledger(path)[-1] == (7, sqlite_module._MIGRATION_7_CHECKSUM)  # pyright: ignore[reportPrivateUsage]
    assert MEMORY_TABLES <= _tables(path)
    assert "memory_keyword_term_lookup" in _indexes_for(path, "memory_keyword")
    # The verified pre-migration snapshot was taken for the v4 state.
    assert list(tmp_path.glob("*.pre-migration-v4-*.bak"))


async def test_v5_database_upgrades_to_v6_with_v5_snapshot_and_memory_preserved(
    tmp_path: Path,
) -> None:
    path = tmp_path / "v5.db"
    memory_id = "12121212-0000-0000-0000-000000000008"
    _write_database_at_version(path, version=5, memory_id=memory_id)
    assert _ledger(path)[-1] == (5, sqlite_module._MIGRATION_5_CHECKSUM)  # pyright: ignore[reportPrivateUsage]
    assert "memory_record" in _tables(path)
    assert "memory_keyword_term_lookup" not in _indexes_for(path, "memory_keyword")
    assert "memory_keyword_lookup" in _indexes_for(path, "memory_keyword")

    async with _opened(path) as storage:
        assert storage.guarantees.schema_version == 7

    assert _ledger(path)[-1] == (7, sqlite_module._MIGRATION_7_CHECKSUM)  # pyright: ignore[reportPrivateUsage]
    assert _ledger(path)[-2] == (6, sqlite_module._MIGRATION_6_CHECKSUM)  # pyright: ignore[reportPrivateUsage]
    assert _ledger(path)[-3] == (5, sqlite_module._MIGRATION_5_CHECKSUM)  # pyright: ignore[reportPrivateUsage]
    assert "memory_keyword_term_lookup" in _indexes_for(path, "memory_keyword")
    assert _rows(
        path,
        "SELECT memory_id, token FROM memory_keyword WHERE owner_id = ? AND tenant_id = ? "
        "ORDER BY token",
        (OWNER, TENANT),
    ) == [(memory_id, "checklist"), (memory_id, "release")]
    assert _rows(
        path,
        "SELECT COUNT(*) FROM memory_record WHERE owner_id = ? AND memory_id = ?",
        (OWNER, memory_id),
    ) == [(1,)]

    snapshots = sorted(tmp_path.glob("*.pre-migration-v5-*.bak"))
    assert len(snapshots) == 1
    report = verify_snapshot(snapshots[0], expected_schema_version=5)
    assert report.ok is True
    assert report.schema_version == 5
    assert "memory_keyword_term_lookup" not in _indexes_for(snapshots[0], "memory_keyword")
    assert _ledger(snapshots[0])[-1] == (5, sqlite_module._MIGRATION_5_CHECKSUM)  # pyright: ignore[reportPrivateUsage]


async def test_failed_migration_rolls_back_and_leaves_v4_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "broken.db"
    session, _ = _write_v4_database(path)
    before_tables = _tables(path)

    monkeypatch.setitem(
        sqlite_module._MIGRATIONS,  # pyright: ignore[reportPrivateUsage]
        5,
        (("CREATE TABLE memory_record (this is not valid sql",), "unused-checksum"),
    )
    with pytest.raises(SQLiteStorageError):
        await SQLiteStorage.open(path, principal=_principal())

    # The failed upgrade is atomic: no partial tables and the old ledger stays.
    assert _ledger(path)[-1][0] == 4
    assert _tables(path) == before_tables

    # With the real migration restored the same file upgrades cleanly.
    monkeypatch.undo()
    async with _opened(path) as storage:
        assert storage.guarantees.schema_version == 7
        assert (await storage.get_session(session.session_id)) == session
    assert MEMORY_TABLES <= _tables(path)


async def test_failed_v6_migration_rolls_back_and_leaves_v5_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "broken-v6.db"
    memory_id = "13131313-0000-0000-0000-000000000009"
    session, _ = _write_database_at_version(path, version=5, memory_id=memory_id)
    before_tables = _tables(path)

    monkeypatch.setitem(
        sqlite_module._MIGRATIONS,  # pyright: ignore[reportPrivateUsage]
        6,
        (("CREATE INDEX memory_keyword_term_lookup ON this is not valid sql",), "unused"),
    )
    with pytest.raises(SQLiteStorageError):
        await SQLiteStorage.open(path, principal=_principal())

    assert _ledger(path)[-1][0] == 5
    assert _tables(path) == before_tables
    assert "memory_keyword_term_lookup" not in _indexes_for(path, "memory_keyword")

    monkeypatch.undo()
    async with _opened(path) as storage:
        assert storage.guarantees.schema_version == 7
        assert (await storage.get_session(session.session_id)) == session
    assert "memory_keyword_term_lookup" in _indexes_for(path, "memory_keyword")
    assert _rows(
        path,
        "SELECT COUNT(*) FROM memory_keyword WHERE owner_id = ? AND memory_id = ?",
        (OWNER, memory_id),
    ) == [(2,)]


# ---------------------------------------------------------------------------
# Owner/tenant-scoped index membership and derived-row lifecycle
# ---------------------------------------------------------------------------


async def test_keyword_membership_is_owner_and_tenant_scoped(tmp_path: Path) -> None:
    path = tmp_path / "scope.db"
    async with _opened(path):
        pass

    connection = _connect(path)
    try:
        connection.execute("BEGIN")
        _insert_record(connection, memory_id="aaaaaaaa-0000-0000-0000-000000000001")
        _insert_tokens(
            connection,
            memory_id="aaaaaaaa-0000-0000-0000-000000000001",
            tokens=("release", "checklist"),
        )
        _insert_record(
            connection,
            owner_id=OTHER_OWNER,
            tenant_id=OTHER_TENANT,
            memory_id="bbbbbbbb-0000-0000-0000-000000000002",
        )
        connection.execute(
            "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token) "
            "VALUES (?, ?, ?, ?)",
            (OTHER_OWNER, OTHER_TENANT, "bbbbbbbb-0000-0000-0000-000000000002", "release"),
        )
        connection.execute("COMMIT")
    finally:
        connection.close()

    connection = _connect(path)
    try:
        rows = connection.execute(
            "SELECT memory_id FROM memory_keyword WHERE owner_id = ? AND tenant_id = ? "
            "AND token = ? ORDER BY memory_id",
            (OWNER, TENANT, "release"),
        ).fetchall()
        assert [str(row[0]) for row in rows] == ["aaaaaaaa-0000-0000-0000-000000000001"]

        # A token row can never attach to another owner's or tenant's record.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token) "
                "VALUES (?, ?, ?, ?)",
                (OTHER_OWNER, OTHER_TENANT, "aaaaaaaa-0000-0000-0000-000000000001", "leak"),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token) "
                "VALUES (?, ?, ?, ?)",
                (OWNER, OTHER_TENANT, "aaaaaaaa-0000-0000-0000-000000000001", "leak"),
            )
        # Content follows the same exact scope.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO memory_content "
                "(owner_id, tenant_id, memory_id, content_text, content_bytes, content_sha256) "
                "VALUES (?, ?, ?, 'leak', 4, 'sha')",
                (OTHER_OWNER, OTHER_TENANT, "aaaaaaaa-0000-0000-0000-000000000001"),
            )
    finally:
        connection.close()


async def test_purge_cascades_derived_rows_but_tombstone_and_epoch_survive(
    tmp_path: Path,
) -> None:
    path = tmp_path / "purge.db"
    async with _opened(path):
        pass

    memory_id = "cccccccc-0000-0000-0000-000000000003"
    connection = _connect(path)
    try:
        connection.execute("BEGIN")
        _insert_record(connection, memory_id=memory_id)
        _insert_content(connection, memory_id=memory_id, text="release checklist")
        _insert_tokens(connection, memory_id=memory_id, tokens=("release", "checklist"))
        connection.execute(
            "INSERT INTO memory_tombstone "
            "(owner_id, tenant_id, memory_id, tombstoned_at, reason, evidence_digest, "
            "source_epoch) VALUES (?, ?, ?, ?, 'user-deletion', 'evidence-digest', 1)",
            (OWNER, TENANT, memory_id, OCCURRED_AT.isoformat()),
        )
        connection.execute(
            "INSERT INTO memory_epoch (owner_id, tenant_id, epoch, updated_at) VALUES (?, ?, 1, ?)",
            (OWNER, TENANT, OCCURRED_AT.isoformat()),
        )
        connection.execute("COMMIT")

        connection.execute(
            "DELETE FROM memory_record WHERE owner_id = ? AND memory_id = ?",
            (OWNER, memory_id),
        )
        assert connection.execute(
            "SELECT COUNT(*) FROM memory_content WHERE owner_id = ?", (OWNER,)
        ).fetchone() == (0,)
        assert connection.execute(
            "SELECT COUNT(*) FROM memory_keyword WHERE owner_id = ?", (OWNER,)
        ).fetchone() == (0,)
        # Deletion evidence is independent of the payload it revokes.
        tombstone = connection.execute(
            "SELECT reason, source_epoch FROM memory_tombstone WHERE owner_id = ?",
            (OWNER,),
        ).fetchall()
        assert [(str(row[0]), int(row[1])) for row in tombstone] == [("user-deletion", 1)]
        epoch = connection.execute(
            "SELECT epoch FROM memory_epoch WHERE owner_id = ? AND tenant_id = ?",
            (OWNER, TENANT),
        ).fetchone()
        assert epoch is not None and int(epoch[0]) == 1
    finally:
        connection.close()


# ---------------------------------------------------------------------------
# Intended tombstone/epoch storage and bounded columns
# ---------------------------------------------------------------------------


async def test_tombstone_and_epoch_rows_enforce_their_contracts(tmp_path: Path) -> None:
    path = tmp_path / "evidence.db"
    async with _opened(path):
        pass

    memory_id = "dddddddd-0000-0000-0000-000000000004"
    connection = _connect(path)
    try:
        connection.execute("BEGIN")
        _insert_record(connection, memory_id=memory_id)
        connection.execute(
            "INSERT INTO memory_tombstone "
            "(owner_id, tenant_id, memory_id, tombstoned_at, reason, evidence_digest, "
            "source_epoch) VALUES (?, ?, ?, ?, 'user-deletion', 'evidence-digest', 0)",
            (OWNER, TENANT, memory_id, OCCURRED_AT.isoformat()),
        )
        connection.execute(
            "INSERT INTO memory_epoch (owner_id, tenant_id, epoch, updated_at) VALUES (?, ?, 0, ?)",
            (OWNER, TENANT, OCCURRED_AT.isoformat()),
        )
        connection.execute("COMMIT")

        # One tombstone per owner/tenant/record, and the epoch is never negative.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO memory_tombstone "
                "(owner_id, tenant_id, memory_id, tombstoned_at, reason, evidence_digest, "
                "source_epoch) VALUES (?, ?, ?, ?, 'again', 'digest-2', 1)",
                (OWNER, TENANT, memory_id, OCCURRED_AT.isoformat()),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE memory_epoch SET epoch = -1 WHERE owner_id = ? AND tenant_id = ?",
                (OWNER, TENANT),
            )
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO memory_tombstone "
                "(owner_id, tenant_id, memory_id, tombstoned_at, reason, evidence_digest, "
                "source_epoch) VALUES (?, ?, ?, ?, ?, 'digest-3', 1)",
                (
                    OWNER,
                    TENANT,
                    "eeeeeeee-0000-0000-0000-000000000005",
                    OCCURRED_AT.isoformat(),
                    "x" * 65,
                ),
            )
        # An invalidated record must carry a complete tombstone marker.
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "UPDATE memory_record SET state = 'tombstoned' "
                "WHERE owner_id = ? AND memory_id = ?",
                (OWNER, memory_id),
            )
        # Working memory is never durably retained.
        with pytest.raises(sqlite3.IntegrityError):
            _insert_record(
                connection,
                memory_id="ffffffff-0000-0000-0000-000000000006",
                kind="working",
            )
    finally:
        connection.close()


async def test_content_and_token_bounds_are_enforced(tmp_path: Path) -> None:
    path = tmp_path / "bounds.db"
    async with _opened(path):
        pass

    memory_id = "10101010-0000-0000-0000-000000000007"
    connection = _connect(path)
    try:
        connection.execute("BEGIN")
        _insert_record(connection, memory_id=memory_id)
        connection.execute("COMMIT")

        for text, size in (
            ("", 1),
            ("x" * (MAX_MEMORY_SNIPPET_CHARS + 1), 1),
            ("ok", 0),
            ("ok", MAX_MEMORY_SNIPPET_BYTES + 1),
        ):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO memory_content "
                    "(owner_id, tenant_id, memory_id, content_text, content_bytes, "
                    "content_sha256) VALUES (?, ?, ?, ?, ?, 'sha')",
                    (OWNER, TENANT, memory_id, text, size),
                )
        for token in ("", "t" * (MAX_MEMORY_TOKEN_CHARS + 1)):
            with pytest.raises(sqlite3.IntegrityError):
                connection.execute(
                    "INSERT INTO memory_keyword (owner_id, tenant_id, memory_id, token) "
                    "VALUES (?, ?, ?, ?)",
                    (OWNER, TENANT, memory_id, token),
                )
    finally:
        connection.close()


@pytest.mark.parametrize(
    "index_sql",
    (
        "CREATE INDEX memory_keyword_term_lookup ON memory_keyword (owner_id, token)",
        "CREATE INDEX memory_keyword_term_lookup "
        "ON memory_keyword (owner_id, tenant_id, token, memory_id DESC)",
        "CREATE INDEX memory_keyword_term_lookup "
        "ON memory_keyword (owner_id, tenant_id, token, memory_id) "
        "WHERE token = 'release'",
    ),
)
async def test_preexisting_same_name_wrong_index_fails_closed_untouched(
    tmp_path: Path, index_sql: str
) -> None:
    path = tmp_path / "wrong-pending.db"
    memory_id = "14141414-0000-0000-0000-00000000000a"
    _write_database_at_version(path, version=5, memory_id=memory_id)
    connection = _connect(path)
    try:
        connection.execute(index_sql)
        recorded = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            ("memory_keyword_term_lookup",),
        ).fetchone()
    finally:
        connection.close()
    assert recorded is not None

    with pytest.raises(SQLiteInitializationError, match="keyword index"):
        await SQLiteStorage.open(path, principal=_principal())

    # No migration ran, no backup was published, and the suspicious index
    # remains exactly as the host created it.
    assert _ledger(path)[-1][0] == 5
    assert not list(tmp_path.glob("*.pre-migration-v5-*.bak"))
    connection = _connect(path)
    try:
        unchanged = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            ("memory_keyword_term_lookup",),
        ).fetchone()
    finally:
        connection.close()
    assert unchanged == recorded


async def test_applied_v6_missing_or_wrong_index_fails_closed_not_recreated(
    tmp_path: Path,
) -> None:
    path = tmp_path / "damaged-v6.db"
    async with _opened(path):
        pass
    assert _ledger(path)[-1][0] == 7

    connection = _connect(path)
    try:
        connection.execute("DROP INDEX memory_keyword_term_lookup")
    finally:
        connection.close()
    with pytest.raises(SQLiteInitializationError, match="keyword index"):
        await SQLiteStorage.open(path, principal=_principal())
    assert "memory_keyword_term_lookup" not in _indexes_for(path, "memory_keyword")
    assert _ledger(path)[-1][0] == 7

    connection = _connect(path)
    try:
        connection.execute(
            "CREATE INDEX memory_keyword_term_lookup ON memory_keyword (owner_id, token)"
        )
        recorded = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            ("memory_keyword_term_lookup",),
        ).fetchone()
    finally:
        connection.close()
    with pytest.raises(SQLiteInitializationError, match="keyword index"):
        await SQLiteStorage.open(path, principal=_principal())
    with pytest.raises(SQLiteBackupVerificationError):
        verify_snapshot(path, expected_schema_version=7)
    assert _index_columns(path, "memory_keyword_term_lookup") == ["owner_id", "token"]
    connection = _connect(path)
    try:
        unchanged = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'index' AND name = ?",
            ("memory_keyword_term_lookup",),
        ).fetchone()
    finally:
        connection.close()
    assert unchanged == recorded


def test_migration_ledger_rejects_an_unknown_version(tmp_path: Path) -> None:
    # The contiguity rule still fails closed; a fabricated v8 row is unknown.
    path = tmp_path / "gap.db"

    async def _create() -> None:
        async with _opened(path):
            pass

    async def _try_open() -> None:
        storage = await SQLiteStorage.open(path, principal=_principal())
        await storage.close()

    asyncio.run(_create())
    connection = sqlite3.connect(path)
    try:
        connection.execute(
            "INSERT INTO yantra_schema_migration (version, checksum, applied_at) "
            "VALUES (8, 'unknown', ?)",
            (datetime.now(UTC).isoformat(),),
        )
        connection.commit()
    finally:
        connection.close()

    with pytest.raises(SQLiteInitializationError):
        asyncio.run(_try_open())
