"""Offline tests for the bounded, pinned HTTPS read primitive.

No external traffic is generated. DNS is synthetic and the network transport is
a scripted in-memory ``httpcore`` backend, so these tests exercise URL policy,
address validation, pinning/SNI wiring, redirects, bounds, and cleanup without
any socket or TLS handshake.
"""

from __future__ import annotations

import socket
import ssl
import threading
from collections.abc import Callable
from dataclasses import dataclass, field

import httpcore
import pytest

from yantra.tools.http_read import (
    HttpEndpoint,
    HttpReadAddressRejectedError,
    HttpReadClient,
    HttpReadInvalidRequestError,
    HttpReadLimitExceededError,
    HttpReadLimits,
    HttpReadRedirectError,
    HttpReadResponseRejectedError,
    HttpReadTargetRejectedError,
    HttpReadTimeoutError,
    HttpReadUnsupportedError,
    ResolvedAddress,
    resolve_public_addresses,
)

HOST = "public.example"
PUBLIC_IP = "8.8.8.8"
ALT_PUBLIC_IP = "1.1.1.1"
DEFAULT_TARGETS = (
    "/",
    "/doc",
    "/search?q=1&lang=en",
    "/start",
    "/next",
    "/loop",
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeStream(httpcore.NetworkStream):
    """Serves scripted response chunks; raises if the client reads past them."""

    def __init__(
        self,
        chunks: list[bytes],
        *,
        fail_after_reads: int | None = None,
        on_read: Callable[[], None] | None = None,
    ) -> None:
        self._chunks = list(chunks)
        self._fail_after_reads = fail_after_reads
        self._on_read = on_read
        self._reads = 0
        self.sni: str | None = None
        self.request_bytes = b""
        self.closed = False

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        if self._fail_after_reads is not None and self._reads >= self._fail_after_reads:
            raise RuntimeError("simulated cancellation")
        if self._on_read is not None:
            self._on_read()
        if self._chunks:
            self._reads += 1
            return self._chunks.pop(0)
        raise httpcore.ReadError("unexpected end of scripted stream")

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        self.request_bytes += buffer

    def close(self) -> None:
        self.closed = True

    def start_tls(
        self,
        ssl_context: object,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> FakeStream:
        self.sni = server_hostname
        return self

    def get_extra_info(self, info: str) -> object:
        return None


class FakeBackend(httpcore.NetworkBackend):
    def __init__(self, stream: FakeStream, address: ResolvedAddress) -> None:
        self.stream = stream
        self.address = address
        self.connected: tuple[str, int] | None = None

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: object = None,
    ) -> httpcore.NetworkStream:
        self.connected = (host, port)
        return self.stream

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: object = None
    ) -> httpcore.NetworkStream:
        raise NotImplementedError


@dataclass
class _Call:
    address: ResolvedAddress
    host: str
    deadline: float


@dataclass
class ScriptedTransport:
    responses: list[list[bytes]]
    clock: FakeClock | None = None
    advance_on_call: float = 0.0
    fail_first_stream_after: int | None = None
    calls: list[_Call] = field(default_factory=list)
    streams: list[FakeStream] = field(default_factory=list)
    backends: list[FakeBackend] = field(default_factory=list)

    def __call__(
        self, address: ResolvedAddress, host: str, deadline: float
    ) -> httpcore.NetworkBackend:
        self.calls.append(_Call(address=address, host=host, deadline=deadline))
        if self.clock is not None and self.advance_on_call:
            self.clock.advance(self.advance_on_call)
        if self.responses:
            chunks = self.responses.pop(0)
        else:
            raise AssertionError("unexpected additional request")
        fail_after = self.fail_first_stream_after if not self.streams else None
        stream = FakeStream(chunks, fail_after_reads=fail_after)
        backend = FakeBackend(stream, address)
        self.streams.append(stream)
        self.backends.append(backend)
        return backend


