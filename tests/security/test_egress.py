"""Egress denial for the bounded HTTP read tool: private IPs and redirects."""

from __future__ import annotations

import socket
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import httpcore
import pytest

from yantra.tools.http_read import (
    HttpEndpoint,
    HttpReadAddressRejectedError,
    HttpReadClient,
    HttpReadLimits,
    HttpReadRedirectError,
    ResolvedAddress,
    resolve_public_addresses,
)

HOST = "public.example"
PUBLIC_IP = "8.8.8.8"
OWNER_TARGETS = ("/start", "/next", "/doc")


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeStream(httpcore.NetworkStream):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._chunks:
            return self._chunks.pop(0)
        raise httpcore.ReadError("unexpected end of scripted stream")

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    def start_tls(
        self,
        ssl_context: object,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> FakeStream:
        return self

    def get_extra_info(self, info: str) -> object:
        return None


class FakeBackend(httpcore.NetworkBackend):
    def __init__(self, stream: FakeStream) -> None:
        self.stream = stream

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.NetworkStream:
        return self.stream

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: object = None
    ) -> httpcore.NetworkStream:
        raise NotImplementedError


@dataclass
class ScriptedTransport:
    responses: list[list[bytes]]
    calls: list[tuple[ResolvedAddress, str, float]] = field(default_factory=list)

    def __call__(
        self, address: ResolvedAddress, host: str, deadline: float
    ) -> httpcore.NetworkBackend:
        self.calls.append((address, host, deadline))
        if not self.responses:
            raise AssertionError("unexpected additional request")
        return FakeBackend(FakeStream(self.responses.pop(0)))


class ScriptedResolver:
    def __init__(self, answers: dict[str, Any]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host: str, port: int) -> tuple[ResolvedAddress, ...]:
        self.calls.append((host, port))
        value = self.answers.get(host)
        if value is None:
            raise OSError("no synthetic record")
        if callable(value):
            result = value()
        elif isinstance(value, list):
            result = value.pop(0)
        else:
            result = value
        return tuple(result)


def _resolved(*ips: str, port: int = 443) -> tuple[ResolvedAddress, ...]:
    return tuple(
        ResolvedAddress(socket.AF_INET6 if ":" in ip else socket.AF_INET, ip, port) for ip in ips
    )


def _response(status: int = 200, *, headers: list[tuple[str, str]] | None = None) -> list[bytes]:
    reasons = {200: "OK", 302: "Found"}
    lines = [f"HTTP/1.1 {status} {reasons.get(status, 'OK')}"]
    for name, value in headers or []:
        lines.append(f"{name}: {value}")
    lines.append("Content-Length: 0")
    return [("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")]


def _client(
    transport: ScriptedTransport,
    resolver: Callable[[str, int], Sequence[ResolvedAddress]],
) -> HttpReadClient:
    return HttpReadClient(
        [HttpEndpoint(HOST, targets=OWNER_TARGETS)],
        limits=HttpReadLimits(),
        resolver=resolver,
        backend_factory=transport,
        clock=FakeClock(),
    )


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "100.64.0.1",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:127.0.0.1",
    ],
)
def test_private_ip_resolution_is_denied_before_transport(address: str) -> None:
    transport = ScriptedTransport([_response(200)])
    resolver = ScriptedResolver({HOST: _resolved(address)})
    client = _client(transport, resolver)
    with pytest.raises(HttpReadAddressRejectedError):
        client.read(f"https://{HOST}/doc")
    assert transport.calls == []
    assert resolver.calls == [(HOST, 443)]


def test_mixed_public_and_private_dns_is_denied() -> None:
    transport = ScriptedTransport([_response(200)])
    client = _client(
        transport,
        ScriptedResolver({HOST: _resolved(PUBLIC_IP, "10.0.0.7")}),
    )
    with pytest.raises(HttpReadAddressRejectedError):
        client.read(f"https://{HOST}/doc")
    assert transport.calls == []


def test_resolve_public_addresses_rejects_private_answers() -> None:
    resolver = ScriptedResolver({HOST: _resolved("127.0.0.1")})
    with pytest.raises(HttpReadAddressRejectedError):
        resolve_public_addresses(HOST, 443, resolver=resolver, limits=HttpReadLimits())


def test_redirect_to_private_resolution_is_denied_on_the_second_hop() -> None:
    transport = ScriptedTransport(
        [
            _response(302, headers=[("Location", "/next")]),
            _response(200),
        ]
    )
    answers = [_resolved(PUBLIC_IP), _resolved("169.254.169.254")]
    resolver = ScriptedResolver({HOST: answers})
    client = _client(transport, resolver)
    with pytest.raises(HttpReadAddressRejectedError):
        client.read(f"https://{HOST}/start")
    # The first public hop was fetched; the private redirect target was not.
    assert len(transport.calls) == 1
    assert len(resolver.calls) == 2


@pytest.mark.parametrize(
    "location",
    [
        "http://127.0.0.1/next",
        "https://127.0.0.1/next",
        "https://169.254.169.254/next",
        "https://[::1]/next",
        "https://public.example:8443/next",
    ],
)
def test_redirect_to_private_or_foreign_origin_is_denied(location: str) -> None:
    transport = ScriptedTransport([_response(302, headers=[("Location", location)])])
    resolver = ScriptedResolver({HOST: _resolved(PUBLIC_IP)})
    client = _client(transport, resolver)
    with pytest.raises((HttpReadRedirectError, HttpReadAddressRejectedError)):
        client.read(f"https://{HOST}/start")
    assert len(transport.calls) == 1
