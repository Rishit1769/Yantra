"""Bounded, pinned HTTPS read primitive for untrusted web observations.

Scope
-----
This module implements the read-only HTTP extraction primitives from the
approved specification (§9.4 HTTP extraction and browser tools; §9.7 workspace
concurrency and verified host isolation), restricted to the parts that can be
proven without a browser or a live egress firewall:

* an exact, host-supplied set of HTTPS endpoints (scheme + host + port) plus,
  per endpoint, the exact request targets (path and query) that may be read;
* explicit URL validation that rejects userinfo, fragments, ambiguous
  host/path authority, non-HTTPS schemes, encoded separators or percent
  aliases, and any path/query that is not literally an approved target;
* DNS resolution where every returned address is validated as publicly
  routable before any socket is opened, run at most one call at a time in a
  daemon thread and joined only for the caller's remaining budget;
* socket pinning: the actual TCP connect targets one validated numeric
  address, and the TLS handshake keeps the original hostname for SNI and
  certificate verification;
* explicitly revalidated redirects that stay on the original origin and must
  themselves match an approved target exactly, with a bounded redirect count;
* a hard total deadline enforced around DNS, at the socket layer, and in the
  body loop, plus bounded body, header, and result sizes;
* no ambient credentials, cookies, proxy environment, or decompression.

Security posture
----------------
The guarantees here are those of an in-process trusted handler. They reduce
the URL-validation, DNS-rebinding, and redirect classes of attack for the
approved endpoints. They are not an OS sandbox, do not enforce egress at the
network layer, and cannot stop a hostile process on the same host. Ambients
such as ``HTTP_PROXY``/``HTTPS_PROXY`` are never read because the transport is
constructed directly on ``httpcore`` rather than through ``httpx``'s
environment-aware client. Only HTTP/1.1 is used; HTTP/2 is disabled so a
single response maps to a single pinned connection.

DNS caveat
----------
``socket.getaddrinfo`` cannot be cancelled from another thread. Each
resolution therefore runs in a daemon thread, with at most one call in flight
per client: the caller waits only for its remaining deadline and then fails
closed, and no second resolver thread is started while a stuck call is still
outstanding. The abandoned daemon thread lives until the platform resolver
returns; that residual lifetime is documented, not eliminated.
"""

from __future__ import annotations

import hashlib
import ipaddress
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from typing import Final, Protocol, cast
from urllib.parse import unquote, urljoin, urlsplit

import httpcore

from yantra.core.errors import YantraError

DEFAULT_MAX_URL_LENGTH: Final = 2048
DEFAULT_MAX_BODY_BYTES: Final = 2 * 1024 * 1024
DEFAULT_MAX_HEADER_COUNT: Final = 100
DEFAULT_MAX_HEADER_BYTES: Final = 32 * 1024
DEFAULT_MAX_REDIRECTS: Final = 5
DEFAULT_MAX_TOTAL_SECONDS: Final = 30.0
DEFAULT_MAX_ADDRESSES: Final = 16
_WIRE_OVERHEAD_BYTES: Final = 65_536
_DEFAULT_MAX_WIRE_BYTES: Final = (
    DEFAULT_MAX_BODY_BYTES + DEFAULT_MAX_HEADER_BYTES + _WIRE_OVERHEAD_BYTES
)

https_scheme: Final = "https"
_default_port: Final = 443
_https_port_bytes: Final = b"https"
_redirect_statuses: Final = frozenset({301, 302, 303, 307, 308})
_label_pattern: Final = re.compile(r"^(?!-)[a-z0-9-]{1,63}(?<!-)$")
_ascii_printable: Final = frozenset(chr(code) for code in range(0x21, 0x7F))
_hex_digits: Final = frozenset("0123456789abcdefABCDEF")
# Bytes that, once percent-decoded, act as separators, fragment markers, or a
# second decoding layer. Their encoded form is rejected as an ambiguous alias.
_forbidden_encoded_bytes: Final = frozenset({0x23, 0x25, 0x2F, 0x3F, 0x5C})


# ---------------------------------------------------------------------------
# Errors: bounded, payload-free, and never echoing a full URL or query.
# ---------------------------------------------------------------------------


class HttpReadError(YantraError):
    """Base class for bounded HTTP read failures."""

    code = "http_read_error"


class HttpReadInvalidRequestError(HttpReadError):
    """A caller-supplied endpoint, URL, or limit violates the contract."""

    code = "http_read_invalid_request"


class HttpReadUnsupportedError(HttpReadError):
    """The requested scheme or transport feature is not supported."""

    code = "http_read_unsupported"