class RecordingResolver:
    def __init__(self, answers: dict[str, object]) -> None:
        self.answers = answers
        self.calls: list[tuple[str, int]] = []

    def __call__(self, host: str, port: int) -> tuple[ResolvedAddress, ...]:
        self.calls.append((host, port))
        value = self.answers.get(host)
        if value is None:
            raise OSError("no synthetic record")
        if isinstance(value, Exception):
            raise value
        return tuple(value)  # type: ignore[arg-type]


def _resolved(*ips: str, family: int = socket.AF_INET) -> tuple[ResolvedAddress, ...]:
    return tuple(ResolvedAddress(family=family, ip=ip, port=443) for ip in ips)


def _response(
    status: int = 200,
    *,
    headers: list[tuple[str, str]] | None = None,
    body: bytes = b"",
    chunk_size: int | None = None,
) -> list[bytes]:
    reasons = {
        200: "OK",
        301: "Moved Permanently",
        302: "Found",
        304: "Not Modified",
        500: "Internal Server Error",
    }
    lines = [f"HTTP/1.1 {status} {reasons.get(status, 'OK')}"]
    for name, value in headers or []:
        lines.append(f"{name}: {value}")
    lines.append(f"Content-Length: {len(body)}")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1")
    chunks = [head]
    if body:
        size = chunk_size or len(body)
        for start in range(0, len(body), size):
            chunks.append(body[start : start + size])
    return chunks


def _client(
    transport: ScriptedTransport,
    resolver: Callable[[str, int], object],
    *,
    clock: FakeClock | None = None,
    targets: tuple[str, ...] = DEFAULT_TARGETS,
    **limit_overrides: object,
) -> HttpReadClient:
    limits = HttpReadLimits(**limit_overrides)  # type: ignore[arg-type]
    return HttpReadClient(
        [HttpEndpoint(HOST, targets=targets)],
        limits=limits,
        resolver=resolver,  # type: ignore[arg-type]
        backend_factory=transport,
        clock=clock or FakeClock(),
    )


def _ok_transport(body: bytes = b"hello") -> ScriptedTransport:
    return ScriptedTransport([_response(200, headers=[("Content-Type", "text/plain")], body=body)])


# ---------------------------------------------------------------------------
# Endpoint and URL policy
# ---------------------------------------------------------------------------


def test_endpoint_normalizes_and_validates() -> None:
    endpoint = HttpEndpoint("Public.Example", targets=("/doc",))
    assert endpoint.host == "public.example"
    assert endpoint.port == 443
    assert endpoint.approved_targets == frozenset({"/doc"})
    for bad in ["", "has space", "user@host", "host:443", "-bad.example", "bad_.example"]:
        with pytest.raises(HttpReadInvalidRequestError):
            HttpEndpoint(bad, targets=("/doc",))


def test_endpoint_requires_at_least_one_approved_target() -> None:
    with pytest.raises(HttpReadInvalidRequestError):
        HttpEndpoint(HOST)


@pytest.mark.parametrize(
    "target",
    [
        "",
        "doc",
        "//doc",
        "/a//b",
        "/a/../b",
        "/%2e%2e/b",
        "/a%2fb",
        "/a%5cb",
        "/a%3fb",
        "/a%23b",
        "/a%25b",
        "/a%00b",
        "/a%zzb",
        "/a;param",
        "/a b",
        "/a?",
        "/a#b",
    ],
)
def test_endpoint_rejects_ambiguous_or_unsafe_approved_targets(target: str) -> None:
    with pytest.raises(HttpReadInvalidRequestError):
        HttpEndpoint(HOST, targets=(target,))


def test_duplicate_approved_targets_rejected() -> None:
    with pytest.raises(HttpReadInvalidRequestError):
        HttpEndpoint(HOST, targets=("/doc", "/doc"))


def test_duplicate_endpoints_rejected() -> None:
    with pytest.raises(HttpReadInvalidRequestError):
        HttpReadClient([HttpEndpoint(HOST, targets=("/",)), HttpEndpoint(HOST, targets=("/",))])


