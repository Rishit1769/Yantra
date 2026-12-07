"""Shared transition/checkpoint contract across memory, SQLite and Prisma.

The same test bodies run against the three actual adapters that implement the
overlap of :class:`yantra.storage.transitions.PersistenceTransitionPort`:

* the in-memory adapter (``InMemoryStorage``);
* the durable SQLite adapter (``SQLiteStorage``);
* the optional Prisma/PostgreSQL adapter through the authenticated Python
  HTTPS client (``PostgresTransitionPort`` over ``PostgresServiceClient``).

The overlap exercised here is intentionally narrow and exact (dream_build.md
12.4, 13.1): a committed transition replays byte-identically, a reused
idempotency key with a changed canonical request conflicts, a stale version
conflicts without mutating, a foreign authenticated scope cannot transition or
read a checkpoint, and one committed checkpoint reads back exactly.

Only the memory and SQLite arms run by default. The Prisma arm is opt-in and
requires a disposable, migrated PostgreSQL plus a built service:

    export YANTRA_FIXTURE_POSTGRES_URL="postgres://user:pass@127.0.0.1:5432/fixture"
    # one-time in infra/persistence-service: npm ci && npm run check
    # migrate the disposable database: npx prisma migrate deploy
    uv run pytest tests/unit/test_v1_persistence_transition_parity.py -q

The live arm starts a disposable self-signed HTTPS listener (via ``openssl``)
around the package's ``startHttpsServer`` and a Prisma-backed store. It never
uses Docker, provider credentials or a network beyond loopback. When the URL is
absent the live arm is skipped; setting ``YANTRA_REQUIRE_LIVE_PG=1`` turns that
absence into a failure so a required run cannot silently pass.

This is a parity test for the transition/checkpoint overlap only. It does not
claim full ``Storage`` parity: the Prisma boundary is reference-only and does
not carry messages, events lists or the durable effect journal as ``Storage``
does.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest

from yantra.core.errors import RecordNotFoundError, StorageConflictError
from yantra.core.events import RunTransitionEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.states import RunState
from yantra.storage.base import SessionRecord
from yantra.storage.memory import InMemoryStorage
from yantra.storage.postgres_client import PostgresServiceClient
from yantra.storage.postgres_transitions import PostgresTransitionPort
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.transitions import (
    PersistenceCapabilities,
    TransitionCheckpoint,
    TransitionRequest,
    TransitionResult,
)

OCCURRED_AT = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
CHECKPOINT_DIGEST = "c" * 64
STATE_REF = f"artifact:sha256:{'d' * 64}"

ADAPTERS = ("memory", "sqlite", "prisma-postgres")
LIVE_REQUIRED_ENV = "YANTRA_REQUIRE_LIVE_PG"
LIVE_URL_ENV = "YANTRA_FIXTURE_POSTGRES_URL"


def _principal(*, owner_id: UUID | None = None, tenant_id: UUID | None = None) -> Principal:
    owner = owner_id or uuid4()
    return Principal(
        owner_id=owner,
        tenant_id=tenant_id or owner,
        instance_id=uuid4(),
        channel="fixture",
        policy_ref="fixture:none",
        trust_level=TrustLevel.STANDARD,
    )


def _request(
    case: _Case,
    *,
    idempotency_key: str,
    activity: str = "advance",
    sequence: int | None = None,
    expected_version: int = 0,
    current_state: RunState = RunState.CREATED,
    next_state: RunState = RunState.READY,
    principal: Principal | None = None,
    checkpoint: TransitionCheckpoint | None = None,
    event_id: UUID | None = None,
) -> TransitionRequest:
    """Build one canonical request for the adapter's provisioning boundary."""
    bound = principal or case.principal
    return TransitionRequest.for_principal(
        bound,
        session_id=case.session_id,
        run_id=case.run_id,
        current_state=current_state,
        next_state=next_state,
        expected_version=expected_version,
        next_version=expected_version + 1,
        expected_event_sequence=case.first_transition_sequence if sequence is None else sequence,
        event=RunTransitionEvent(
            event_id=event_id or uuid4(),
            session_id=case.session_id,
            run_id=case.run_id,
            sequence=(case.first_transition_sequence if sequence is None else sequence),
            occurred_at=OCCURRED_AT,
            activity=activity,
            state=next_state,
        ),
        idempotency_key=idempotency_key,
        checkpoint=checkpoint,
    )