class HttpReadTargetRejectedError(HttpReadError):
    """The URL is outside the approved endpoints or uses an ambiguous form."""

    code = "http_read_target_rejected"


class HttpReadAddressRejectedError(HttpReadError):
    """DNS returned an address that is not publicly routable, or mixed results."""

    code = "http_read_address_rejected"


class HttpReadPinningError(HttpReadError):
    """The connection could not be proven to target the approved address."""

    code = "http_read_pinning_error"


class HttpReadRedirectError(HttpReadError):
    """A redirect changed scheme or origin, or exceeded the redirect bound."""

    code = "http_read_redirect_rejected"


class HttpReadLimitExceededError(HttpReadError):
    """A URL, body, header, address, or redirect limit was exceeded."""

    code = "http_read_limit_exceeded"


class HttpReadTimeoutError(HttpReadError):
    """The bounded total deadline elapsed."""

    code = "http_read_timeout"


class HttpReadTransportError(HttpReadError):
    """A connection, TLS, or protocol failure occurred; details stay opaque."""

    code = "http_read_transport_error"


class HttpReadResponseRejectedError(HttpReadError):
    """A response violated the read policy (for example non-identity encoding)."""

    code = "http_read_response_rejected"


# ---------------------------------------------------------------------------
# Endpoints, limits, and results.
# ---------------------------------------------------------------------------


def _parse_ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value)
    except ValueError:
        return None


def _is_valid_host(host: str) -> bool:
    if not host or len(host) > 253:
        return False
    if _parse_ip(host) is not None:
        return True
    return all(_label_pattern.fullmatch(label) is not None for label in host.split("."))


def _decode_percent_byte(value: str, index: int) -> int:
    digits = value[index + 1 : index + 3]
    if len(digits) != 2 or any(char not in _hex_digits for char in digits):
        raise HttpReadTargetRejectedError("request target has a malformed percent escape")
    return int(digits, 16)


def _validate_encoded_aliases(value: str) -> None:
    """Reject percent escapes that hide separators, controls, or a second decode."""
    index = value.find("%")
    while index != -1:
        decoded = _decode_percent_byte(value, index)
        if decoded in _forbidden_encoded_bytes or decoded < 0x20 or decoded == 0x7F:
            raise HttpReadTargetRejectedError(
                "request target contains an encoded separator or control character"
            )
        index = value.find("%", index + 3)


def _validate_request_target(value: str, *, max_length: int) -> str:
    """Validate and return one exact request target (``/path`` or ``/path?query``).

    The target is treated as an opaque, literal string. Validation only rejects
    forms whose meaning could differ after decoding or normalisation; it never
    rewrites the value, so callers can bind exact approved targets by equality.
    """
    if not value:
        raise HttpReadTargetRejectedError("request target is empty")
    if len(value) > max_length:
        raise HttpReadLimitExceededError("request target exceeds the length limit")
    for char in value:
        code = ord(char)
        if code < 0x21 or code > 0x7E:
            raise HttpReadTargetRejectedError(
                "request target contains whitespace, control, or non-ASCII characters"
            )
        if char == "\\":
            raise HttpReadTargetRejectedError("request target contains a backslash")
        if char == "#":
            raise HttpReadTargetRejectedError("request target contains a fragment marker")
    if not value.startswith("/"):
        raise HttpReadTargetRejectedError("request target path must be absolute")
    path, separator, query = value.partition("?")
    if not path:
        raise HttpReadTargetRejectedError("request target path is missing")
    if "//" in path:
        raise HttpReadTargetRejectedError("request target path contains an empty segment")
    if separator and not query:
        raise HttpReadTargetRejectedError("request target has an empty query marker")
    segments = path.split("/")
    if any(";" in segment for segment in segments):
        raise HttpReadTargetRejectedError("request target path contains a path parameter")
    decoded_segments = [unquote(segment) for segment in segments]
    if any(segment in (".", "..") for segment in decoded_segments[1:]):
        raise HttpReadTargetRejectedError("request target path contains dot segments")
    for segment in decoded_segments:
        if "\\" in segment:
            raise HttpReadTargetRejectedError("request target path contains a backslash")
        if any(ord(char) < 0x20 or char == "\x7f" for char in segment):
            raise HttpReadTargetRejectedError("request target path contains control characters")
    _validate_encoded_aliases(path)
    _validate_encoded_aliases(query)
    return value