@pytest.mark.parametrize(
    ("url", "error"),
    [
        ("http://public.example/doc", HttpReadUnsupportedError),
        ("https://user:secret@public.example/doc", HttpReadTargetRejectedError),
        ("https://public.example/doc#fragment", HttpReadTargetRejectedError),
        ("https://public.example\\@evil.example/doc", HttpReadTargetRejectedError),
        ("https://public.example:8443/doc", HttpReadTargetRejectedError),
        ("https://public.example//doc", HttpReadTargetRejectedError),
        ("https://public.example/doc//next", HttpReadTargetRejectedError),
        ("https://public.example/a/../b", HttpReadTargetRejectedError),
        ("https://public.example/%2e%2e/b", HttpReadTargetRejectedError),
        ("https://public.example/doc%2f..%2fsecret", HttpReadTargetRejectedError),
        ("https://public.example/doc%5c..%5csecret", HttpReadTargetRejectedError),
        ("https://public.example/doc%00", HttpReadTargetRejectedError),
        ("https://public.example/doc;param", HttpReadTargetRejectedError),
        ("https://public.example/doc?", HttpReadTargetRejectedError),
        ("https://public.example.evil/doc", HttpReadTargetRejectedError),
        ("https://public.example/do c", HttpReadTargetRejectedError),
        ("https://public.example/µnicode", HttpReadTargetRejectedError),
        ("", HttpReadInvalidRequestError),
    ],
)
def test_url_policy_rejects_unsafe_or_unapproved_forms(url: str, error: type[Exception]) -> None:
    transport = _ok_transport()
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    with pytest.raises(error):
        client.read(url)
    assert transport.calls == []


def test_unapproved_host_is_rejected_before_any_network() -> None:
    transport = _ok_transport()
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    client = _client(transport, resolver)
    with pytest.raises(HttpReadTargetRejectedError):
        client.read("https://other.example/doc")
    assert resolver.calls == []
    assert transport.calls == []


def test_same_host_different_path_is_rejected_before_any_network() -> None:
    transport = _ok_transport()
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    client = _client(transport, resolver, targets=("/doc",))
    with pytest.raises(HttpReadTargetRejectedError):
        client.read(f"https://{HOST}/private")
    assert resolver.calls == []
    assert transport.calls == []


def test_same_host_different_query_is_rejected_before_any_network() -> None:
    transport = _ok_transport()
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    client = _client(transport, resolver, targets=("/search?q=1&lang=en",))
    with pytest.raises(HttpReadTargetRejectedError):
        client.read(f"https://{HOST}/search?q=2&lang=en")
    with pytest.raises(HttpReadTargetRejectedError):
        client.read(f"https://{HOST}/search?q=1&lang=en&extra=1")
    assert resolver.calls == []
    assert transport.calls == []


# ---------------------------------------------------------------------------
# Address validation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "address",
    [
        "10.0.0.1",
        "127.0.0.1",
        "169.254.1.1",
        "0.0.0.0",
        "224.0.0.1",
        "240.0.0.1",
        "255.255.255.255",
        "100.64.0.1",
        "192.0.2.1",
        "::1",
        "fe80::1",
        "fd00::1",
        "::ffff:127.0.0.1",
        "::ffff:10.0.0.1",
        "2002:7f00:1::",
        "2001:db8::1",
    ],
)
def test_non_public_addresses_are_rejected(address: str) -> None:
    transport = _ok_transport()
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    resolver = RecordingResolver({HOST: (ResolvedAddress(family, address, 443),)})
    client = _client(transport, resolver)
    with pytest.raises(HttpReadAddressRejectedError):
        client.read(f"https://{HOST}/doc")
    assert transport.calls == []


def test_mixed_dns_is_rejected_even_with_one_public_answer() -> None:
    transport = _ok_transport()
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP, "10.0.0.1")})
    client = _client(transport, resolver)
    with pytest.raises(HttpReadAddressRejectedError):
        client.read(f"https://{HOST}/doc")
    assert transport.calls == []


