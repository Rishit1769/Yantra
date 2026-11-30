"""Transport failure acceptance classification for the bounded HTTPX provider.

Pre-acceptance failures may be retried by the default strict policy; failures
where the request may already have reached the provider stay ambiguous and are
not retried or failed over unless that duplicate-charge risk is explicitly
accepted.
"""

import asyncio
import math
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from traceback import format_exception

import httpx
import pytest

from yantra.core.errors import (
    ProviderError,
    ProviderNetworkError,
    ProviderProtocolError,
    ProviderTimeoutError,
    ProviderUnavailableError,
)
from yantra.providers.http import HttpxProvider, iter_provider_stream_bytes, parse_retry_after
from yantra.providers.retries import RetryPolicy

Handler = Callable[[httpx.Request], httpx.Response]


def _provider(client: httpx.AsyncClient) -> HttpxProvider:
    return HttpxProvider(
        "acceptance-test",
        "http://127.0.0.1:8000",
        credential_reference=None,
        client=client,
    )


@asynccontextmanager
async def _client(handler: object) -> AsyncGenerator[httpx.AsyncClient, None]:
    transport = httpx.MockTransport(handler)  # type: ignore[arg-type]
    client = httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000/")
    try:
        yield client
    finally:
        await client.aclose()


def _raising(exc: Exception) -> Handler:
    def handler(_: httpx.Request) -> httpx.Response:
        raise exc

    return handler


async def _request_error(handler: object) -> ProviderError:
    async with _client(handler) as client:
        provider = _provider(client)
        with pytest.raises(ProviderError) as excinfo:
            await provider.request_json("POST", "/v1/complete", json_body={"prompt": "hi"})
        return excinfo.value


async def _stream_error(handler: object) -> ProviderError:
    async with _client(handler) as client:
        provider = _provider(client)
        with pytest.raises(ProviderError) as excinfo:
            async with provider.stream_response(
                "POST", "/v1/stream", timeout_seconds=1.0, json_body={"prompt": "hi"}
            ):
                pass
        return excinfo.value


PRE_ACCEPTANCE_CASES = [
    (httpx.ConnectError, ProviderNetworkError),
    (httpx.ConnectTimeout, ProviderTimeoutError),
    (httpx.PoolTimeout, ProviderTimeoutError),
]

AMBIGUOUS_CASES = [
    (httpx.ReadTimeout, ProviderTimeoutError),
    (httpx.WriteTimeout, ProviderTimeoutError),
    (httpx.ReadError, ProviderNetworkError),
    (httpx.WriteError, ProviderNetworkError),
    (httpx.CloseError, ProviderNetworkError),
    (httpx.RemoteProtocolError, ProviderProtocolError),
    (httpx.LocalProtocolError, ProviderProtocolError),
]

SECRET = "sk-live-do-not-leak"


@pytest.mark.parametrize(("exc_type", "expected_type"), PRE_ACCEPTANCE_CASES)
async def test_pre_acceptance_transport_failures_are_not_accepted(
    exc_type: type[httpx.TransportError], expected_type: type[ProviderError]
) -> None:
    error = await _request_error(_raising(exc_type(f"connect failed for {SECRET}")))

    assert type(error) is expected_type
    assert error.accepted is False
    assert error.retryable is True
    assert SECRET not in "".join(format_exception(error))


@pytest.mark.parametrize(("exc_type", "expected_type"), AMBIGUOUS_CASES)
async def test_post_submission_transport_failures_are_ambiguous(
    exc_type: type[httpx.TransportError], expected_type: type[ProviderError]
) -> None:
    error = await _request_error(_raising(exc_type(f"transport failed for {SECRET}")))

    assert type(error) is expected_type
    assert error.accepted is True
    assert SECRET not in "".join(format_exception(error))


@pytest.mark.parametrize(("exc_type", "expected_type"), PRE_ACCEPTANCE_CASES)
async def test_stream_pre_acceptance_transport_failures_are_not_accepted(
    exc_type: type[httpx.TransportError], expected_type: type[ProviderError]
) -> None:
    error = await _stream_error(_raising(exc_type(f"connect failed for {SECRET}")))

    assert type(error) is expected_type
    assert error.accepted is False
    assert SECRET not in "".join(format_exception(error))


@pytest.mark.parametrize(("exc_type", "expected_type"), AMBIGUOUS_CASES)
async def test_stream_post_submission_transport_failures_are_ambiguous(
    exc_type: type[httpx.TransportError], expected_type: type[ProviderError]
) -> None:
    error = await _stream_error(_raising(exc_type(f"transport failed for {SECRET}")))

    assert type(error) is expected_type
    assert error.accepted is True
    assert SECRET not in "".join(format_exception(error))


async def test_outer_asyncio_deadline_stays_ambiguously_accepted() -> None:
    async def slow(_: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.2)
        return httpx.Response(200, json={})

    async with _client(slow) as client:
        provider = _provider(client)
        with pytest.raises(ProviderTimeoutError) as excinfo:
            await provider.request_json(
                "POST", "/v1/complete", timeout_seconds=0.02, json_body={"prompt": "hi"}
            )

    assert excinfo.value.accepted is True
    assert excinfo.value.retryable is True


def test_strict_default_policy_distinguishes_ambiguous_acceptance() -> None:
    pre_acceptance = ProviderNetworkError("network failed", retryable=True)
    ambiguous = ProviderTimeoutError("timed out", retryable=True)

    assert pre_acceptance.accepted is False
    assert ambiguous.accepted is True

    strict = RetryPolicy(max_attempts=2)
    assert strict.can_retry(pre_acceptance, 1) is True
    assert strict.can_retry(ambiguous, 1) is False

    opted_in = RetryPolicy(max_attempts=2, retry_accepted=True)
    assert opted_in.can_retry(ambiguous, 1) is True


def test_parse_retry_after_rejects_malformed_and_non_finite_values() -> None:
    assert parse_retry_after(None) is None
    assert parse_retry_after("2.5") == 2.5
    assert parse_retry_after("1000") == 1000.0
    assert parse_retry_after("nan") is None
    assert parse_retry_after("inf") is None
    assert parse_retry_after("-inf") is None
    assert parse_retry_after("1e400") is None
    assert parse_retry_after("not-a-date") is None
    assert parse_retry_after("") is None

    parsed = parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT")
    assert parsed is not None
    assert math.isfinite(parsed)
    assert parsed == 0.0


async def test_stream_deadline_does_not_cancel_consumer_between_reads() -> None:
    class DelayedBody(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncGenerator[bytes, None]:
            yield b"first"
            await asyncio.sleep(1)
            yield b"second"

    def response(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=DelayedBody())

    async with _client(response) as client:
        provider = _provider(client)
        consumer_resumed = False
        with pytest.raises(ProviderTimeoutError) as excinfo:
            async with provider.stream_response(
                "POST", "/v1/stream", timeout_seconds=0.05
            ) as result:
                chunks = iter_provider_stream_bytes(result)
                assert await anext(chunks) == b"first"
                await asyncio.sleep(0.08)
                consumer_resumed = True
                await anext(chunks)

    assert consumer_resumed
    assert excinfo.value.accepted


@pytest.mark.parametrize("status", [500, 502, 503])
async def test_upstream_5xx_may_follow_an_accepted_request(status: int) -> None:
    def failure(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": SECRET}})

    error = await _request_error(failure)
    assert isinstance(error, ProviderUnavailableError)
    assert error.accepted
    assert error.http_status == status
    assert not RetryPolicy(max_attempts=2).can_retry(error, 1)
    assert SECRET not in "".join(format_exception(error))