@dataclass(frozen=True)
class HttpEndpoint:
    """One exact host-supplied HTTPS authority plus its approved request targets."""

    host: str
    port: int = _default_port
    targets: tuple[str, ...] = ()
    _approved_targets: frozenset[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        host = self.host.strip().lower()
        if not _is_valid_host(host):
            raise HttpReadInvalidRequestError("endpoint host is not a valid DNS name or IP")
        if self.port < 1 or self.port > 65535:
            raise HttpReadInvalidRequestError("endpoint port is out of range")
        targets = tuple(self.targets)
        if not targets:
            raise HttpReadInvalidRequestError("at least one approved request target is required")
        normalized: list[str] = []
        for target in targets:
            try:
                normalized.append(
                    _validate_request_target(target, max_length=DEFAULT_MAX_URL_LENGTH)
                )
            except HttpReadError as exc:
                raise HttpReadInvalidRequestError(
                    f"invalid approved request target: {exc}"
                ) from None
        if len(set(normalized)) != len(normalized):
            raise HttpReadInvalidRequestError("duplicate approved request target")
        object.__setattr__(self, "host", host)
        object.__setattr__(self, "targets", tuple(normalized))
        object.__setattr__(self, "_approved_targets", frozenset(normalized))

    @property
    def authority(self) -> tuple[str, int]:
        return (self.host, self.port)

    @property
    def approved_targets(self) -> frozenset[str]:
        return self._approved_targets


@dataclass(frozen=True)
class HttpReadLimits:
    """Structured bounds applied to every bounded read."""

    max_url_length: int = DEFAULT_MAX_URL_LENGTH
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES
    max_header_count: int = DEFAULT_MAX_HEADER_COUNT
    max_header_bytes: int = DEFAULT_MAX_HEADER_BYTES
    max_redirects: int = DEFAULT_MAX_REDIRECTS
    max_total_seconds: float = DEFAULT_MAX_TOTAL_SECONDS
    max_addresses: int = DEFAULT_MAX_ADDRESSES

    def __post_init__(self) -> None:
        for name in (
            "max_url_length",
            "max_body_bytes",
            "max_header_count",
            "max_header_bytes",
            "max_redirects",
            "max_addresses",
        ):
            value = getattr(self, name)
            if value < 0:
                raise HttpReadInvalidRequestError(f"{name} must be a non-negative integer")
        if self.max_body_bytes < 1 or self.max_url_length < 1:
            raise HttpReadInvalidRequestError("byte limits must be positive")
        if not self.max_total_seconds > 0:
            raise HttpReadInvalidRequestError("max_total_seconds must be positive")


@dataclass(frozen=True)
class ResolvedAddress:
    """One validated DNS answer: numeric address, family, and port."""

    family: int
    ip: str
    port: int


@dataclass(frozen=True)
class HttpReadResult:
    """Bounded read outcome; body and headers are untrusted observations."""

    requested_url: str
    final_url: str
    status_code: int
    headers: tuple[tuple[str, str], ...]
    content_type: str | None
    body: bytes
    sha256: str
    byte_count: int
    redirect_count: int
    pinned_address: str
    tls_server_name: str


Resolver = Callable[[str, int], Iterable[ResolvedAddress]]
BackendFactory = Callable[[ResolvedAddress, str, float], httpcore.NetworkBackend]
Clock = Callable[[], float]


# ---------------------------------------------------------------------------
# Address validation.
# ---------------------------------------------------------------------------


def _is_public_ip(value: str) -> bool:
    """Return whether a single numeric address is publicly routable and unambiguous."""
    if not value or "%" in value:
        return False
    address = _parse_ip(value)
    if address is None:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        mapped = address.ipv4_mapped
        if mapped is not None:
            return _is_public_ipv4(mapped)
        if address.sixtofour is not None or address.teredo is not None:
            return False
        # Deprecated IPv4-compatible ::/96 forms embed an IPv4 target.
        if address.packed[:12] == b"\x00" * 12:
            return False
    return _is_public_scalar(address)


def _is_public_ipv4(address: ipaddress.IPv4Address) -> bool:
    return _is_public_scalar(address)


def _is_public_scalar(
    address: ipaddress.IPv4Address | ipaddress.IPv6Address,
) -> bool:
    return (
        address.is_global
        and not address.is_private
        and not address.is_loopback
        and not address.is_link_local
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_unspecified
    )


def resolve_public_addresses(
    host: str,
    port: int,
    *,
    resolver: Resolver,
    limits: HttpReadLimits,
) -> tuple[ResolvedAddress, ...]:
    """Resolve a host and reject the request if any answer is not public."""
    try:
        answers: list[ResolvedAddress] = []
        for answer in resolver(host, port):
            answers.append(answer)
            if len(answers) > limits.max_addresses:
                raise HttpReadLimitExceededError(f"DNS returned too many addresses for {host!r}")
    except OSError:
        raise HttpReadAddressRejectedError(f"DNS resolution failed for {host!r}") from None
    return _validate_resolved_addresses(host, port, answers)


def _validate_resolved_addresses(
    host: str,
    port: int,
    answers: Iterable[ResolvedAddress],
) -> tuple[ResolvedAddress, ...]:
    """Apply the public-address policy to already-collected DNS answers."""
    collected = list(answers)
    if not collected:
        raise HttpReadAddressRejectedError(f"DNS returned no addresses for {host!r}")
    validated: list[ResolvedAddress] = []
    seen: set[str] = set()
    for answer in collected:
        if answer.port != port:
            raise HttpReadAddressRejectedError(f"DNS answer port mismatch for {host!r}")
        parsed = _parse_ip(answer.ip)
        if parsed is None:
            raise HttpReadAddressRejectedError(f"DNS returned a non-numeric address for {host!r}")
        if answer.family not in (socket.AF_INET, socket.AF_INET6):
            raise HttpReadAddressRejectedError(f"DNS returned an unsupported family for {host!r}")
        if answer.family == socket.AF_INET and not isinstance(parsed, ipaddress.IPv4Address):
            raise HttpReadAddressRejectedError(f"DNS family/address mismatch for {host!r}")
        if answer.family == socket.AF_INET6 and not isinstance(parsed, ipaddress.IPv6Address):
            raise HttpReadAddressRejectedError(f"DNS family/address mismatch for {host!r}")
        if not _is_public_ip(answer.ip):
            raise HttpReadAddressRejectedError(
                f"{host!r} resolved to a non-public address; refusing mixed results"
            )
        if answer.ip in seen:
            continue
        seen.add(answer.ip)
        validated.append(answer)
    if not validated:
        raise HttpReadAddressRejectedError(f"DNS returned no usable addresses for {host!r}")
    return tuple(validated)


class _BoundedResolver:
    """Run at most one resolver call in a daemon thread, joined to the deadline.

    ``socket.getaddrinfo`` blocks in C and cannot be cancelled from outside the
    call. This wrapper therefore bounds *caller* wait with the remaining total
    budget, and refuses to start a second call while an abandoned one is still
    outstanding. A stuck call remains a daemon thread until the platform
    resolver returns; it is never joined at interpreter shutdown.
    """

    def __init__(self, resolver: Resolver) -> None:
        self._resolver = resolver
        self._lock = threading.Lock()
        self._in_flight = False

    def resolve(
        self,
        host: str,
        port: int,
        *,
        deadline: float,
        clock: Clock,
        limits: HttpReadLimits,
    ) -> tuple[ResolvedAddress, ...]:
        remaining = deadline - clock()
        if remaining <= 0:
            raise HttpReadTimeoutError("total deadline exceeded before DNS resolution")
        with self._lock:
            if self._in_flight:
                raise HttpReadTimeoutError(
                    "a DNS resolution is still in flight; refusing to start another"
                )
            self._in_flight = True
        done = threading.Event()
        outcome: dict[str, object] = {}

        def run() -> None:
            try:
                answers: list[ResolvedAddress] = []
                for answer in self._resolver(host, port):
                    answers.append(answer)
                    if len(answers) > limits.max_addresses:
                        raise HttpReadLimitExceededError(
                            f"DNS returned too many addresses for {host!r}"
                        )
                outcome["answers"] = tuple(answers)
            except BaseException as exc:  # noqa: BLE001 - re-raised on caller thread
                outcome["error"] = exc
            finally:
                with self._lock:
                    self._in_flight = False
                done.set()

        worker = threading.Thread(target=run, name="yantra-http-dns", daemon=True)
        try:
            worker.start()
        except RuntimeError:
            with self._lock:
                self._in_flight = False
            raise HttpReadTransportError("DNS resolver could not start") from None
        if not done.wait(remaining):
            raise HttpReadTimeoutError("DNS resolution exceeded the total deadline")
        error = outcome.get("error")
        if isinstance(error, BaseException):
            if isinstance(error, OSError):
                raise HttpReadAddressRejectedError(f"DNS resolution failed for {host!r}") from None
            raise error
        answers = outcome.get("answers")
        if not isinstance(answers, tuple):
            raise HttpReadAddressRejectedError(f"DNS returned no addresses for {host!r}")
        return cast(tuple[ResolvedAddress, ...], answers)


# ---------------------------------------------------------------------------
# Pinned network stream and backend.
# ---------------------------------------------------------------------------


class _DeadlineExceeded(Exception):
    pass


def _remaining(deadline: float, clock: Clock, timeout: float | None) -> float:
    remaining = deadline - clock()
    if remaining <= 0:
        raise _DeadlineExceeded
    if timeout is None:
        return remaining
    return max(min(timeout, remaining), 0.001)


class _PinnedStream(httpcore.NetworkStream):
    """A socket stream whose every read/write is bounded by one absolute deadline."""

    def __init__(
        self,
        sock: socket.socket,
        *,
        deadline: float,
        clock: Clock,
        pinned_address: tuple[str, int],
        expected_server_name: str,
        max_wire_bytes: int,
    ) -> None:
        self._sock = sock
        self._deadline = deadline
        self._clock = clock
        self._pinned_address = pinned_address
        self._expected_server_name = expected_server_name
        self._max_wire_bytes = max_wire_bytes
        self._received = 0

    def _socket_timeout(self, timeout: float | None) -> float:
        return _remaining(self._deadline, self._clock, timeout)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        try:
            self._sock.settimeout(self._socket_timeout(timeout))
            data = self._sock.recv(max_bytes)
        except _DeadlineExceeded:
            raise httpcore.ReadTimeout("total deadline exceeded") from None
        except TimeoutError:
            raise httpcore.ReadTimeout("read timed out") from None
        except OSError:
            raise httpcore.ReadError("read failed") from None
        self._received += len(data)
        if self._received > self._max_wire_bytes:
            raise httpcore.ReadError("wire byte budget exceeded")
        return data

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        if not buffer:
            return
        try:
            self._sock.settimeout(self._socket_timeout(timeout))
            self._sock.sendall(buffer)
        except _DeadlineExceeded:
            raise httpcore.WriteTimeout("total deadline exceeded") from None
        except TimeoutError:
            raise httpcore.WriteTimeout("write timed out") from None
        except OSError:
            raise httpcore.WriteError("write failed") from None

    def close(self) -> None:
        self._sock.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        if server_hostname != self._expected_server_name:
            self.close()
            raise httpcore.ConnectError("SNI does not match the approved host")
        try:
            self._sock.settimeout(self._socket_timeout(timeout))
            wrapped = ssl_context.wrap_socket(self._sock, server_hostname=server_hostname)
        except _DeadlineExceeded:
            self.close()
            raise httpcore.ConnectTimeout("total deadline exceeded") from None
        except TimeoutError:
            self.close()
            raise httpcore.ConnectTimeout("TLS handshake timed out") from None
        except ssl.SSLError:
            self.close()
            raise httpcore.ConnectError("TLS handshake failed") from None
        except OSError:
            self.close()
            raise httpcore.ConnectError("TLS handshake failed") from None
        try:
            peer = wrapped.getpeername()
        except OSError:
            wrapped.close()
            raise httpcore.ConnectError("TLS peer cannot be inspected") from None
        if _parse_ip(str(peer[0])) != _parse_ip(self._pinned_address[0]):
            wrapped.close()
            raise httpcore.ConnectError("TLS peer does not match the pinned address")
        return _PinnedStream(
            wrapped,
            deadline=self._deadline,
            clock=self._clock,
            pinned_address=self._pinned_address,
            expected_server_name=self._expected_server_name,
            max_wire_bytes=self._max_wire_bytes,
        )

    def get_extra_info(self, info: str) -> object:
        if info == "server_addr":
            return self._pinned_address
        if info == "client_addr":
            try:
                return self._sock.getsockname()
            except OSError:
                return None
        return None


class _PinnedBackend(httpcore.NetworkBackend):
    """Connects only to one validated numeric address for one approved host."""

    def __init__(
        self,
        address: ResolvedAddress,
        *,
        expected_host: str,
        deadline: float,
        clock: Clock,
        max_wire_bytes: int = _DEFAULT_MAX_WIRE_BYTES,
    ) -> None:
        self._address = address
        self._expected_host = expected_host
        self._deadline = deadline
        self._clock = clock
        self._max_wire_bytes = max_wire_bytes

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        if host != self._expected_host:
            raise httpcore.ConnectError("authority does not match the pinned host")
        if port != self._address.port:
            raise httpcore.ConnectError("port does not match the pinned address")
        try:
            effective = _remaining(self._deadline, self._clock, timeout)
        except _DeadlineExceeded:
            raise httpcore.ConnectTimeout("total deadline exceeded") from None
        sock = socket.socket(self._address.family, socket.SOCK_STREAM, socket.IPPROTO_TCP)
        try:
            sock.settimeout(effective)
            sock.connect((self._address.ip, self._address.port))
            peer = sock.getpeername()
            if _parse_ip(str(peer[0])) != _parse_ip(self._address.ip):
                raise httpcore.ConnectError("connected peer does not match the pinned address")
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except TimeoutError:
            sock.close()
            raise httpcore.ConnectTimeout("connect timed out") from None
        except httpcore.ConnectError:
            sock.close()
            raise
        except OSError:
            sock.close()
            raise httpcore.ConnectError("connect failed") from None
        return _PinnedStream(
            sock,
            deadline=self._deadline,
            clock=self._clock,
            pinned_address=(self._address.ip, self._address.port),
            expected_server_name=self._expected_host,
            max_wire_bytes=self._max_wire_bytes,
        )

    def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        raise httpcore.ConnectError("UNIX sockets are not supported")


# ---------------------------------------------------------------------------
# Internal target model.
# ---------------------------------------------------------------------------


class _CloseableIterable(Protocol):
    def __iter__(self) -> Iterator[bytes]: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class _Target:
    endpoint: HttpEndpoint
    request_target: str
    absolute_url: str


# ---------------------------------------------------------------------------
# Client.
# ---------------------------------------------------------------------------


class HttpReadClient:
    """Bounded HTTPS GET client restricted to exact approved targets."""

    def __init__(
        self,
        endpoints: Iterable[HttpEndpoint],
        *,
        limits: HttpReadLimits | None = None,
        resolver: Resolver | None = None,
        backend_factory: BackendFactory | None = None,
        clock: Clock = time.monotonic,
        ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        approved = tuple(endpoints)
        if not approved:
            raise HttpReadInvalidRequestError("at least one approved endpoint is required")
        authorities: dict[tuple[str, int], HttpEndpoint] = {}
        for endpoint in approved:
            if endpoint.authority in authorities:
                raise HttpReadInvalidRequestError("duplicate approved endpoint")
            authorities[endpoint.authority] = endpoint
        self._authorities = authorities
        self._limits = limits or HttpReadLimits()
        self._resolver = _BoundedResolver(resolver or _default_resolver)
        self._backend_factory = backend_factory or self._default_backend_factory
        self._clock = clock
        if ssl_context is not None and (
            not ssl_context.check_hostname or ssl_context.verify_mode != ssl.CERT_REQUIRED
        ):
            raise HttpReadInvalidRequestError(
                "a supplied TLS context must verify the hostname and certificate"
            )
        self._ssl_context = ssl_context or _build_ssl_context()

    @property
    def limits(self) -> HttpReadLimits:
        return self._limits

    @property
    def approved_authorities(self) -> tuple[tuple[str, int], ...]:
        return tuple(self._authorities)

    # -- public entry point -------------------------------------------------

    def read(self, url: str) -> HttpReadResult:
        """Perform one bounded GET, revalidating every redirect explicitly."""
        original = self._validate_url(url)
        deadline = self._clock() + self._limits.max_total_seconds
        current = original
        redirects = 0
        while True:
            self._check_deadline(deadline)
            answers = self._resolver.resolve(
                current.endpoint.host,
                current.endpoint.port,
                deadline=deadline,
                clock=self._clock,
                limits=self._limits,
            )
            addresses = _validate_resolved_addresses(
                current.endpoint.host, current.endpoint.port, answers
            )
            self._check_deadline(deadline)
            pinned = addresses[0]
            response = self._perform_get(current, pinned, deadline)
            location = response.location
            if response.status_code in _redirect_statuses and location is not None:
                if redirects >= self._limits.max_redirects:
                    raise HttpReadRedirectError("redirect limit exceeded")
                redirects += 1
                current = self._validate_redirect(location, current, original)
                continue
            return HttpReadResult(
                requested_url=original.absolute_url,
                final_url=current.absolute_url,
                status_code=response.status_code,
                headers=response.headers,
                content_type=response.content_type,
                body=response.body,
                sha256=hashlib.sha256(response.body).hexdigest(),
                byte_count=len(response.body),
                redirect_count=redirects,
                pinned_address=pinned.ip,
                tls_server_name=current.endpoint.host,
            )

    # -- URL validation -----------------------------------------------------

    def _validate_url(self, url: str) -> _Target:
        if not url:
            raise HttpReadInvalidRequestError("URL is empty")
        if len(url) > self._limits.max_url_length:
            raise HttpReadLimitExceededError("URL exceeds the length limit")
        for char in url:
            if char not in _ascii_printable:
                raise HttpReadTargetRejectedError(
                    "URL contains whitespace, control, or non-ASCII characters"
                )
            if char == "\\":
                raise HttpReadTargetRejectedError("URL contains a backslash")
        if "#" in url:
            raise HttpReadTargetRejectedError("URL fragments are not permitted")
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise HttpReadTargetRejectedError("URL cannot be parsed") from None
        if parsed.scheme != https_scheme:
            raise HttpReadUnsupportedError("only HTTPS URLs are permitted")
        if parsed.username is not None or parsed.password is not None:
            raise HttpReadTargetRejectedError("URL userinfo is not permitted")
        if parsed.query == "" and url.endswith("?"):
            raise HttpReadTargetRejectedError("URL has an empty query marker")
        try:
            hostname = parsed.hostname
            port = parsed.port if parsed.port is not None else _default_port
        except ValueError:
            raise HttpReadTargetRejectedError("URL authority is not valid") from None
        if not hostname:
            raise HttpReadTargetRejectedError("URL host is missing")
        host = hostname.lower()
        endpoint = self._authorities.get((host, port))
        if endpoint is None:
            raise HttpReadTargetRejectedError(f"host {host!r} is not an approved endpoint")
        request_target = self._validate_path(parsed.path, parsed.query)
        if request_target not in endpoint.approved_targets:
            raise HttpReadTargetRejectedError(
                f"path and query is not an approved target for {host!r}"
            )
        absolute = self._format_absolute(endpoint, request_target)
        return _Target(endpoint=endpoint, request_target=request_target, absolute_url=absolute)

    def _validate_path(self, path: str, query: str) -> str:
        candidate = path or "/"
        if query:
            candidate = f"{candidate}?{query}"
        return _validate_request_target(candidate, max_length=self._limits.max_url_length)

    def _validate_redirect(self, location: str, current: _Target, original: _Target) -> _Target:
        candidate = location
        if not candidate:
            raise HttpReadRedirectError("redirect is missing a location")
        if candidate != candidate.strip():
            raise HttpReadRedirectError("redirect location has surrounding whitespace")
        if "\\" in candidate or any(char not in _ascii_printable for char in candidate):
            raise HttpReadRedirectError("redirect location is ambiguous")
        joined = urljoin(current.absolute_url, candidate)
        try:
            target = self._validate_url(joined)
        except HttpReadError:
            raise HttpReadRedirectError("redirect target is not permitted") from None
        if target.endpoint.authority != original.endpoint.authority:
            raise HttpReadRedirectError("redirect changed scheme or origin")
        return target

    @staticmethod
    def _format_authority(host: str, port: int) -> str:
        display = f"[{host}]" if ":" in host else host
        if port == _default_port:
            return display
        return f"{display}:{port}"

    def _format_absolute(self, endpoint: HttpEndpoint, request_target: str) -> str:
        authority = self._format_authority(endpoint.host, endpoint.port)
        return f"https://{authority}{request_target}"

    # -- per-request transport ---------------------------------------------

    def _check_deadline(self, deadline: float) -> None:
        if self._clock() >= deadline:
            raise HttpReadTimeoutError("total deadline exceeded")

    def _extensions(self, host: str, deadline: float) -> dict[str, object]:
        remaining = max(deadline - self._clock(), 0.001)
        return {
            "sni_hostname": host,
            "timeout": {
                "connect": remaining,
                "read": remaining,
                "write": remaining,
                "pool": remaining,
            },
        }

    def _request_headers(self, host: str, port: int) -> list[tuple[bytes, bytes]]:
        # Deliberately fixed: no Authorization, Cookie, Proxy-*, or netrc content.
        authority = self._format_authority(host, port).encode("ascii")
        return [
            (b"host", authority),
            (b"accept", b"*/*"),
            (b"accept-encoding", b"identity"),
            (b"connection", b"close"),
            (b"user-agent", b"yantra-http-read/1"),
        ]

    def _perform_get(
        self, target: _Target, pinned: ResolvedAddress, deadline: float
    ) -> _RawResponse:
        host = target.endpoint.host
        host_bytes = host.encode("ascii")
        url = httpcore.URL(
            scheme=_https_port_bytes,
            host=host_bytes,
            port=target.endpoint.port,
            target=target.request_target.encode("ascii"),
        )
        backend = self._backend_factory(pinned, host, deadline)
        connection = httpcore.HTTPConnection(
            httpcore.Origin(_https_port_bytes, host_bytes, target.endpoint.port),
            ssl_context=self._ssl_context,
            keepalive_expiry=0.0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=backend,
        )
        request = httpcore.Request(
            method=b"GET",
            url=url,
            headers=self._request_headers(host, target.endpoint.port),
            content=None,
            extensions=self._extensions(host, deadline),
        )
        stream: _CloseableIterable | None = None
        try:
            response = connection.handle_request(request)
            raw_stream = cast(_CloseableIterable, response.stream)
            stream = raw_stream
            headers = self._bound_headers(response.headers)
            self._reject_encoding(headers)
            body = self._read_body(raw_stream, deadline)
            return _RawResponse(
                status_code=response.status,
                headers=headers,
                content_type=_content_type(headers),
                body=body,
                location=_header_value(headers, "location"),
            )
        except httpcore.TimeoutException:
            raise HttpReadTimeoutError("transport deadline exceeded") from None
        except httpcore.ProtocolError:
            raise HttpReadTransportError("invalid or incomplete response framing") from None
        except (httpcore.ConnectError, httpcore.ReadError, httpcore.WriteError):
            raise HttpReadTransportError("network transport failed") from None
        except httpcore.UnsupportedProtocol:
            raise HttpReadUnsupportedError("protocol is not supported") from None
        finally:
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
            connection.close()

    def _read_body(self, stream: _CloseableIterable, deadline: float) -> bytes:
        chunks: list[bytes] = []
        total = 0
        for chunk in stream:
            if self._clock() >= deadline:
                raise HttpReadTimeoutError("total deadline exceeded while reading body")
            total += len(chunk)
            if total > self._limits.max_body_bytes:
                raise HttpReadLimitExceededError("response body exceeds the byte limit")
            chunks.append(chunk)
        return b"".join(chunks)

    def _bound_headers(self, raw: list[tuple[bytes, bytes]]) -> tuple[tuple[str, str], ...]:
        if len(raw) > self._limits.max_header_count:
            raise HttpReadLimitExceededError("response header count exceeds the limit")
        total = 0
        bounded: list[tuple[str, str]] = []
        for name, value in raw:
            total += len(name) + len(value)
            if total > self._limits.max_header_bytes:
                raise HttpReadLimitExceededError("response header bytes exceed the limit")
            bounded.append((name.decode("latin-1").lower(), value.decode("latin-1")))
        return tuple(bounded)

    @staticmethod
    def _reject_encoding(headers: tuple[tuple[str, str], ...]) -> None:
        for name, value in headers:
            if name == "content-encoding" and value.strip().lower() not in ("", "identity"):
                raise HttpReadResponseRejectedError("response content encoding is not supported")

    # -- default backend ----------------------------------------------------

    def _default_backend_factory(
        self, address: ResolvedAddress, host: str, deadline: float
    ) -> httpcore.NetworkBackend:
        wire_budget = (
            self._limits.max_header_bytes + self._limits.max_body_bytes + _WIRE_OVERHEAD_BYTES
        )
        return _PinnedBackend(
            address,
            expected_host=host,
            deadline=deadline,
            clock=self._clock,
            max_wire_bytes=wire_budget,
        )


@dataclass(frozen=True)
class _RawResponse:
    status_code: int
    headers: tuple[tuple[str, str], ...]
    content_type: str | None
    body: bytes
    location: str | None


# ---------------------------------------------------------------------------
# Defaults.
# ---------------------------------------------------------------------------


def _default_resolver(host: str, port: int) -> Iterable[ResolvedAddress]:
    try:
        infos = socket.getaddrinfo(
            host,
            port,
            type=socket.SOCK_STREAM,
            proto=socket.IPPROTO_TCP,
        )
    except socket.gaierror as exc:
        raise OSError(str(exc)) from None
    return tuple(
        ResolvedAddress(family=int(info[0]), ip=str(info[4][0]), port=int(info[4][1]))
        for info in infos
    )


def _build_ssl_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.check_hostname = True
    context.verify_mode = ssl.CERT_REQUIRED
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.set_alpn_protocols(["http/1.1"])
    return context


def _header_value(headers: tuple[tuple[str, str], ...], name: str) -> str | None:
    for header_name, header_value in headers:
        if header_name == name:
            return header_value
    return None


def _content_type(headers: tuple[tuple[str, str], ...]) -> str | None:
    value = _header_value(headers, "content-type")
    if value is None:
        return None
    return value.split(";", 1)[0].strip().lower() or None


__all__ = [
    "DEFAULT_MAX_ADDRESSES",
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_MAX_HEADER_BYTES",
    "DEFAULT_MAX_HEADER_COUNT",
    "DEFAULT_MAX_REDIRECTS",
    "DEFAULT_MAX_TOTAL_SECONDS",
    "DEFAULT_MAX_URL_LENGTH",
    "HttpEndpoint",
    "HttpReadAddressRejectedError",
    "HttpReadClient",
    "HttpReadError",
    "HttpReadInvalidRequestError",
    "HttpReadLimitExceededError",
    "HttpReadPinningError",
    "HttpReadRedirectError",
    "HttpReadResponseRejectedError",
    "HttpReadResult",
    "HttpReadTargetRejectedError",
    "HttpReadTimeoutError",
    "HttpReadTransportError",
    "HttpReadUnsupportedError",
    "HttpReadLimits",
    "ResolvedAddress",
    "resolve_public_addresses",
]