def test_resolver_failure_is_rejected() -> None:
    transport = _ok_transport()
    resolver = RecordingResolver({HOST: OSError("dns down")})
    client = _client(transport, resolver)
    with pytest.raises(HttpReadAddressRejectedError):
        client.read(f"https://{HOST}/doc")
    assert transport.calls == []


def test_too_many_addresses_exceed_limit() -> None:
    transport = _ok_transport()
    many = tuple(ResolvedAddress(socket.AF_INET, f"8.8.8.{index}", 443) for index in range(1, 6))
    resolver = RecordingResolver({HOST: many})
    client = _client(transport, resolver, max_addresses=2)
    with pytest.raises(HttpReadLimitExceededError):
        client.read(f"https://{HOST}/doc")


@pytest.mark.parametrize("deceptive_host", ["2130706433", "0x7f000001", "0177.0.0.1", "127.1"])
def test_deceptive_numeric_hosts_resolve_to_private_and_fail(deceptive_host: str) -> None:
    # A resolver is the only thing that can turn these into a loopback address;
    # the validator rejects the result regardless of how the host was written.
    resolver = RecordingResolver({deceptive_host: _resolved("127.0.0.1")})
    transport = ScriptedTransport([_response(200)])
    client = HttpReadClient(
        [HttpEndpoint(deceptive_host, targets=("/doc",))],
        resolver=resolver,
        backend_factory=transport,
        clock=FakeClock(),
    )
    with pytest.raises(HttpReadAddressRejectedError):
        client.read(f"https://{deceptive_host}/doc")
    assert transport.calls == []


def test_trailing_dot_host_is_not_accepted_as_exact_authority() -> None:
    with pytest.raises(HttpReadInvalidRequestError):
        HttpEndpoint("public.example.", targets=("/",))


def test_resolve_public_addresses_directly_rejects_port_mismatch() -> None:
    resolver = RecordingResolver({HOST: (ResolvedAddress(socket.AF_INET, PUBLIC_IP, 8443),)})
    with pytest.raises(HttpReadAddressRejectedError):
        resolve_public_addresses(HOST, 443, resolver=resolver, limits=HttpReadLimits())


# ---------------------------------------------------------------------------
# Pinning and SNI
# ---------------------------------------------------------------------------


def test_read_pins_one_validated_address_and_keeps_sni_hostname() -> None:
    transport = _ok_transport(b"payload")
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP, ALT_PUBLIC_IP)})
    client = _client(transport, resolver)
    result = client.read(f"https://{HOST}/doc")

    assert result.status_code == 200
    assert result.body == b"payload"
    assert result.byte_count == 7
    assert result.pinned_address == PUBLIC_IP
    assert result.tls_server_name == HOST
    assert result.content_type == "text/plain"
    assert result.redirect_count == 0
    assert result.final_url == f"https://{HOST}/doc"

    assert len(transport.calls) == 1
    assert transport.calls[0].address.ip == PUBLIC_IP
    assert transport.calls[0].host == HOST
    assert transport.backends[0].connected == (HOST, 443)
    assert transport.streams[0].sni == HOST


def test_request_never_carries_ambient_credentials_or_proxy_headers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://user:secret@proxy.invalid:8080")
    monkeypatch.setenv("HTTPS_PROXY", "http://user:secret@proxy.invalid:8080")
    monkeypatch.setenv("ALL_PROXY", "socks5://user:secret@proxy.invalid:1080")
    transport = _ok_transport()
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    client.read(f"https://{HOST}/doc")

    request = transport.streams[0].request_bytes.lower()
    assert request.startswith(b"get /doc http/1.1")
    assert b"authorization" not in request
    assert b"proxy" not in request
    assert b"cookie" not in request
    assert b"accept-encoding: identity" in request


# ---------------------------------------------------------------------------
# Redirects
# ---------------------------------------------------------------------------


