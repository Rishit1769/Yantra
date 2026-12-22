"""Shared coordination-store parity across memory and PostgreSQL authorities.

The same LeaseStore scenarios run against:

* :class:`InMemoryLeaseStore` always; and
* :class:`PostgresLeaseStore` only when the live fixture environment is present
  (``YANTRA_FIXTURE_POSTGRES_URL`` pointing at a disposable migrated database,
  with the built persistence service and a TLS certificate generated for the
  loopback listener). ``YANTRA_REQUIRE_LIVE_PG=1`` turns a missing fixture URL
  into a failure so a required run cannot silently pass.

Scenarios: stale fence after reassignment, split-lease concurrent claim with
one winner, duplicate claim rejection, expiry and cleanup, and an in-flight
effect becoming unknown and blocking reassignment until reconciliation.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import ssl
import subprocess
import tempfile
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest

from yantra.distributed.models import (
    EffectState,
    LeaseState,
    ReconcileResolution,
    TaskDefinition,
    TaskStatus,
)
from yantra.distributed.postgres_store import PostgresLeaseStore
from yantra.distributed.store import Code, InMemoryLeaseStore, LeaseStore
from yantra.runtime.admission import ResourceVector

LIVE_URL_ENV = "YANTRA_FIXTURE_POSTGRES_URL"
LIVE_REQUIRED_ENV = "YANTRA_REQUIRE_LIVE_PG"
ADAPTERS = ("memory", "prisma-postgres")


def _repository_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _service_directory() -> Path:
    return _repository_root() / "infra" / "persistence-service"


def _live_fixture_script() -> Path:
    return _service_directory() / "tests" / "fixtures" / "live-transition-server.mjs"


def _require_live_fixture() -> None:
    if os.environ.get(LIVE_URL_ENV, "").strip():
        return
    message = (
        f"{LIVE_URL_ENV} must point at a disposable, migrated PostgreSQL to run the live "
        "PostgresLeaseStore arm; set YANTRA_REQUIRE_LIVE_PG=1 to make its absence an error"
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


@dataclass(frozen=True)
class _LiveIdentity:
    owner_id: UUID
    tenant_id: UUID
    token: str


@asynccontextmanager
async def _live_service() -> AsyncGenerator[tuple[str, str, _LiveIdentity]]:
    url = os.environ[LIVE_URL_ENV]
    service_directory = _service_directory()
    script = _live_fixture_script()
    if not (service_directory / "dist" / "src" / "index.js").is_file():
        raise RuntimeError(
            "infra/persistence-service is not built; run `npm run check` there before "
            "the live PostgreSQL coordination arm"
        )
    node = shutil.which("node")
    if node is None:
        raise RuntimeError("node is required to run the live Prisma fixture")
    if not script.is_file():
        raise RuntimeError(f"live fixture script is missing: {script}")

    directory = Path(tempfile.mkdtemp(prefix="yantra-live-coordination-"))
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
        primary = descriptor.get("primary")
        origin = descriptor.get("origin")
        if not isinstance(origin, str) or not isinstance(primary, dict):
            raise RuntimeError("live fixture descriptor is missing origin or primary identity")
        fields = cast("dict[str, object]", primary)
        identity = _LiveIdentity(
            owner_id=UUID(str(fields["ownerId"])),
            tenant_id=UUID(str(fields["tenantId"])),
            token=str(fields["token"]),
        )
        yield origin, str(cert), identity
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


@dataclass(frozen=True)
class _Case:
    adapter: str
    store: LeaseStore
    owner_id: UUID


@pytest.fixture
def adapter(request: pytest.FixtureRequest) -> str:
    name = cast("str", request.param)
    if name == "prisma-postgres":
        _require_live_fixture()
    return name


@asynccontextmanager
async def _open_case(adapter: str) -> AsyncGenerator[_Case]:
    if adapter == "memory":
        yield _Case(adapter="memory", store=InMemoryLeaseStore(), owner_id=uuid4())
        return
    async with _live_service() as (origin, cert, identity):
        transport = httpx.AsyncHTTPTransport(verify=ssl.create_default_context(cafile=cert))
        store = PostgresLeaseStore(
            origin,
            owner_id=identity.owner_id,
            tenant_id=identity.tenant_id,
            token_supplier=lambda: identity.token,
            transport=transport,
        )
        try:
            yield _Case(adapter="prisma-postgres", store=store, owner_id=identity.owner_id)
        finally:
            await store.aclose()


_ADAPTER_MARK = pytest.mark.parametrize("adapter", ADAPTERS, indirect=True)


def _definition(owner_id: UUID) -> TaskDefinition:
    return TaskDefinition(
        owner_id=owner_id,
        run_id=uuid4(),
        task_id=uuid4(),
        definition_digest="sha256:" + "0" * 64,
        allowed_tools=frozenset({"search"}),
        resource_reservation=ResourceVector(worker_slots=1, cpu_millicores=500),
        deadline=1000.0,
        policy_epoch=3,
    )


@_ADAPTER_MARK
async def test_stale_fence_after_reassignment_is_rejected(adapter: str) -> None:
    async with _open_case(adapter) as case:
        store = case.store
        task = _definition(case.owner_id)
        await store.register_task(task, now=10.0)

        w1, w2 = uuid4(), uuid4()
        lease1 = uuid4()
        first = await store.claim(
            task.task_id, worker_id=w1, lease_id=lease1, now=10.0, lease_ttl=10.0
        )
        assert first.code is Code.OK
        assert first.lease is not None
        assert first.lease.fence == 1

        expired = await store.expire(now=25.0)
        assert any(view.lease_id == lease1 for view in expired.expired_leases)

        lease2 = uuid4()
        second = await store.claim(
            task.task_id, worker_id=w2, lease_id=lease2, now=25.0, lease_ttl=10.0
        )
        assert second.code is Code.OK
        assert second.lease is not None
        assert second.lease.fence == 2

        stale_renew = await store.renew(
            task.task_id, lease_id=lease1, fence=1, now=25.0, lease_ttl=10.0
        )
        assert stale_renew.code is Code.STALE_FENCE
        stale_effect = await store.authorize_effect(
            task.task_id,
            lease_id=lease1,
            fence=1,
            effect_id=uuid4(),
            now=25.0,
        )
        assert stale_effect.code is Code.STALE_FENCE
        stale_settle = await store.settle(
            task.task_id,
            lease_id=lease1,
            fence=1,
            result_digest="stale-result",
            now=25.0,
        )
        assert stale_settle.code is Code.STALE_FENCE

        settled = await store.settle(
            task.task_id,
            lease_id=lease2,
            fence=2,
            result_digest="winner-result",
            now=25.0,
        )
        assert settled.code is Code.OK
        assert settled.task is not None
        assert settled.task.status is TaskStatus.COMPLETED
        assert settled.task.result_digest == "winner-result"
        assert settled.task.fence == 2


@_ADAPTER_MARK
async def test_split_lease_concurrent_claims_have_one_winner(adapter: str) -> None:
    async with _open_case(adapter) as case:
        store = case.store
        task = _definition(case.owner_id)
        await store.register_task(task, now=10.0)

        results = await asyncio.gather(
            store.claim(
                task.task_id,
                worker_id=uuid4(),
                lease_id=uuid4(),
                now=10.0,
                lease_ttl=10.0,
            ),
            store.claim(
                task.task_id,
                worker_id=uuid4(),
                lease_id=uuid4(),
                now=10.0,
                lease_ttl=10.0,
            ),
        )
        codes = sorted(result.code.value for result in results)
        assert codes == ["duplicate_claim", "ok"]
        winners = [result for result in results if result.code is Code.OK]
        assert len(winners) == 1
        assert winners[0].lease is not None
        assert winners[0].lease.fence == 1


@_ADAPTER_MARK
async def test_duplicate_claim_is_rejected_while_lease_is_live(adapter: str) -> None:
    async with _open_case(adapter) as case:
        store = case.store
        task = _definition(case.owner_id)
        await store.register_task(task, now=10.0)

        first = await store.claim(
            task.task_id, worker_id=uuid4(), lease_id=uuid4(), now=10.0, lease_ttl=30.0
        )
        assert first.code is Code.OK
        duplicate = await store.claim(
            task.task_id, worker_id=uuid4(), lease_id=uuid4(), now=20.0, lease_ttl=30.0
        )
        assert duplicate.code is Code.DUPLICATE_CLAIM
        assert duplicate.task is not None
        assert duplicate.task.fence == 1


@_ADAPTER_MARK
async def test_expiry_reports_lease_and_releases_task(adapter: str) -> None:
    async with _open_case(adapter) as case:
        store = case.store
        task = _definition(case.owner_id)
        await store.register_task(task, now=10.0)
        lease_id = uuid4()
        claimed = await store.claim(
            task.task_id, worker_id=uuid4(), lease_id=lease_id, now=10.0, lease_ttl=10.0
        )
        assert claimed.code is Code.OK

        early = await store.expire(now=15.0)
        assert not any(view.lease_id == lease_id for view in early.expired_leases)

        late = await store.expire(now=20.0)
        expired_view = next(view for view in late.expired_leases if view.lease_id == lease_id)
        assert expired_view.state is LeaseState.EXPIRED
        updated_task = next(item for item in late.tasks if item.task_id == task.task_id)
        assert updated_task.status is TaskStatus.PENDING

        renewed = await store.renew(
            task.task_id, lease_id=lease_id, fence=1, now=20.0, lease_ttl=10.0
        )
        assert renewed.code is Code.LEASE_EXPIRED


@_ADAPTER_MARK
async def test_unknown_effect_blocks_reassignment_until_reconciled(adapter: str) -> None:
    async with _open_case(adapter) as case:
        store = case.store
        task = _definition(case.owner_id)
        await store.register_task(task, now=10.0)
        lease1 = uuid4()
        claimed = await store.claim(
            task.task_id, worker_id=uuid4(), lease_id=lease1, now=10.0, lease_ttl=10.0
        )
        assert claimed.code is Code.OK
        effect_id = uuid4()
        authorized = await store.authorize_effect(
            task.task_id,
            lease_id=lease1,
            fence=1,
            effect_id=effect_id,
            now=11.0,
        )
        assert authorized.code is Code.OK
        assert authorized.effect is not None
        assert authorized.effect.state is EffectState.IN_FLIGHT

        expired = await store.expire(now=25.0)
        assert any(effect.effect_id == effect_id for effect in expired.unknown_effects)
        task_after = await store.get_task(task.task_id)
        assert task_after is not None
        assert task_after.status is TaskStatus.RECONCILIATION_REQUIRED
        effects = await store.list_effects(task.task_id)
        assert effects[0].state is EffectState.OUTCOME_UNKNOWN

        blocked = await store.claim(
            task.task_id, worker_id=uuid4(), lease_id=uuid4(), now=25.0, lease_ttl=10.0
        )
        assert blocked.code is Code.BLOCKED_UNKNOWN_EFFECT

        stale_outcome = await store.record_effect_outcome(
            task.task_id,
            lease_id=lease1,
            fence=1,
            effect_id=effect_id,
            outcome="succeeded",
            now=25.0,
        )
        assert stale_outcome.code is Code.LEASE_EXPIRED

        reconciled = await store.reconcile_effect(
            task.task_id,
            effect_id=effect_id,
            resolution=ReconcileResolution.SUCCEEDED,
            now=26.0,
        )
        assert reconciled.code is Code.OK
        assert reconciled.task is not None
        assert reconciled.task.status is TaskStatus.PENDING

        reassigned = await store.claim(
            task.task_id, worker_id=uuid4(), lease_id=uuid4(), now=26.0, lease_ttl=10.0
        )
        assert reassigned.code is Code.OK
        assert reassigned.lease is not None
        assert reassigned.lease.fence == 2
