"""PostgreSQL-authoritative :class:`LeaseStore` over the persistence service.

The optional TypeScript/Prisma service owns PostgreSQL; this async adapter
implements the same CAS-oriented :class:`~yantra.distributed.store.LeaseStore`
protocol as :class:`~yantra.distributed.store.InMemoryLeaseStore` over its
authenticated v1 wire API (``infra/persistence-service/contracts``). Every
mutation is a single service transaction conditional on
``(task_id, fence, lease_id)`` and returns a typed result ``Code``; stale
fences, expired leases and duplicate claims are results rather than transport
conflicts.

Transport follows the existing Python persistence client conventions:

* HTTPS is required, TLS verification stays on, ambient proxy configuration is
  ignored and redirects are not followed.
* The workload bearer token is obtained per request from an injected supplier
  and only ever placed in the ``Authorization`` header.
* Request and response bodies and waits are bounded and response shape and
  schema version are validated strictly.

No PostgreSQL driver or database credential is used by the runtime; only the
authenticated service origin and workload token supply are needed.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
from collections.abc import Mapping
from enum import StrEnum
from typing import Any, Final, Literal, Self, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from pydantic.alias_generators import to_camel

from yantra.distributed.errors import DuplicateTaskError
from yantra.distributed.models import (
    ArtifactRef,
    EffectRecord,
    EffectState,
    LeaseState,
    LeaseView,
    ReconcileResolution,
    TaskDefinition,
    TaskRecord,
    TaskStatus,
)
from yantra.distributed.store import (
    CancelResult,
    ClaimResult,
    Code,
    EffectResult,
    ExpireResult,
    LeaseResult,
    ReconcileResult,
    SettleResult,
)
from yantra.runtime.admission import ResourceVector
from yantra.storage.postgres_client import (
    MAX_BEARER_TOKEN_LENGTH,
    PostgresAuthorizationError,
    PostgresConflictError,
    PostgresProtocolError,
    PostgresRequestError,
    PostgresTimeoutError,
    PostgresTransportError,
    PostgresUnavailableError,
    TokenSupplier,
)

WIRE_SCHEMA_VERSION: Final = "1"
API_VERSION: Final = "1"
DEFAULT_TIMEOUT_SECONDS: Final = 30.0
MAX_TIMEOUT_SECONDS: Final = 300.0
MAX_REQUEST_BYTES: Final = 1_048_576
MAX_RESPONSE_BYTES: Final = 1_048_576
_VISIBLE_ASCII_TOKEN = re.compile(r"[\x21-\x7e]+")


class _WireModel(BaseModel):
    """Strict camelCase wire model; unknown fields are rejected."""

    model_config = ConfigDict(
        alias_generator=to_camel,
        populate_by_name=True,
        extra="forbid",
        frozen=True,
    )


class _ResourceVector(_WireModel):
    execution: int = Field(default=0, ge=0)
    memory_bytes: int = Field(default=0, ge=0)
    cpu_millicores: int = Field(default=0, ge=0)
    disk_bytes: int = Field(default=0, ge=0)
    provider_requests: int = Field(default=0, ge=0)
    worker_slots: int = Field(default=0, ge=0)

    def to_model(self) -> ResourceVector:
        return ResourceVector(
            execution=self.execution,
            memory_bytes=self.memory_bytes,
            cpu_millicores=self.cpu_millicores,
            disk_bytes=self.disk_bytes,
            provider_requests=self.provider_requests,
            worker_slots=self.worker_slots,
        )

    @classmethod
    def from_model(cls, vector: ResourceVector) -> dict[str, int]:
        return {
            "execution": vector.execution,
            "memoryBytes": vector.memory_bytes,
            "cpuMillicores": vector.cpu_millicores,
            "diskBytes": vector.disk_bytes,
            "providerRequests": vector.provider_requests,
            "workerSlots": vector.worker_slots,
        }


class _ArtifactRef(_WireModel):
    artifact_id: str
    uri: str
    sha256: str
    expires_at: float
    scope: str
    lineage: tuple[str, ...] = ()

    def to_model(self) -> ArtifactRef:
        return ArtifactRef(
            artifact_id=self.artifact_id,
            uri=self.uri,
            sha256=self.sha256,
            expires_at=self.expires_at,
            scope=self.scope,
            lineage=self.lineage,
        )


class _TaskDefinition(_WireModel):
    owner_id: UUID
    run_id: UUID
    task_id: UUID
    definition_digest: str
    allowed_tools: tuple[str, ...] = ()
    resource_reservation: _ResourceVector
    deadline: float
    policy_epoch: int = Field(default=0, ge=0)
    artifact_refs: tuple[_ArtifactRef, ...] = ()
    required_capabilities: tuple[str, ...] = ()

    def to_model(self) -> TaskDefinition:
        return TaskDefinition(
            owner_id=self.owner_id,
            run_id=self.run_id,
            task_id=self.task_id,
            definition_digest=self.definition_digest,
            allowed_tools=frozenset(self.allowed_tools),
            resource_reservation=self.resource_reservation.to_model(),
            deadline=self.deadline,
            policy_epoch=self.policy_epoch,
            artifact_refs=tuple(ref.to_model() for ref in self.artifact_refs),
            required_capabilities=frozenset(self.required_capabilities),
        )

    @classmethod
    def from_model(cls, definition: TaskDefinition) -> dict[str, object]:
        return {
            "ownerId": str(definition.owner_id),
            "runId": str(definition.run_id),
            "taskId": str(definition.task_id),
            "definitionDigest": definition.definition_digest,
            "allowedTools": sorted(definition.allowed_tools),
            "resourceReservation": _ResourceVector.from_model(definition.resource_reservation),
            "deadline": definition.deadline,
            "policyEpoch": definition.policy_epoch,
            "artifactRefs": [
                {
                    "artifactId": ref.artifact_id,
                    "uri": ref.uri,
                    "sha256": ref.sha256,
                    "expiresAt": ref.expires_at,
                    "scope": ref.scope,
                    "lineage": list(ref.lineage),
                }
                for ref in definition.artifact_refs
            ],
            "requiredCapabilities": sorted(definition.required_capabilities),
        }


class _LeaseView(_WireModel):
    lease_id: UUID
    task_id: UUID
    worker_id: UUID
    fence: int = Field(ge=1)
    state: LeaseState
    claimed_at: float
    expires_at: float

    def to_model(self) -> LeaseView:
        return LeaseView(
            lease_id=self.lease_id,
            task_id=self.task_id,
            worker_id=self.worker_id,
            fence=self.fence,
            state=self.state,
            claimed_at=self.claimed_at,
            expires_at=self.expires_at,
        )


class _EffectRecord(_WireModel):
    effect_id: UUID
    task_id: UUID
    lease_id: UUID
    fence: int = Field(ge=1)
    state: EffectState
    authorized_at: float
    resolved_at: float | None = None

    def to_model(self) -> EffectRecord:
        return EffectRecord(
            effect_id=self.effect_id,
            task_id=self.task_id,
            lease_id=self.lease_id,
            fence=self.fence,
            state=self.state,
            authorized_at=self.authorized_at,
            resolved_at=self.resolved_at,
        )


class _TaskRecord(_WireModel):
    task_id: UUID
    definition: _TaskDefinition
    fence: int = Field(ge=0)
    status: TaskStatus
    lease: _LeaseView | None = None
    result_digest: str | None = None
    created_at: float
    updated_at: float

    def to_model(self) -> TaskRecord:
        return TaskRecord(
            task_id=self.task_id,
            definition=self.definition.to_model(),
            fence=self.fence,
            status=self.status,
            lease=None if self.lease is None else self.lease.to_model(),
            result_digest=self.result_digest,
            created_at=self.created_at,
            updated_at=self.updated_at,
        )


class _Versioned(_WireModel):
    schema_version: str

    @field_validator("schema_version")
    @classmethod
    def _version_is_supported(cls, value: str) -> str:
        if value != WIRE_SCHEMA_VERSION:
            raise ValueError("unsupported coordination wire schema version")
        return value


class _TaskEnvelope(_Versioned):
    task: _TaskRecord | None = None


class _EffectsEnvelope(_Versioned):
    effects: tuple[_EffectRecord, ...] = ()


class _LeaseOutcome(_WireModel):
    code: Code
    task: _TaskRecord | None = None
    lease: _LeaseView | None = None


class _EffectOutcome(_WireModel):
    code: Code
    task: _TaskRecord | None = None
    effect: _EffectRecord | None = None


class _SettleOutcome(_WireModel):
    code: Code
    task: _TaskRecord | None = None
    unknown_effects: tuple[_EffectRecord, ...] = ()


class _CancelOutcome(_WireModel):
    code: Code
    task: _TaskRecord | None = None
    cancelled_lease: _LeaseView | None = None


class _ExpireOutcome(_WireModel):
    expired_leases: tuple[_LeaseView, ...] = ()
    unknown_effects: tuple[_EffectRecord, ...] = ()
    tasks: tuple[_TaskRecord, ...] = ()


class _ResultEnvelope(_Versioned):
    result: _LeaseOutcome | _EffectOutcome | _SettleOutcome | _CancelOutcome | _ExpireOutcome


class _ResultKind(StrEnum):
    LEASE = "lease"
    EFFECT = "effect"
    SETTLE = "settle"
    CANCEL = "cancel"
    EXPIRE = "expire"


def _validate_base_url(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("persistence service base URL must be a non-empty string")
    try:
        parsed = urlsplit(value)
        _ = parsed.port
    except ValueError:
        raise ValueError("persistence service origin is malformed") from None
    if parsed.scheme != "https":
        raise ValueError("persistence service base URL must use HTTPS")
    if not parsed.hostname:
        raise ValueError("persistence service base URL must include a host")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("persistence service base URL must not embed credentials")
    if "?" in value or "#" in value:
        raise ValueError("persistence service base URL must not include a query or fragment")
    if parsed.path not in ("", "/"):
        raise ValueError("persistence service base URL must be an origin without a path")
    return value.rstrip("/")


def _validate_bearer_token(token: object) -> str:
    if not isinstance(token, str) or not 0 < len(token) <= MAX_BEARER_TOKEN_LENGTH:
        raise PostgresAuthorizationError("persistence workload token is unavailable")
    if _VISIBLE_ASCII_TOKEN.fullmatch(token) is None:
        raise PostgresAuthorizationError("persistence workload token is unavailable")
    return token


def _parse_object(body: bytes, *, operation_may_have_committed: bool = False) -> dict[str, Any]:
    try:
        decoded: Any = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise PostgresProtocolError(
            "persistence service returned invalid JSON",
            operation_may_have_committed=operation_may_have_committed,
        ) from None
    if not isinstance(decoded, dict):
        raise PostgresProtocolError(
            "persistence service returned an unexpected JSON root",
            operation_may_have_committed=operation_may_have_committed,
        )
    return cast("dict[str, Any]", decoded)


def _validate_response[ModelT: BaseModel](
    model: type[ModelT],
    payload: Mapping[str, Any],
    *,
    operation_may_have_committed: bool = False,
) -> ModelT:
    try:
        return model.model_validate(payload)
    except ValidationError:
        raise PostgresProtocolError(
            "persistence service response did not match the coordination contract",
            operation_may_have_committed=operation_may_have_committed,
        ) from None


class PostgresLeaseStore:
    """PostgreSQL-authoritative :class:`LeaseStore` over authenticated HTTPS."""

    def __init__(
        self,
        base_url: str,
        *,
        owner_id: UUID,
        tenant_id: UUID,
        token_supplier: TokenSupplier,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        max_request_bytes: int = MAX_REQUEST_BYTES,
        max_response_bytes: int = MAX_RESPONSE_BYTES,
    ) -> None:
        self._base_url = _validate_base_url(base_url)
        if not callable(token_supplier):
            raise ValueError("token_supplier must be callable")
        if not 0.0 < timeout_seconds <= MAX_TIMEOUT_SECONDS:
            raise ValueError(
                f"timeout_seconds must be greater than 0 and at most {MAX_TIMEOUT_SECONDS}"
            )
        if max_request_bytes < 1 or max_request_bytes > MAX_REQUEST_BYTES:
            raise ValueError(f"max_request_bytes must be between 1 and {MAX_REQUEST_BYTES}")
        if max_response_bytes < 1 or max_response_bytes > MAX_RESPONSE_BYTES:
            raise ValueError(f"max_response_bytes must be between 1 and {MAX_RESPONSE_BYTES}")
        self._owner_id = owner_id
        self._tenant_id = tenant_id
        self._token_supplier = token_supplier
        self._timeout_seconds = timeout_seconds
        self._max_request_bytes = max_request_bytes
        self._max_response_bytes = max_response_bytes
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
            verify=True,
            timeout=httpx.Timeout(timeout_seconds, connect=min(timeout_seconds, 10.0)),
            headers={
                "Accept": "application/json",
                "X-Yantra-Api-Version": API_VERSION,
            },
        )

    def __repr__(self) -> str:
        # Never include a token or Authorization header here.
        return f"PostgresLeaseStore(base_url={self._base_url!r})"

    async def aclose(self) -> None:
        """Close the owned HTTPX client."""
        await self._client.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    # -- reads --------------------------------------------------------------

    async def get_task(self, task_id: UUID) -> TaskRecord | None:
        payload = await self._request("GET", f"/v1/coordination/{task_id}")
        envelope = _validate_response(_TaskEnvelope, payload)
        return None if envelope.task is None else envelope.task.to_model()

    async def list_effects(self, task_id: UUID) -> tuple[EffectRecord, ...]:
        payload = await self._request("GET", f"/v1/coordination/{task_id}/effects")
        envelope = _validate_response(_EffectsEnvelope, payload)
        return tuple(effect.to_model() for effect in envelope.effects)

    # -- task registration --------------------------------------------------

    async def register_task(self, definition: TaskDefinition, *, now: float) -> TaskRecord:
        try:
            payload = await self._request(
                "POST",
                "/v1/coordination/tasks",
                body={
                    "definition": _TaskDefinition.from_model(definition),
                    "now": now,
                    **self._identity_assertion(),
                },
                mutation=True,
            )
        except PostgresConflictError:
            raise DuplicateTaskError(
                f"task {definition.task_id} is already registered",
                task_id=definition.task_id,
            ) from None
        envelope = _validate_response(_TaskEnvelope, payload, operation_may_have_committed=True)
        if envelope.task is None:
            raise PostgresProtocolError(
                "persistence service returned no task for registration",
                operation_may_have_committed=True,
            )
        return envelope.task.to_model()

    # -- coordination mutations --------------------------------------------

    async def claim(
        self,
        task_id: UUID,
        *,
        worker_id: UUID,
        lease_id: UUID,
        now: float,
        lease_ttl: float,
    ) -> ClaimResult:
        payload = await self._request(
            "POST",
            f"/v1/coordination/{task_id}/claim",
            body={
                "workerId": str(worker_id),
                "leaseId": str(lease_id),
                "now": now,
                "leaseTtl": lease_ttl,
                **self._identity_assertion(),
            },
            mutation=True,
        )
        result = self._lease_outcome(payload)
        return ClaimResult(
            code=result.code,
            task=None if result.task is None else result.task.to_model(),
            lease=None if result.lease is None else result.lease.to_model(),
        )

    async def renew(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        now: float,
        lease_ttl: float,
    ) -> LeaseResult:
        payload = await self._request(
            "POST",
            f"/v1/coordination/{task_id}/renew",
            body={
                "leaseId": str(lease_id),
                "fence": fence,
                "now": now,
                "leaseTtl": lease_ttl,
                **self._identity_assertion(),
            },
            mutation=True,
        )
        result = self._lease_outcome(payload)
        return LeaseResult(
            code=result.code,
            task=None if result.task is None else result.task.to_model(),
            lease=None if result.lease is None else result.lease.to_model(),
        )

    async def authorize_effect(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        effect_id: UUID,
        now: float,
    ) -> EffectResult:
        payload = await self._request(
            "POST",
            f"/v1/coordination/{task_id}/effects",
            body={
                "leaseId": str(lease_id),
                "fence": fence,
                "effectId": str(effect_id),
                "now": now,
                **self._identity_assertion(),
            },
            mutation=True,
        )
        result = self._effect_outcome(payload)
        return EffectResult(
            code=result.code,
            task=None if result.task is None else result.task.to_model(),
            effect=None if result.effect is None else result.effect.to_model(),
        )

    async def record_effect_outcome(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        effect_id: UUID,
        outcome: Literal["succeeded", "failed"],
        now: float,
    ) -> EffectResult:
        payload = await self._request(
            "POST",
            f"/v1/coordination/{task_id}/outcomes",
            body={
                "leaseId": str(lease_id),
                "fence": fence,
                "effectId": str(effect_id),
                "outcome": outcome,
                "now": now,
                **self._identity_assertion(),
            },
            mutation=True,
        )
        result = self._effect_outcome(payload)
        return EffectResult(
            code=result.code,
            task=None if result.task is None else result.task.to_model(),
            effect=None if result.effect is None else result.effect.to_model(),
        )

    async def settle(
        self,
        task_id: UUID,
        *,
        lease_id: UUID,
        fence: int,
        result_digest: str,
        now: float,
    ) -> SettleResult:
        payload = await self._request(
            "POST",
            f"/v1/coordination/{task_id}/settle",
            body={
                "leaseId": str(lease_id),
                "fence": fence,
                "resultDigest": result_digest,
                "now": now,
                **self._identity_assertion(),
            },
            mutation=True,
        )
        result = self._settle_outcome(payload)
        return SettleResult(
            code=result.code,
            task=None if result.task is None else result.task.to_model(),
            unknown_effects=tuple(effect.to_model() for effect in result.unknown_effects),
        )

    async def cancel(self, task_id: UUID, *, now: float) -> CancelResult:
        payload = await self._request(
            "POST",
            f"/v1/coordination/{task_id}/cancel",
            body={"now": now, **self._identity_assertion()},
            mutation=True,
        )
        result = self._result(payload, _CancelOutcome, _ResultKind.CANCEL)
        return CancelResult(
            code=result.code,
            task=None if result.task is None else result.task.to_model(),
            cancelled_lease=(
                None if result.cancelled_lease is None else result.cancelled_lease.to_model()
            ),
        )

    async def expire(self, now: float) -> ExpireResult:
        payload = await self._request(
            "POST",
            "/v1/coordination/expire",
            body={"now": now, **self._identity_assertion()},
            mutation=True,
        )
        result = self._expire_outcome(payload)
        return ExpireResult(
            expired_leases=tuple(lease.to_model() for lease in result.expired_leases),
            unknown_effects=tuple(effect.to_model() for effect in result.unknown_effects),
            tasks=tuple(task.to_model() for task in result.tasks),
        )

    async def reconcile_effect(
        self,
        task_id: UUID,
        *,
        effect_id: UUID,
        resolution: ReconcileResolution,
        now: float,
    ) -> ReconcileResult:
        payload = await self._request(
            "POST",
            f"/v1/coordination/{task_id}/reconcile",
            body={
                "effectId": str(effect_id),
                "resolution": resolution.value,
                "now": now,
                **self._identity_assertion(),
            },
            mutation=True,
        )
        result = self._effect_outcome(payload)
        return ReconcileResult(
            code=result.code,
            task=None if result.task is None else result.task.to_model(),
            effect=None if result.effect is None else result.effect.to_model(),
        )

    # -- internals ----------------------------------------------------------

    def _identity_assertion(self) -> dict[str, str]:
        return {"ownerId": str(self._owner_id), "tenantId": str(self._tenant_id)}

    def _lease_outcome(self, payload: Mapping[str, Any]) -> _LeaseOutcome:
        return self._result(payload, _LeaseOutcome, _ResultKind.LEASE)

    def _effect_outcome(self, payload: Mapping[str, Any]) -> _EffectOutcome:
        return self._result(payload, _EffectOutcome, _ResultKind.EFFECT)

    def _settle_outcome(self, payload: Mapping[str, Any]) -> _SettleOutcome:
        return self._result(payload, _SettleOutcome, _ResultKind.SETTLE)

    def _expire_outcome(self, payload: Mapping[str, Any]) -> _ExpireOutcome:
        return self._result(payload, _ExpireOutcome, _ResultKind.EXPIRE)

    @staticmethod
    def _result[ResultT](
        payload: Mapping[str, Any],
        expected: type[ResultT],
        kind: _ResultKind,
    ) -> ResultT:
        envelope = _validate_response(_ResultEnvelope, payload, operation_may_have_committed=True)
        result = envelope.result
        if not isinstance(result, expected):
            # Result shapes are distinguished by required fields; a mismatch
            # means the service answered a different operation shape.
            raise PostgresProtocolError(
                f"persistence service returned an unexpected {kind.value} result shape",
                operation_may_have_committed=True,
            )
        return result

    async def _resolve_token(self) -> str:
        try:
            token = self._token_supplier()
            if inspect.isawaitable(token):
                token = await token
        except TimeoutError:
            raise PostgresTimeoutError(
                "persistence workload token acquisition timed out",
                operation_may_have_committed=False,
            ) from None
        except Exception:
            raise PostgresAuthorizationError("persistence workload token is unavailable") from None
        return _validate_bearer_token(token)

    async def _request(
        self,
        method: str,
        path: str,
        *,
        body: Mapping[str, object] | None = None,
        mutation: bool = False,
    ) -> dict[str, Any]:
        headers: dict[str, str] = {
            "X-Yantra-Api-Version": API_VERSION,
            "Accept-Encoding": "identity",
        }
        content: bytes | None = None
        if body is not None:
            try:
                content = json.dumps(
                    body,
                    ensure_ascii=False,
                    allow_nan=False,
                    separators=(",", ":"),
                ).encode("utf-8")
            except (TypeError, ValueError):
                raise PostgresRequestError(
                    "persistence request body is not JSON-serializable"
                ) from None
            if len(content) > self._max_request_bytes:
                raise PostgresRequestError("persistence request body exceeds the configured limit")
            headers["Content-Type"] = "application/json"

        request_dispatched = False
        try:
            async with asyncio.timeout(self._timeout_seconds):
                token = await self._resolve_token()
                headers["Authorization"] = f"Bearer {token}"
                request_dispatched = True
                async with self._client.stream(
                    method,
                    path,
                    headers=headers,
                    content=content,
                    timeout=httpx.Timeout(
                        self._timeout_seconds, connect=min(self._timeout_seconds, 10.0)
                    ),
                ) as response:
                    status = response.status_code
                    try:
                        body_bytes = await self._read_bounded(response, mutation=mutation)
                    except PostgresProtocolError:
                        if 200 <= status < 300:
                            raise
                        body_bytes = b""
        except TimeoutError:
            raise PostgresTimeoutError(
                "persistence service request exceeded its deadline",
                operation_may_have_committed=mutation if request_dispatched else False,
            ) from None
        except (httpx.ConnectTimeout, httpx.PoolTimeout):
            raise PostgresTransportError(
                "persistence service connection timed out",
                operation_may_have_committed=False,
            ) from None
        except httpx.TimeoutException:
            raise PostgresTimeoutError(
                "persistence service request timed out",
                operation_may_have_committed=mutation,
            ) from None
        except httpx.ConnectError:
            raise PostgresTransportError(
                "persistence service connection failed",
                operation_may_have_committed=False,
            ) from None
        except httpx.HTTPError:
            raise PostgresTransportError(
                "persistence service transport failed",
                operation_may_have_committed=mutation,
            ) from None

        if not 200 <= status < 300:
            self._raise_for_status(status, mutation=mutation)
        return _parse_object(body_bytes, operation_may_have_committed=mutation)

    async def _read_bounded(self, response: httpx.Response, *, mutation: bool) -> bytes:
        content_encoding = response.headers.get("content-encoding", "").strip().lower()
        if content_encoding not in ("", "identity"):
            raise PostgresProtocolError(
                "persistence service returned a compressed response",
                operation_may_have_committed=mutation,
            )
        content_length = response.headers.get("content-length")
        if content_length is not None:
            try:
                if int(content_length) > self._max_response_bytes:
                    raise PostgresProtocolError(
                        "persistence service response exceeds the configured limit",
                        operation_may_have_committed=mutation,
                    )
            except ValueError:
                raise PostgresProtocolError(
                    "persistence service returned a malformed content length",
                    operation_may_have_committed=mutation,
                ) from None
        chunks: list[bytes] = []
        size = 0
        if response.is_stream_consumed:
            buffered = response.content
            if len(buffered) > self._max_response_bytes:
                raise PostgresProtocolError(
                    "persistence service response exceeds the configured limit",
                    operation_may_have_committed=mutation,
                )
            return buffered
        async for chunk in response.aiter_raw():
            size += len(chunk)
            if size > self._max_response_bytes:
                raise PostgresProtocolError(
                    "persistence service response exceeds the configured limit",
                    operation_may_have_committed=mutation,
                )
            chunks.append(chunk)
        return b"".join(chunks)

    @staticmethod
    def _raise_for_status(status: int, *, mutation: bool) -> None:
        if 300 <= status < 400:
            raise PostgresProtocolError(
                "persistence service returned an unexpected redirect", http_status=status
            )
        if status == 404:
            raise PostgresProtocolError(
                "persistence service returned an unexpected not-found", http_status=status
            )
        if status == 409:
            raise PostgresConflictError(
                "persistence write conflicted with committed state", http_status=status
            )
        if status in (401, 403):
            raise PostgresAuthorizationError(
                "persistence service rejected the workload identity or scope", http_status=status
            )
        if status in (408, 504):
            raise PostgresTimeoutError(
                "persistence service reported a deadline",
                operation_may_have_committed=mutation,
                http_status=status,
            )
        if status in (400, 405, 413, 422):
            raise PostgresRequestError(
                "persistence service rejected the request", http_status=status
            )
        if status == 503:
            raise PostgresUnavailableError("persistence service is unavailable", http_status=status)
        if 500 <= status < 600:
            raise PostgresUnavailableError(
                "persistence service reported an internal failure", http_status=status
            )
        raise PostgresProtocolError(
            "persistence service returned an unexpected status", http_status=status
        )


__all__ = ["PostgresLeaseStore"]