def test_same_origin_path_redirect_is_followed_and_revalidated() -> None:
    transport = ScriptedTransport(
        [
            _response(302, headers=[("Location", "/next")]),
            _response(200, headers=[("Content-Type", "text/html")], body=b"ok"),
        ]
    )
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    client = _client(transport, resolver)
    result = client.read(f"https://{HOST}/start")

    assert result.redirect_count == 1
    assert result.final_url == f"https://{HOST}/next"
    assert result.body == b"ok"
    assert len(transport.calls) == 2
    # DNS is revalidated on every hop.
    assert resolver.calls == [(HOST, 443), (HOST, 443)]


def test_redirect_to_unapproved_same_origin_path_is_rejected() -> None:
    transport = ScriptedTransport([_response(302, headers=[("Location", "/private")])])
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    client = _client(transport, resolver, targets=("/start", "/next"))
    with pytest.raises(HttpReadRedirectError):
        client.read(f"https://{HOST}/start")
    assert len(transport.calls) == 1
    assert resolver.calls == [(HOST, 443)]


def test_redirect_to_unapproved_query_is_rejected() -> None:
    transport = ScriptedTransport([_response(302, headers=[("Location", "/next?token=changed")])])
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP)})
    client = _client(transport, resolver, targets=("/start", "/next?token=expected"))
    with pytest.raises(HttpReadRedirectError):
        client.read(f"https://{HOST}/start")
    assert len(transport.calls) == 1


def test_redirect_with_encoded_separator_is_rejected() -> None:
    transport = ScriptedTransport([_response(302, headers=[("Location", "/next%2f..%2fprivate")])])
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    with pytest.raises(HttpReadRedirectError):
        client.read(f"https://{HOST}/start")
    assert len(transport.calls) == 1


@pytest.mark.parametrize(
    "location",
    [
        "http://public.example/next",  # scheme change
        "https://evil.example/next",  # origin change
        "https://user:secret@public.example/next",  # userinfo
        "https://public.example\\@evil.example/next",  # backslash ambiguity
        "/next#frag",  # fragment
    ],
)
def test_redirects_that_change_or_obscure_authority_are_rejected(location: str) -> None:
    transport = ScriptedTransport([_response(302, headers=[("Location", location)])])
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    with pytest.raises(HttpReadRedirectError):
        client.read(f"https://{HOST}/start")
    # The unsafe hop was never requested.
    assert len(transport.calls) == 1


def test_redirect_loop_is_bounded() -> None:
    transport = ScriptedTransport(
        [_response(302, headers=[("Location", "/loop")]) for _ in range(6)]
    )
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}), max_redirects=2)
    with pytest.raises(HttpReadRedirectError):
        client.read(f"https://{HOST}/loop")
    assert len(transport.calls) == 3


def test_redirect_without_location_is_returned_not_followed() -> None:
    transport = ScriptedTransport([_response(304, headers=[("ETag", "abc")])])
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    result = client.read(f"https://{HOST}/doc")
    assert result.status_code == 304
    assert result.redirect_count == 0
    assert result.body == b""


# ---------------------------------------------------------------------------
# Bounds and response policy
# ---------------------------------------------------------------------------


def test_body_limit_is_enforced_and_stream_is_closed() -> None:
    transport = ScriptedTransport([_response(200, body=b"0123456789", chunk_size=2)])
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}), max_body_bytes=4)
    with pytest.raises(HttpReadLimitExceededError):
        client.read(f"https://{HOST}/doc")
    assert transport.streams[0].closed is True


def test_header_count_limit_is_enforced() -> None:
    headers = [(f"X-Pad-{index}", "v") for index in range(10)]
    transport = ScriptedTransport([_response(200, headers=headers)])
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}), max_header_count=3)
    with pytest.raises(HttpReadLimitExceededError):
        client.read(f"https://{HOST}/doc")


def test_header_bytes_limit_is_enforced() -> None:
    transport = ScriptedTransport([_response(200, headers=[("X-Long", "y" * 200)])])
    client = _client(
        transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}), max_header_bytes=64
    )
    with pytest.raises(HttpReadLimitExceededError):
        client.read(f"https://{HOST}/doc")


