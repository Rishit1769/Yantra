"""Opt-in local checkpoint write and reload at one settled engine boundary.

Every case drives the real engine, a real temporary SQLite database and a real
protected artifact root under ``tmp_path``. They prove that:

* an enabled runtime commits one bounded retained document at the settled
  ``waiting_for_model`` boundary and that document reloads after a full reopen
  with the same owner, digest, state version and event cursor;
* a run without the opt-in commits no checkpoint and writes no artifact;
* an in-flight external attempt or an open model stream is refused before
  anything is written;
* a foreign principal, a tombstoned artifact, corrupted bytes or a mismatched
  expectation can never be used as checkpoint evidence;
* a reload writes nothing and grants no execution authority.

No production database, artifact root or path outside the test directory is
used.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest

from yantra.core.contracts import ProviderCapabilities, TokenUsage
from yantra.core.errors import ConfigurationError, RecordNotFoundError, StorageError
from yantra.core.events import RunTransitionEvent
from yantra.core.identity import Principal, TrustLevel
from yantra.core.lineage import ConfigEpoch, DisclosureSurface
from yantra.core.messages import Message, MessageRole, TextContent
from yantra.core.states import RunState
from yantra.providers.base import FinishReason, ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.registry import ProviderRegistry
from yantra.runtime import AgentExecutionEngine, AgentRunConfig, LocalHost, LocalPersistenceMode
from yantra.runtime.checkpoint_boundary import (
    CheckpointBoundaryMismatchError,
    CheckpointEvidenceError,
    CheckpointUnsafeBoundaryError,
)
from yantra.runtime.checkpoint_runtime import (
    CHECKPOINT_DESTINATION,
    CHECKPOINT_PURPOSE,
    CheckpointBoundaryObservation,
    CheckpointRetention,
    LocalCheckpointRuntime,
    LocalCheckpointStore,
)
from yantra.runtime.engine import _remaining_budget  # pyright: ignore[reportPrivateUsage]
from yantra.runtime.recovery import BudgetEnvelope
from yantra.storage.artifact_bytes import ArtifactByteReader
from yantra.storage.artifact_metadata import ArtifactTombstoneReason
from yantra.storage.artifact_read import ArtifactAccessTerms, ArtifactAuthoritySample
from yantra.storage.sqlite import SQLiteStorage
from yantra.storage.transitions import TransitionRequest
from yantra.tools import ToolRegistry

NOW = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
EPOCH = ConfigEpoch(
    version=1,
    schema_version=1,
    preference_digest="a" * 32,
    policy_version=1,
    grant_version=1,
    resource_ceiling_version=1,
)


def _principal(*, owner: UUID | None = None) -> Principal:
    owner_id = owner or uuid4()
    return Principal(
        owner_id=owner_id,
        tenant_id=owner_id,
        instance_id=uuid4(),
        channel="test",
        policy_ref="test:none",
        trust_level=TrustLevel.STANDARD,
    )


def _access() -> ArtifactAccessTerms:
    return ArtifactAccessTerms(
        purpose=CHECKPOINT_PURPOSE,
        destination=CHECKPOINT_DESTINATION,
        surface=DisclosureSurface.LOCAL,
        snapshot=EPOCH,
    )


def _retention(*, task_id: UUID | None = None) -> CheckpointRetention:
    return CheckpointRetention(
        task_id=task_id or uuid4(),
        definition_id="definition:local",
        definition_digest="b" * 64,
        policy_ref="policy:local",
        policy_digest="c" * 64,
        authority_epoch=1,
    )


class _FixedClock:
    """Host-owned trusted clock for artifact writes."""

    def now(self) -> datetime:
        return NOW


class _FixedSampler:
    """Trusted sampler reporting the pinned epoch and a fixed instant."""

    def __init__(self, *, epoch: ConfigEpoch = EPOCH, now: datetime = NOW) -> None:
        self._epoch = epoch
        self._now = now
        self.calls = 0

    def sample(self, *, dependency_ids: tuple[str, ...]) -> ArtifactAuthoritySample:
        assert dependency_ids == ()
        self.calls += 1
        return ArtifactAuthoritySample(
            current=self._epoch,
            current_provider_policy_version=1,
            now=self._now,
            dependencies=(),
        )


class _ScriptedProvider:
    provider_id = "test"
    capabilities = ProviderCapabilities(tool_calling=False, token_usage=True, cancellation=True)

    def __init__(self) -> None:
        self.calls: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls.append(request)
        return ModelResponse(
            request_id=request.request_id,
            provider_id="test",
            model_id=request.model_id,
            message=Message(
                role=MessageRole.ASSISTANT,
                content=(TextContent(text="done"),),
            ),
            finish_reason=FinishReason.STOP,
            usage=TokenUsage(input_tokens=1, output_tokens=1, total_tokens=2),
        )


def _config(*, run_id: UUID | None = None, session_id: UUID | None = None) -> AgentRunConfig:
    return AgentRunConfig(
        model="test/model",
        messages=(Message(role=MessageRole.USER, content=(TextContent(text="hello"),)),),
        timeout_seconds=30.0,
        run_id=run_id or uuid4(),
        session_id=session_id or uuid4(),
    )


def _engine(
    *,
    principal: Principal,
    checkpoint_runtime: LocalCheckpointRuntime | None = None,
) -> AgentExecutionEngine:
    providers = ProviderRegistry()
    providers.register(_ScriptedProvider(), is_local=True)
    return AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        principal=principal,
        checkpoint_runtime=checkpoint_runtime,
    )


def _engine_and_provider(
    *,
    principal: Principal,
    checkpoint_runtime: LocalCheckpointRuntime | None = None,
) -> tuple[AgentExecutionEngine, _ScriptedProvider]:
    """Compose an engine and expose its scripted provider for call assertions."""
    provider = _ScriptedProvider()
    providers = ProviderRegistry()
    providers.register(provider, is_local=True)
    engine = AgentExecutionEngine(
        ModelGateway(providers),
        ToolRegistry(),
        principal=principal,
        checkpoint_runtime=checkpoint_runtime,
    )
    return engine, provider


def _private_root(tmp_path: Path, name: str = "artifact-root") -> Path:
    root = tmp_path / name
    root.mkdir(mode=0o700, exist_ok=True)
    os.chmod(root, 0o700)
    return root


class _Opened:
    """One composed local host plus its opt-in checkpoint runtime."""

    def __init__(
        self,
        *,
        host: LocalHost,
        storage: SQLiteStorage,
        runtime: LocalCheckpointRuntime,
        root: Path,
        database_path: Path,
    ) -> None:
        self.host = host
        self.storage = storage
        self.runtime = runtime
        self.root = root
        self.database_path = database_path


@asynccontextmanager
async def _opened(
    tmp_path: Path,
    *,
    principal: Principal | None = None,
    database_name: str = "local.db",
    root_name: str = "artifact-root",
    retention: CheckpointRetention | None = None,
) -> AsyncGenerator[_Opened]:
    """Open one real SQLite host with a protected artifact checkpoint store."""
    who = principal or _principal()
    root = _private_root(tmp_path, root_name)
    database_path = tmp_path / database_name
    storage = await SQLiteStorage.open(
        database_path,
        principal=who,
        artifact_root=root,
        artifact_clock=_FixedClock(),
    )
    host = LocalHost(
        principal=who,
        mode=LocalPersistenceMode.SQLITE,
        storage=storage,
        capabilities=await storage.capabilities(),
        database_path=database_path,
        release=storage.close,
    )
    reader = ArtifactByteReader.open(root)
    store = LocalCheckpointStore(
        storage.artifacts,
        reader=reader,
        sampler=_FixedSampler(),
        access=_access(),
        lease_lifetime=timedelta(minutes=5),
    )
    runtime = LocalCheckpointRuntime(
        principal=who,
        storage=storage,
        store=store,
        retention=retention or _retention(),
    )
    try:
        yield _Opened(
            host=host,
            storage=storage,
            runtime=runtime,
            root=root,
            database_path=database_path,
        )
    finally:
        await store.aclose()
        await host.close()


def _query(database_path: Path, statement: str) -> list[tuple[Any, ...]]:
    connection = sqlite3.connect(database_path, timeout=5.0)
    try:
        return list(connection.execute(statement).fetchall())
    finally:
        connection.close()


def _started_request(
    principal: Principal,
    *,
    sequence: int = 1,
    run_id: UUID | None = None,
    session_id: UUID | None = None,
) -> TransitionRequest:
    """Build one ordinary RUNNING -> WAITING_FOR_MODEL boundary request."""
    target_run = run_id or uuid4()
    target_session = session_id or uuid4()
    return TransitionRequest.for_principal(
        principal,
        session_id=target_session,
        run_id=target_run,
        current_state=RunState.RUNNING,
        next_state=RunState.WAITING_FOR_MODEL,
        expected_version=1,
        next_version=2,
        expected_event_sequence=sequence,
        event=RunTransitionEvent(
            session_id=target_session,
            run_id=target_run,
            sequence=sequence,
            activity="model_waiting",
            state=RunState.WAITING_FOR_MODEL,
        ),
        idempotency_key=f"run-transition:{target_run}:{sequence}",
    )


async def test_settled_boundary_checkpoint_reloads_after_reopen(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        config = _config()
        result = await _engine(
            principal=principal, checkpoint_runtime=opened.runtime
        ).run_with_host(opened.host, config)

        assert result.state is RunState.COMPLETED
        rows = _query(
            opened.database_path,
            "SELECT checkpoint_id, run_id, state_version, event_cursor, digest, state_ref "
            "FROM checkpoints",
        )
        assert len(rows) == 1
        checkpoint_id, run_id, state_version, event_cursor, digest, state_ref = rows[0]
        # The checkpoint rides the committed RUNNING -> WAITING_FOR_MODEL edge.
        assert run_id == str(config.run_id)
        assert state_version == 3
        assert event_cursor == 3
        assert state_ref == f"artifact:{UUID(state_ref.split(':', 1)[1])}"
        committed = await opened.storage.get_checkpoint(config.session_id, UUID(checkpoint_id))
        assert committed.state_version == 3
        assert committed.event_cursor == 3
        # The retained document never carries prompt or completion text.
        artifact_id = UUID(state_ref.split(":", 1)[1])
        record = await opened.storage.artifacts.get_artifact(artifact_id)
        payload = (opened.root / "artifacts" / record.digest[:2] / record.digest).read_bytes()
        assert b"hello" not in payload
        assert b"done" not in payload
        assert b"yantra.safe-checkpoint.v1" in payload

    reopened_principal = principal
    async with _opened(
        tmp_path, principal=reopened_principal, retention=opened.runtime.retention
    ) as reopened:
        retained = await reopened.runtime.reload(
            session_id=config.session_id,
            run_id=config.run_id,
            checkpoint_id=UUID(checkpoint_id),
            expected_state=RunState.WAITING_FOR_MODEL,
        )

        assert retained.owner_id == principal.owner_id
        assert retained.tenant_id == principal.tenant_id
        assert retained.session_id == config.session_id
        assert retained.run_id == config.run_id
        assert retained.checkpoint_id == UUID(checkpoint_id)
        assert retained.state is RunState.WAITING_FOR_MODEL
        assert retained.state_version == state_version
        assert retained.event_cursor == event_cursor
        assert retained.state_ref == state_ref
        assert retained.metadata_digest == digest
        assert retained.task_id == reopened.runtime.retention.task_id
        assert retained.definition_id == reopened.runtime.retention.definition_id
        assert retained.definition_digest == reopened.runtime.retention.definition_digest
        assert retained.policy_ref == reopened.runtime.retention.policy_ref
        assert retained.policy_digest == reopened.runtime.retention.policy_digest
        assert retained.authority_epoch == reopened.runtime.retention.authority_epoch
        # The run enforced no token or cost budget, so none is retained.
        assert retained.remaining_budget.tokens is None
        assert retained.remaining_budget.cost_usd is None


async def test_absent_opt_in_writes_no_checkpoint_or_artifact(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        config = _config()
        result = await _engine(principal=principal).run_with_host(opened.host, config)

        assert result.state is RunState.COMPLETED
        assert _query(opened.database_path, "SELECT count(*) FROM checkpoints") == [(0,)]
        assert _query(opened.database_path, "SELECT count(*) FROM artifact_metadata") == [(0,)]


async def test_in_flight_attempt_is_refused_before_any_write(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        request = _started_request(principal)

        with pytest.raises(CheckpointUnsafeBoundaryError):
            await opened.runtime.attach(
                request,
                observation=CheckpointBoundaryObservation(
                    pending_external_attempts=1,
                    model_stream_open=False,
                ),
            )

        assert _query(opened.database_path, "SELECT count(*) FROM artifact_metadata") == [(0,)]


async def test_open_model_stream_is_refused_before_any_write(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        request = _started_request(principal)

        with pytest.raises(CheckpointUnsafeBoundaryError):
            await opened.runtime.attach(
                request,
                observation=CheckpointBoundaryObservation(
                    pending_external_attempts=0,
                    model_stream_open=True,
                ),
            )

        assert _query(opened.database_path, "SELECT count(*) FROM artifact_metadata") == [(0,)]


async def test_foreign_principal_cannot_reload_a_committed_checkpoint(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        config = _config()
        await _engine(principal=principal, checkpoint_runtime=opened.runtime).run_with_host(
            opened.host, config
        )
        checkpoint_id = UUID(
            _query(opened.database_path, "SELECT checkpoint_id FROM checkpoints")[0][0]
        )

    async with _opened(tmp_path, principal=_principal()) as foreign:
        with pytest.raises(RecordNotFoundError):
            await foreign.runtime.reload(
                session_id=config.session_id,
                run_id=config.run_id,
                checkpoint_id=checkpoint_id,
                expected_state=RunState.WAITING_FOR_MODEL,
            )


async def test_tombstoned_artifact_cannot_be_used_as_evidence(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        config = _config()
        await _engine(principal=principal, checkpoint_runtime=opened.runtime).run_with_host(
            opened.host, config
        )
        checkpoint_id = UUID(
            _query(opened.database_path, "SELECT checkpoint_id FROM checkpoints")[0][0]
        )
        artifact_id = UUID(
            _query(
                opened.database_path,
                "SELECT state_ref FROM checkpoints",
            )[0][0].split(":", 1)[1]
        )
        await opened.storage.artifacts.tombstone(
            artifact_id=artifact_id,
            expected_version=1,
            reason=ArtifactTombstoneReason.USER_DELETED,
        )

        with pytest.raises(CheckpointEvidenceError):
            await opened.runtime.reload(
                session_id=config.session_id,
                run_id=config.run_id,
                checkpoint_id=checkpoint_id,
                expected_state=RunState.WAITING_FOR_MODEL,
            )


async def test_corrupted_metadata_bytes_cannot_be_used_as_evidence(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        config = _config()
        await _engine(principal=principal, checkpoint_runtime=opened.runtime).run_with_host(
            opened.host, config
        )
        checkpoint_id = UUID(
            _query(opened.database_path, "SELECT checkpoint_id FROM checkpoints")[0][0]
        )
        artifact_id = UUID(
            _query(opened.database_path, "SELECT state_ref FROM checkpoints")[0][0].split(":", 1)[1]
        )
        record = await opened.storage.artifacts.get_artifact(artifact_id)
        blob = opened.root / "artifacts" / record.digest[:2] / record.digest
        assert blob.exists()
        blob.write_bytes(b"corrupted checkpoint metadata")

        with pytest.raises(CheckpointEvidenceError):
            await opened.runtime.reload(
                session_id=config.session_id,
                run_id=config.run_id,
                checkpoint_id=checkpoint_id,
                expected_state=RunState.WAITING_FOR_MODEL,
            )


async def test_a_mismatched_boundary_expectation_is_refused(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        config = _config()
        await _engine(principal=principal, checkpoint_runtime=opened.runtime).run_with_host(
            opened.host, config
        )
        checkpoint_id = UUID(
            _query(opened.database_path, "SELECT checkpoint_id FROM checkpoints")[0][0]
        )

        with pytest.raises(CheckpointBoundaryMismatchError):
            await opened.runtime.reload(
                session_id=config.session_id,
                run_id=config.run_id,
                checkpoint_id=checkpoint_id,
                expected_state=RunState.RUNNING,
            )


async def test_reload_writes_nothing_and_grants_no_authority(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:
        config = _config()
        await _engine(principal=principal, checkpoint_runtime=opened.runtime).run_with_host(
            opened.host, config
        )
        checkpoint_id = UUID(
            _query(opened.database_path, "SELECT checkpoint_id FROM checkpoints")[0][0]
        )
        before = _query(
            opened.database_path,
            "SELECT (SELECT count(*) FROM checkpoints), (SELECT count(*) FROM artifact_metadata), "
            "(SELECT count(*) FROM transition_receipts)",
        )

        retained = await opened.runtime.reload(
            session_id=config.session_id,
            run_id=config.run_id,
            checkpoint_id=checkpoint_id,
            expected_state=RunState.WAITING_FOR_MODEL,
        )

        after = _query(
            opened.database_path,
            "SELECT (SELECT count(*) FROM checkpoints), (SELECT count(*) FROM artifact_metadata), "
            "(SELECT count(*) FROM transition_receipts)",
        )
        assert before == after
        # The loaded metadata carries no execution authority and no run state.
        assert isinstance(retained.remaining_budget, BudgetEnvelope)
        assert retained.observations == ()
        assert retained.required_evidence == ()
        assert retained.approvals == ()


async def test_store_rejects_terms_for_another_purpose(tmp_path: Path) -> None:
    principal = _principal()
    root = _private_root(tmp_path)
    storage = await SQLiteStorage.open(
        tmp_path / "local.db",
        principal=principal,
        artifact_root=root,
        artifact_clock=_FixedClock(),
    )
    reader = ArtifactByteReader.open(root)
    try:
        with pytest.raises(Exception, match="purpose"):
            LocalCheckpointStore(
                storage.artifacts,
                reader=reader,
                sampler=_FixedSampler(),
                access=ArtifactAccessTerms(
                    purpose="artifact.store",
                    destination=CHECKPOINT_DESTINATION,
                    surface=DisclosureSurface.LOCAL,
                    snapshot=EPOCH,
                ),
            )
    finally:
        reader.close()
        await storage.close()


async def test_runtime_bound_to_a_different_host_store_is_refused(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(
        tmp_path, principal=principal, database_name="host-a.db", root_name="root-a"
    ) as host_a:
        async with _opened(
            tmp_path, principal=principal, database_name="host-b.db", root_name="root-b"
        ) as host_b:
            # Same principal, distinct stores: B's runtime may not drive A's run.
            engine, provider = _engine_and_provider(
                principal=principal, checkpoint_runtime=host_b.runtime
            )
            config = _config()

            with pytest.raises(ConfigurationError, match="storage view"):
                await engine.run_with_host(host_a.host, config)

            # Refused before any model call or checkpoint/artifact write.
            assert provider.calls == []
            assert _query(host_a.database_path, "SELECT count(*) FROM checkpoints") == [(0,)]
            assert _query(host_b.database_path, "SELECT count(*) FROM checkpoints") == [(0,)]
            assert _query(host_a.database_path, "SELECT count(*) FROM artifact_metadata") == [(0,)]
            assert _query(host_b.database_path, "SELECT count(*) FROM artifact_metadata") == [(0,)]


async def test_opted_in_publication_failure_fails_closed(tmp_path: Path) -> None:
    principal = _principal()
    async with _opened(tmp_path, principal=principal) as opened:

        async def _fail(retained: object, *, artifact_id: UUID) -> str:
            raise StorageError("injected checkpoint publication failure")

        opened.runtime.store.publish_metadata = _fail  # type: ignore[method-assign]
        engine, provider = _engine_and_provider(
            principal=principal, checkpoint_runtime=opened.runtime
        )
        config = _config()

        with pytest.raises(StorageError):
            await engine.run_with_host(opened.host, config)

        # The opted-in boundary committed nothing: no model call, no checkpoint
        # row, no artifact and no ordinary state advance to waiting_for_model.
        assert provider.calls == []
        assert _query(opened.database_path, "SELECT count(*) FROM checkpoints") == [(0,)]
        assert _query(opened.database_path, "SELECT count(*) FROM artifact_metadata") == [(0,)]
        states = _query(
            opened.database_path,
            f"SELECT state, state_version FROM run_state WHERE run_id = '{config.run_id}'",
        )
        assert states == [("running", 2)]


def test_unknown_usage_cannot_claim_remaining_tokens() -> None:
    messages = (Message(role=MessageRole.USER, content=(TextContent(text="hello"),)),)
    budgeted = AgentRunConfig(
        model="test/model",
        messages=messages,
        timeout_seconds=30.0,
        token_budget=100,
        run_id=uuid4(),
        session_id=uuid4(),
    )

    # Missing/incomplete usage cannot be treated as zero spent: the unmeasured
    # allowance is not claimed as remaining.
    unknown = _remaining_budget(budgeted, None, None, True, usage_complete=False)
    assert unknown.tokens is None
    assert unknown.cost_usd is None

    # A fully measured usage still yields a positive measured remainder.
    measured = _remaining_budget(
        budgeted,
        TokenUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        None,
        True,
        usage_complete=True,
    )
    assert measured.tokens == 85

    # At the very first settled boundary nothing has been spent yet.
    fresh = _remaining_budget(budgeted, None, None, True, usage_complete=True)
    assert fresh.tokens == 100