def _checkpoint(case: _Case) -> TransitionCheckpoint:
    return TransitionCheckpoint(
        checkpoint_id=uuid4(),
        run_id=case.run_id,
        state_version=1,
        event_cursor=case.first_transition_sequence,
        digest=CHECKPOINT_DIGEST,
        state_ref=STATE_REF,
    )


@dataclass(frozen=True)
class _Case:
    """One adapter instance prepared for a fresh session and run."""

    adapter: str
    principal: Principal
    foreign_principal: Principal
    session_id: UUID
    run_id: UUID
    first_transition_sequence: int
    expect_durable: bool
    transition: Callable[[TransitionRequest], Awaitable[TransitionResult]]
    foreign_transition: Callable[[TransitionRequest], Awaitable[TransitionResult]]
    read_checkpoint: Callable[[UUID, UUID], Awaitable[TransitionCheckpoint]]
    foreign_read_checkpoint: Callable[[UUID, UUID], Awaitable[TransitionCheckpoint]]
    capabilities: Callable[[], Awaitable[PersistenceCapabilities]]
    event_sequences: Callable[[UUID], Awaitable[tuple[int, ...]]]


@asynccontextmanager
async def _memory_case() -> AsyncGenerator[_Case]:
    storage = InMemoryStorage()
    principal = _principal()
    foreign = _principal()
    view = storage.bind_principal(principal)
    foreign_view = storage.bind_principal(foreign)
    session = SessionRecord()
    await view.create_session(session)
    run_id = uuid4()

    async def read_checkpoint(_: UUID, checkpoint_id: UUID) -> TransitionCheckpoint:
        return await view.get_checkpoint(session.session_id, checkpoint_id)

    async def foreign_read_checkpoint(_: UUID, checkpoint_id: UUID) -> TransitionCheckpoint:
        return await foreign_view.get_checkpoint(session.session_id, checkpoint_id)

    async def event_sequences(_: UUID) -> tuple[int, ...]:
        events = await view.list_events(session.session_id, run_id=run_id)
        return tuple(event.sequence for event in events)

    yield _Case(
        adapter="memory",
        principal=principal,
        foreign_principal=foreign,
        session_id=session.session_id,
        run_id=run_id,
        first_transition_sequence=1,
        expect_durable=False,
        transition=view.transition,
        foreign_transition=foreign_view.transition,
        read_checkpoint=read_checkpoint,
        foreign_read_checkpoint=foreign_read_checkpoint,
        capabilities=view.capabilities,
        event_sequences=event_sequences,
    )


@asynccontextmanager
async def _sqlite_case(tmp_path: Path) -> AsyncGenerator[_Case]:
    principal = _principal()
    foreign = _principal()
    storage = await SQLiteStorage.open(tmp_path / f"parity-{uuid4().hex}.db", principal=principal)
    try:
        foreign_view = storage.bind_principal(foreign)
        session = SessionRecord()
        await storage.create_session(session)
        run_id = uuid4()

        async def read_checkpoint(_: UUID, checkpoint_id: UUID) -> TransitionCheckpoint:
            return await storage.get_checkpoint(session.session_id, checkpoint_id)

        async def foreign_read_checkpoint(_: UUID, checkpoint_id: UUID) -> TransitionCheckpoint:
            return await foreign_view.get_checkpoint(session.session_id, checkpoint_id)

        async def event_sequences(_: UUID) -> tuple[int, ...]:
            events = await storage.list_events(session.session_id, run_id=run_id)
            return tuple(event.sequence for event in events)

        yield _Case(
            adapter="sqlite",
            principal=principal,
            foreign_principal=foreign,
            session_id=session.session_id,
            run_id=run_id,
            first_transition_sequence=1,
            expect_durable=True,
            transition=storage.transition,
            foreign_transition=foreign_view.transition,
            read_checkpoint=read_checkpoint,
            foreign_read_checkpoint=foreign_read_checkpoint,
            capabilities=storage.capabilities,
            event_sequences=event_sequences,
        )
    finally:
        await storage.close()


@dataclass(frozen=True)
class _LiveIdentity:
    owner_id: UUID
    tenant_id: UUID
    token: str