@pytest.mark.parametrize("encoding", ["gzip", "GZip", "br", "deflate"])
def test_non_identity_content_encoding_is_rejected(encoding: str) -> None:
    transport = ScriptedTransport(
        [_response(200, headers=[("Content-Encoding", encoding)], body=b"x")]
    )
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    with pytest.raises(HttpReadResponseRejectedError):
        client.read(f"https://{HOST}/doc")


def test_blocked_dns_wait_is_bounded_by_the_caller_deadline() -> None:
    release = threading.Event()
    entered = threading.Event()
    calls: list[tuple[str, int]] = []

    def blocking_resolver(host: str, port: int) -> tuple[ResolvedAddress, ...]:
        calls.append((host, port))
        entered.set()
        release.wait()
        return _resolved(PUBLIC_IP)

    transport = _ok_transport()
    client = _client(transport, blocking_resolver, max_total_seconds=0.2)
    try:
        with pytest.raises(HttpReadTimeoutError):
            client.read(f"https://{HOST}/doc")
    finally:
        release.set()
    assert entered.is_set()
    assert calls == [(HOST, 443)]
    assert transport.calls == []


def test_stuck_dns_refuses_to_start_a_second_worker() -> None:
    release = threading.Event()
    calls: list[tuple[str, int]] = []

    def blocking_resolver(host: str, port: int) -> tuple[ResolvedAddress, ...]:
        calls.append((host, port))
        release.wait()
        return _resolved(PUBLIC_IP)

    transport = _ok_transport()
    client = _client(transport, blocking_resolver, max_total_seconds=0.05)
    try:
        with pytest.raises(HttpReadTimeoutError):
            client.read(f"https://{HOST}/doc")
        with pytest.raises(HttpReadTimeoutError):
            client.read(f"https://{HOST}/doc")
    finally:
        release.set()
    assert calls == [(HOST, 443)]
    assert transport.calls == []


def test_total_deadline_is_enforced() -> None:
    clock = FakeClock()
    transport = ScriptedTransport([_response(200, body=b"body")], clock=clock, advance_on_call=5.0)
    client = _client(
        transport,
        RecordingResolver({HOST: _resolved(PUBLIC_IP)}),
        clock=clock,
        max_total_seconds=1.0,
    )
    with pytest.raises(HttpReadTimeoutError):
        client.read(f"https://{HOST}/doc")
    assert transport.streams[0].closed is True


def test_cancellation_closes_stream_and_propagates() -> None:
    transport = ScriptedTransport(
        [_response(200, body=b"payload", chunk_size=1)], fail_first_stream_after=1
    )
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    with pytest.raises(RuntimeError):
        client.read(f"https://{HOST}/doc")
    assert transport.streams[0].closed is True


def test_headers_are_lowercased_and_content_type_is_normalized() -> None:
    transport = ScriptedTransport(
        [_response(200, headers=[("Content-Type", "Text/HTML; charset=utf-8")])]
    )
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    result = client.read(f"https://{HOST}/doc")
    names = {name for name, _ in result.headers}
    assert "content-type" in names
    assert result.content_type == "text/html"


def test_query_string_is_preserved_and_bounded() -> None:
    transport = _ok_transport()
    client = _client(transport, RecordingResolver({HOST: _resolved(PUBLIC_IP)}))
    result = client.read(f"https://{HOST}/search?q=1&lang=en")
    assert result.final_url == f"https://{HOST}/search?q=1&lang=en"
    assert b"get /search?q=1&lang=en http/1.1" in transport.streams[0].request_bytes.lower()


def test_redirect_to_another_approved_endpoint_is_still_rejected() -> None:
    other = "docs.example"
    transport = ScriptedTransport([_response(302, headers=[("Location", f"https://{other}/x")])])
    resolver = RecordingResolver({HOST: _resolved(PUBLIC_IP), other: _resolved(ALT_PUBLIC_IP)})
    client = HttpReadClient(
        [HttpEndpoint(HOST, targets=("/start",)), HttpEndpoint(other, targets=("/x",))],
        resolver=resolver,
        backend_factory=transport,
        clock=FakeClock(),
    )
    with pytest.raises(HttpReadRedirectError):
        client.read(f"https://{HOST}/start")
    assert len(transport.calls) == 1


def test_pinned_backend_refuses_foreign_authority_before_connecting() -> None:
    from yantra.tools.http_read import _PinnedBackend

    backend = _PinnedBackend(  # pyright: ignore[reportPrivateUsage]
        ResolvedAddress(socket.AF_INET, PUBLIC_IP, 443),
        expected_host=HOST,
        deadline=2_000.0,
        clock=FakeClock(),
    )
    with pytest.raises(httpcore.ConnectError):
        backend.connect_tcp("evil.example", 443)
    with pytest.raises(httpcore.ConnectError):
        backend.connect_tcp(HOST, 8443)


class FakeSocket:
    def __init__(self, data: bytes = b"") -> None:
        self.data = data
        self.timeout: float | None = None
        self.closed = False

    def settimeout(self, value: float | None) -> None:
        self.timeout = value

    def recv(self, max_bytes: int) -> bytes:
        chunk, self.data = self.data[:max_bytes], self.data[max_bytes:]
        return chunk

    def sendall(self, buffer: bytes) -> None:
        pass

    def close(self) -> None:
        self.closed = True

    def getpeername(self) -> tuple[str, int]:
        return (PUBLIC_IP, 443)

    def getsockname(self) -> tuple[str, int]:
        return ("192.0.2.10", 40_000)


def test_pinned_stream_enforces_wire_budget() -> None:
    from yantra.tools.http_read import _PinnedStream  # pyright: ignore[reportPrivateUsage]

    clock = FakeClock()
    stream = _PinnedStream(  # pyright: ignore[reportPrivateUsage]
        FakeSocket(b"x" * 100),  # type: ignore[arg-type]
        deadline=clock() + 10.0,
        clock=clock,
        pinned_address=(PUBLIC_IP, 443),
        expected_server_name=HOST,
        max_wire_bytes=8,
    )
    with pytest.raises(httpcore.ReadError):
        stream.read(100)


def test_pinned_stream_enforces_deadline() -> None:
    from yantra.tools.http_read import _PinnedStream  # pyright: ignore[reportPrivateUsage]

    clock = FakeClock()
    stream = _PinnedStream(  # pyright: ignore[reportPrivateUsage]
        FakeSocket(b"data"),  # type: ignore[arg-type]
        deadline=clock() + 1.0,
        clock=clock,
        pinned_address=(PUBLIC_IP, 443),
        expected_server_name=HOST,
        max_wire_bytes=64,
    )
    clock.advance(2.0)
    with pytest.raises(httpcore.ReadTimeout):
        stream.read(10)


def test_pinned_stream_rejects_wrong_sni_before_tls() -> None:
    from yantra.tools.http_read import _PinnedStream  # pyright: ignore[reportPrivateUsage]

    clock = FakeClock()
    stream = _PinnedStream(  # pyright: ignore[reportPrivateUsage]
        FakeSocket(),  # type: ignore[arg-type]
        deadline=clock() + 10.0,
        clock=clock,
        pinned_address=(PUBLIC_IP, 443),
        expected_server_name=HOST,
        max_wire_bytes=64,
    )
    with pytest.raises(httpcore.ConnectError):
        stream.start_tls(object(), server_hostname="evil.example")  # type: ignore[arg-type]


def test_resolver_family_and_address_mismatch_is_rejected() -> None:
    resolver = RecordingResolver({HOST: (ResolvedAddress(socket.AF_INET, "::1", 443),)})
    with pytest.raises(HttpReadAddressRejectedError):
        resolve_public_addresses(HOST, 443, resolver=resolver, limits=HttpReadLimits())


def test_insecure_injected_tls_context_is_rejected() -> None:
    insecure = ssl.create_default_context()
    insecure.check_hostname = False
    insecure.verify_mode = ssl.CERT_NONE
    with pytest.raises(HttpReadInvalidRequestError):
        HttpReadClient([HttpEndpoint(HOST, targets=("/",))], ssl_context=insecure)