@dataclass(frozen=True)
class _LiveDescriptor:
    origin: str
    ca_path: str
    primary: _LiveIdentity
    foreign: _LiveIdentity


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _live_fixture_script() -> Path:
    return (
        _repository_root()
        / "infra"
        / "persistence-service"
        / "tests"
        / "fixtures"
        / "live-transition-server.mjs"
    )


def _live_service_directory() -> Path:
    return _repository_root() / "infra" / "persistence-service"


def _require_live_fixture() -> None:
    """Skip, or fail when required, if the opt-in PostgreSQL URL is missing."""
    if os.environ.get(LIVE_URL_ENV, "").strip():
        return
    message = (
        f"{LIVE_URL_ENV} must point at a disposable, migrated PostgreSQL to run the live "
        "Prisma arm; set YANTRA_REQUIRE_LIVE_PG=1 to make its absence an error"
    )
    if os.environ.get(LIVE_REQUIRED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}:
        pytest.fail(message)
    pytest.skip(message)


def _generate_certificate(directory: Path) -> tuple[Path, Path]:
    openssl = shutil.which("openssl")
    if openssl is None:
        raise RuntimeError("openssl is required to generate the disposable TLS fixture")
    key = directory / "server-key.pem"
    cert = directory / "server-cert.pem"
    subprocess.run(
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=localhost",
            "-addext",
            "subjectAltName=DNS:localhost,IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    return key, cert


@asynccontextmanager
async def _live_service() -> AsyncGenerator[_LiveDescriptor]:
    """Start the disposable Node HTTPS listener against the given database."""
    url = os.environ[LIVE_URL_ENV]
    service_directory = _live_service_directory()
    script = _live_fixture_script()
    if not (service_directory / "dist" / "src" / "index.js").is_file():
        raise RuntimeError(
            "infra/persistence-service is not built; run `npm run check` there before "
            "the live Prisma arm"
        )
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node is required to run the live Prisma fixture")
    if not script.is_file():
        raise RuntimeError(f"live fixture script is missing: {script}")

    directory = Path(tempfile.mkdtemp(prefix="yantra-live-transition-"))
    process: subprocess.Popen[str] | None = None
    try:
        key, cert = _generate_certificate(directory)
        descriptor_path = directory / "descriptor.json"
        environment = {
            **os.environ,
            LIVE_URL_ENV: url,
            "YANTRA_FIXTURE_TLS_KEY": str(key),
            "YANTRA_FIXTURE_TLS_CERT": str(cert),
            "YANTRA_FIXTURE_DESCRIPTOR_PATH": str(descriptor_path),
        }
        process = subprocess.Popen(
            [node, str(script)],
            cwd=str(service_directory),
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        descriptor = await _await_descriptor(process, descriptor_path)
        yield _parse_descriptor(descriptor, cert)
    finally:
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                await asyncio.to_thread(process.wait, 10)
            except subprocess.TimeoutExpired:
                process.kill()
                await asyncio.to_thread(process.wait)
        shutil.rmtree(directory, ignore_errors=True)


async def _await_descriptor(
    process: subprocess.Popen[str], descriptor_path: Path
) -> dict[str, object]:
    deadline = time.monotonic() + 30.0
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise RuntimeError(
                "the live persistence fixture exited before it was ready "
                f"(status {process.returncode})"
            )
        if descriptor_path.is_file():
            try:
                parsed = json.loads(descriptor_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                parsed = None
            if isinstance(parsed, dict) and "origin" in parsed:
                return cast("dict[str, object]", parsed)
        await asyncio.sleep(0.05)
    raise RuntimeError("the live persistence fixture did not become ready in time")


def _parse_descriptor(payload: dict[str, object], ca_path: Path) -> _LiveDescriptor:
    def identity(name: str) -> _LiveIdentity:
        raw = payload[name]
        if not isinstance(raw, dict):
            raise RuntimeError(f"live fixture descriptor has no {name} identity")
        fields = cast("dict[str, object]", raw)
        return _LiveIdentity(
            owner_id=UUID(str(fields["ownerId"])),
            tenant_id=UUID(str(fields["tenantId"])),
            token=str(fields["token"]),
        )

    origin = payload.get("origin")
    if not isinstance(origin, str):
        raise RuntimeError("live fixture descriptor has no origin")
    return _LiveDescriptor(
        origin=origin,
        ca_path=str(ca_path),
        primary=identity("primary"),
        foreign=identity("foreign"),
    )


def _live_client(
    origin: str, ca_path: str, principal: Principal, token: str
) -> PostgresServiceClient:
    # Keep TLS verification on while trusting only the disposable fixture CA.
    transport = httpx.AsyncHTTPTransport(verify=ssl.create_default_context(cafile=ca_path))
    return PostgresServiceClient(
        origin,
        principal=principal,
        token_supplier=lambda: token,
        transport=transport,
    )


@asynccontextmanager
async def _prisma_case(tmp_path: Path) -> AsyncGenerator[_Case]:
    del tmp_path  # the live fixture allocates its own disposable directory
    async with _live_service() as live:
        principal = _principal(owner_id=live.primary.owner_id, tenant_id=live.primary.tenant_id)
        foreign = _principal(owner_id=live.foreign.owner_id, tenant_id=live.foreign.tenant_id)
        client = _live_client(live.origin, live.ca_path, principal, live.primary.token)
        foreign_client = _live_client(live.origin, live.ca_path, foreign, live.foreign.token)
        port = PostgresTransitionPort(client)
        foreign_port = PostgresTransitionPort(foreign_client)
        try:
            session = await client.create_session(retention_policy="fixture")
            run = await client.create_run(
                session_id=session.session_id, definition_version="fixture.v1"
            )

            async def event_sequences(run_id: UUID) -> tuple[int, ...]:
                events = await client.list_events(run_id)
                return tuple(event.sequence for event in events)

            yield _Case(
                adapter="prisma-postgres",
                principal=principal,
                foreign_principal=foreign,
                session_id=session.session_id,
                run_id=run.run_id,
                first_transition_sequence=2,
                expect_durable=True,
                transition=port.transition,
                foreign_transition=foreign_port.transition,
                read_checkpoint=port.read_checkpoint,
                foreign_read_checkpoint=foreign_port.read_checkpoint,
                capabilities=port.capabilities,
                event_sequences=event_sequences,
            )
        finally:
            await client.aclose()
            await foreign_client.aclose()


@asynccontextmanager
async def _open_case(adapter: str, tmp_path: Path) -> AsyncGenerator[_Case]:
    if adapter == "memory":
        async with _memory_case() as case:
            yield case
    elif adapter == "sqlite":
        async with _sqlite_case(tmp_path) as case:
            yield case
    elif adapter == "prisma-postgres":
        async with _prisma_case(tmp_path) as case:
            yield case
    else:  # pragma: no cover - guarded by the parametrization
        raise AssertionError(f"unknown adapter {adapter!r}")


@pytest.fixture
def adapter(request: pytest.FixtureRequest) -> str:
    name = cast("str", request.param)
    if name == "prisma-postgres":
        _require_live_fixture()
    return name


_ADAPTER_MARK = pytest.mark.parametrize("adapter", ADAPTERS, indirect=True)


@_ADAPTER_MARK
async def test_capabilities_advertise_atomic_transitions(adapter: str, tmp_path: Path) -> None:
    async with _open_case(adapter, tmp_path) as case:
        capabilities = await case.capabilities()

    assert capabilities.atomic_transitions is True
    assert capabilities.transitions_supported is True
    assert capabilities.durable is case.expect_durable
    # The optional Prisma boundary reports features it does not carry, so this
    # shared contract never asserts effect-journal, search or lease parity.
    if case.adapter == "memory":
        assert capabilities.durable_effect_journal is False


@_ADAPTER_MARK
async def test_committed_transition_and_exact_checkpoint_read(adapter: str, tmp_path: Path) -> None:
    async with _open_case(adapter, tmp_path) as case:
        checkpoint = _checkpoint(case)
        before = await case.event_sequences(case.run_id)
        request = _request(case, idempotency_key="fixture:commit:1", checkpoint=checkpoint)

        result = await case.transition(request)

        assert result.owner_id == case.principal.owner_id
        assert result.session_id == case.session_id
        assert result.run_id == case.run_id
        assert result.state is RunState.READY
        assert result.version == 1
        assert result.event_sequence == case.first_transition_sequence
        assert result.checkpoint_id == checkpoint.checkpoint_id
        assert result.request_digest == request.request_digest
        assert result.replayed is False

        after = await case.event_sequences(case.run_id)
        assert after == (*before, case.first_transition_sequence)

        read = await case.read_checkpoint(case.run_id, checkpoint.checkpoint_id)
        assert read == checkpoint

        # A foreign authenticated scope cannot read the boundary, and an absent
        # identifier is indistinguishable from a foreign one.
        with pytest.raises(RecordNotFoundError):
            await case.foreign_read_checkpoint(case.run_id, checkpoint.checkpoint_id)
        with pytest.raises(RecordNotFoundError):
            await case.read_checkpoint(case.run_id, uuid4())


@_ADAPTER_MARK
async def test_exact_replay_returns_the_original_commit(adapter: str, tmp_path: Path) -> None:
    async with _open_case(adapter, tmp_path) as case:
        before = await case.event_sequences(case.run_id)
        request = _request(case, idempotency_key="fixture:replay:1")

        committed = await case.transition(request)
        replayed = await case.transition(request)

        assert replayed.replayed is True
        assert replayed.version == committed.version
        assert replayed.state == committed.state
        assert replayed.event_sequence == committed.event_sequence
        assert replayed.request_digest == committed.request_digest
        assert replayed.committed_at == committed.committed_at
        assert await case.event_sequences(case.run_id) == (
            *before,
            case.first_transition_sequence,
        )


@_ADAPTER_MARK
async def test_reused_key_with_a_changed_request_conflicts(adapter: str, tmp_path: Path) -> None:
    async with _open_case(adapter, tmp_path) as case:
        before = await case.event_sequences(case.run_id)
        original = _request(case, idempotency_key="fixture:changed:1", activity="start")
        committed = await case.transition(original)
        after_commit = await case.event_sequences(case.run_id)
        assert after_commit == (*before, case.first_transition_sequence)
        changed = _request(case, idempotency_key="fixture:changed:1", activity="resume")
        assert changed.request_digest != committed.request_digest

        with pytest.raises(StorageConflictError):
            await case.transition(changed)

        # The conflict inserted no second event, and the unchanged request still
        # replays the original result.
        assert await case.event_sequences(case.run_id) == after_commit
        assert (await case.transition(original)).replayed is True


@_ADAPTER_MARK
async def test_stale_version_conflicts_without_mutating(adapter: str, tmp_path: Path) -> None:
    async with _open_case(adapter, tmp_path) as case:
        before = await case.event_sequences(case.run_id)
        await case.transition(_request(case, idempotency_key="fixture:first:1"))
        stale = _request(
            case,
            idempotency_key="fixture:stale:2",
            sequence=case.first_transition_sequence,
        )

        with pytest.raises(StorageConflictError):
            await case.transition(stale)

        advanced = await case.transition(
            _request(
                case,
                idempotency_key="fixture:advance:1",
                sequence=case.first_transition_sequence + 1,
                expected_version=1,
                current_state=RunState.READY,
                next_state=RunState.RUNNING,
                activity="advance",
            )
        )
        assert advanced.version == 2
        assert advanced.state is RunState.RUNNING
        assert await case.event_sequences(case.run_id) == (
            *before,
            case.first_transition_sequence,
            case.first_transition_sequence + 1,
        )


@_ADAPTER_MARK
async def test_foreign_scope_cannot_transition_the_run(adapter: str, tmp_path: Path) -> None:
    async with _open_case(adapter, tmp_path) as case:
        await case.transition(_request(case, idempotency_key="fixture:owner:1"))
        foreign_request = _request(
            case,
            idempotency_key="fixture:foreign:1",
            sequence=case.first_transition_sequence + 1,
            expected_version=1,
            current_state=RunState.READY,
            next_state=RunState.RUNNING,
            principal=case.foreign_principal,
        )

        with pytest.raises(RecordNotFoundError):
            await case.foreign_transition(foreign_request)

        # The owner's run is untouched and can still advance.
        advanced = await case.transition(
            _request(
                case,
                idempotency_key="fixture:owner:2",
                sequence=case.first_transition_sequence + 1,
                expected_version=1,
                current_state=RunState.READY,
                next_state=RunState.RUNNING,
            )
        )
        assert advanced.version == 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(pytest.main([__file__, "-q"]))
