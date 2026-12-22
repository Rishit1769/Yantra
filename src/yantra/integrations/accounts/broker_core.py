"""Optional OAuth broker core logic for provider-approved web/server flows (§17.3–17.4).

This module deliberately has no FastAPI dependency and imports ``cryptography``
lazily so that ``import yantra`` and the native account flows keep working
without the optional ``broker`` extra. The broker is never required for local
use: native loopback PKCE and Microsoft device-code flows remain independent.

Core invariants:

* State tokens are HMAC-signed with a broker-only server secret, expire within
  ten minutes, are tied to ``(instance_id, owner_id, provider, operation,
  nonce)`` and are single-use server-side.
* Confidential web client credentials live only in ``SecretStr`` fields on the
  broker and are never logged, serialized into URLs or returned to hosts.
* The authorization code is exchanged server-side and the resulting token
  payload is sealed to the paired host's registered X25519 public key
  (X25519 + HKDF-SHA256 + ChaCha20Poly1305, AAD = ``instance|owner|state id``).
* Handoff records are retrievable exactly once by the authenticated instance
  and are deleted on retrieval. Codes and plaintext tokens are never stored.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import importlib
import json
import logging
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, Protocol, cast
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator

from yantra.core.errors import YantraError

logger = logging.getLogger(__name__)

_MAX_STATE_TTL = timedelta(minutes=10)
_MAX_HANDOFF_TTL = timedelta(minutes=10)
_DEFAULT_STATE_TTL = timedelta(minutes=10)
_DEFAULT_HANDOFF_TTL = timedelta(minutes=5)
_HKDF_INFO = b"yantra-oauth-broker-handoff-v1"


class BrokerError(YantraError):
    """Base error for optional OAuth broker failures."""

    code = "oauth_broker_error"


class BrokerConfigurationError(BrokerError, ValueError):
    """Broker configuration failed validation (for example non-HTTPS base URL)."""

    code = "oauth_broker_configuration_error"


class BrokerStateError(BrokerError):
    """Broker state token was malformed, unknown or tampered with."""

    code = "oauth_broker_state_invalid"


class BrokerStateExpiredError(BrokerError):
    """Broker state token expired before the callback arrived."""

    code = "oauth_broker_state_expired"


class BrokerStateReusedError(BrokerError):
    """Broker state token was already consumed (single-use)."""

    code = "oauth_broker_state_consumed"


class BrokerProviderMismatchError(BrokerError):
    """State token provider did not match the expected provider."""

    code = "oauth_broker_provider_mismatch"


class BrokerRedirectMismatchError(BrokerError):
    """Callback redirect did not exactly match the registered redirect URI."""

    code = "oauth_broker_redirect_mismatch"


class BrokerConsentDeniedError(BrokerError):
    """User denied consent at the provider."""

    code = "oauth_broker_consent_denied"


class BrokerAuthorizationError(BrokerError):
    """Provider returned an authorization error or omitted the code."""

    code = "oauth_broker_authorization_failed"


class BrokerTokenExchangeError(BrokerError):
    """Server-side authorization-code exchange failed."""

    code = "oauth_broker_token_exchange_failed"


class BrokerHandoffError(BrokerError):
    """Handoff could not be produced, stored or retrieved."""

    code = "oauth_broker_handoff_failed"


class BrokerHandoffKeyError(BrokerHandoffError):
    """Host has no registered broker handoff public key."""

    code = "oauth_broker_host_key_missing"


class BrokerHandoffOpenError(BrokerHandoffError):
    """Sealed handoff could not be authenticated or decrypted for this host."""

    code = "oauth_broker_handoff_open_failed"


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _validate_https_url(value: str, label: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError(f"{label} must be an HTTPS URL without credentials or fragment")
    return value


def _validate_https_base_url(value: str) -> str:
    _validate_https_url(value, "public_base_url")
    if value.endswith("/") or "?" in value:
        raise ValueError("public_base_url must not end with a slash or contain a query")
    return value


def _validate_https_redirect(value: str) -> str:
    _validate_https_url(value, "redirect_uri")
    parsed = urlsplit(value)
    if parsed.query:
        raise ValueError("redirect_uri must not contain a query string")
    return value


def _validate_binding_label(value: str, label: str) -> str:
    if not value or value.strip() != value:
        raise BrokerConfigurationError(f"{label} must be a non-empty trimmed value")
    if "|" in value or any(ord(ch) < 32 for ch in value):
        raise BrokerConfigurationError(f"{label} contains forbidden characters")
    return value


def _validate_secret(secret: SecretStr, label: str) -> SecretStr:
    if not secret.get_secret_value():
        raise ValueError(f"{label} must not be empty")
    return secret


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str, label: str) -> bytes:
    try:
        padded = value + "=" * (-len(value) % 4)
        return base64.urlsafe_b64decode(padded.encode("ascii"))
    except (ValueError, UnicodeError, binascii.Error) as exc:
        raise BrokerStateError(f"{label} is not valid base64url") from exc


class BrokerProviderConfig(BaseModel):
    """Confidential web-client registration for one provider.

    Broker registrations are web/server clients distinct from native/device
    public-client registrations and are not interchangeable.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: Literal["google", "microsoft"]
    mode: Literal["web"] = "web"
    client_id: str = Field(min_length=1)
    client_secret: SecretStr
    authorization_endpoint: str
    token_endpoint: str
    redirect_uri: str
    scopes: tuple[str, ...] = ()
    issuer: str | None = None

    @field_validator("authorization_endpoint", "token_endpoint")
    @classmethod
    def _check_endpoints(cls, value: str) -> str:
        return _validate_https_url(value, "provider endpoint")

    @field_validator("redirect_uri")
    @classmethod
    def _check_redirect(cls, value: str) -> str:
        return _validate_https_redirect(value)

    @field_validator("issuer")
    @classmethod
    def _check_issuer(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_https_url(value, "issuer")

    @field_validator("client_secret")
    @classmethod
    def _check_secret(cls, value: SecretStr) -> SecretStr:
        return _validate_secret(value, "client_secret")


class BrokerConfig(BaseModel):
    """Broker deployment configuration; credentials are broker-only secrets."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    public_base_url: str
    callback_path: str = "/v1/callback"
    providers: dict[str, BrokerProviderConfig]
    handoff_ttl: timedelta = _DEFAULT_HANDOFF_TTL

    @field_validator("public_base_url")
    @classmethod
    def _check_public_base_url(cls, value: str) -> str:
        return _validate_https_base_url(value)

    @field_validator("callback_path")
    @classmethod
    def _check_callback_path(cls, value: str) -> str:
        if not value.startswith("/") or value.startswith("//") or "?" in value or "#" in value:
            raise ValueError("callback_path must be an absolute path without query or fragment")
        return value

    @field_validator("handoff_ttl")
    @classmethod
    def _check_handoff_ttl(cls, value: timedelta) -> timedelta:
        if value <= timedelta(0) or value > _MAX_HANDOFF_TTL:
            raise ValueError("handoff_ttl must be positive and at most 10 minutes")
        return value

    @field_validator("providers")
    @classmethod
    def _check_providers(
        cls, value: dict[str, BrokerProviderConfig]
    ) -> dict[str, BrokerProviderConfig]:
        if not value:
            raise ValueError("at least one provider registration is required")
        for key, provider in value.items():
            if key != provider.provider:
                raise ValueError("provider map key must match provider registration")
        return value

    @model_validator(mode="after")
    def _check_registered_redirects(self) -> BrokerConfig:
        expected = f"{self.public_base_url}{self.callback_path}"
        for provider in self.providers.values():
            if provider.redirect_uri != expected:
                raise ValueError(
                    "provider redirect_uri must exactly equal public_base_url + callback_path"
                )
        return self

    def provider(self, provider: str) -> BrokerProviderConfig:
        configured = self.providers.get(provider)
        if configured is None:
            raise BrokerConfigurationError(f"provider {provider!r} is not configured")
        return configured

    @property
    def callback_url(self) -> str:
        return f"{self.public_base_url}{self.callback_path}"


class BrokerIdentity(BaseModel):
    """Authenticated broker instance and owner identity."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)

    @field_validator("instance_id", "owner_id")
    @classmethod
    def _check_labels(cls, value: str) -> str:
        return _validate_binding_label(value, "identity")


class InstanceAuthenticator(Protocol):
    """Injected verification of the instance-presented authentication header."""

    def authenticate(self, authorization: str | None) -> Any: ...


class BrokerState(BaseModel):
    """Validated broker state bound to the authenticated instance and owner."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    provider: Literal["google", "microsoft"]
    operation: str = Field(min_length=1)
    nonce: str = Field(min_length=1)
    redirect_uri: str = Field(min_length=1)
    scopes: tuple[str, ...] = ()
    expires_at: datetime


class IssuedState(BaseModel):
    """Signed expiring state returned to the authenticated instance."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    state_token: str = Field(min_length=1)
    state_id: str = Field(min_length=1)
    nonce: str = Field(min_length=1)
    redirect_uri: str = Field(min_length=1)
    scopes: tuple[str, ...] = ()
    expires_at: datetime


@dataclass
class _StateRecord:
    state: BrokerState
    state_token: str
    consumed: bool = False


class BrokerStateStore:
    """Server-side single-use state store with HMAC-signed expiring tokens."""

    def __init__(
        self,
        secret: SecretStr,
        *,
        ttl: timedelta = _DEFAULT_STATE_TTL,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        secret_bytes = secret.get_secret_value().encode("utf-8")
        if len(secret_bytes) < 32:
            raise BrokerConfigurationError("broker state secret must be at least 32 bytes")
        if ttl <= timedelta(0) or ttl > _MAX_STATE_TTL:
            raise BrokerConfigurationError(
                "broker state ttl must be positive and at most 10 minutes"
            )
        self._secret = secret
        self._ttl = ttl
        self._clock = clock if clock is not None else _utc_now
        self._records: dict[str, _StateRecord] = {}

    def _sign(self, payload: bytes) -> bytes:
        return hmac.new(
            self._secret.get_secret_value().encode("utf-8"), payload, hashlib.sha256
        ).digest()

    def _purge_expired(self, now: datetime) -> None:
        expired = [
            state_id
            for state_id, record in self._records.items()
            if now >= _aware(record.state.expires_at)
        ]
        for state_id in expired:
            self._records.pop(state_id, None)

    def issue(
        self,
        *,
        instance_id: str,
        owner_id: str,
        provider: Literal["google", "microsoft"],
        operation: str,
        redirect_uri: str,
        scopes: tuple[str, ...] = (),
        nonce: str | None = None,
    ) -> IssuedState:
        """Issue a signed, expiring, single-use state bound to the caller."""
        instance = _validate_binding_label(instance_id, "instance_id")
        owner = _validate_binding_label(owner_id, "owner_id")
        op = _validate_binding_label(operation, "operation")
        issued_nonce = nonce if nonce is not None else secrets.token_urlsafe(24)
        _validate_binding_label(issued_nonce, "nonce")
        now = _aware(self._clock())
        self._purge_expired(now)
        expires_at = now + self._ttl
        state_id = secrets.token_urlsafe(18)
        state = BrokerState(
            state_id=state_id,
            instance_id=instance,
            owner_id=owner,
            provider=provider,
            operation=op,
            nonce=issued_nonce,
            redirect_uri=redirect_uri,
            scopes=scopes,
            expires_at=expires_at,
        )
        claims = {
            "sid": state_id,
            "iid": instance,
            "oid": owner,
            "prv": provider,
            "op": op,
            "nonce": issued_nonce,
            "exp": int(expires_at.timestamp()),
        }
        encoded = _b64url_encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        signature = _b64url_encode(self._sign(encoded.encode("ascii")))
        state_token = f"{encoded}.{signature}"
        self._records[state_id] = _StateRecord(state=state, state_token=state_token)
        return IssuedState(
            state_token=state_token,
            state_id=state_id,
            nonce=issued_nonce,
            redirect_uri=redirect_uri,
            scopes=scopes,
            expires_at=expires_at,
        )

    def _decode_claims(self, state_token: str) -> dict[str, Any]:
        parts = state_token.split(".")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise BrokerStateError("state token is malformed")
        encoded, signature = parts
        expected_signature = _b64url_encode(self._sign(encoded.encode("ascii")))
        if not hmac.compare_digest(signature.encode("ascii"), expected_signature.encode("ascii")):
            raise BrokerStateError("state token signature is invalid")
        try:
            decoded: Any = json.loads(_b64url_decode(encoded, "state token").decode("utf-8"))
        except (ValueError, UnicodeError) as exc:
            raise BrokerStateError("state token payload is malformed") from exc
        if not isinstance(decoded, dict):
            raise BrokerStateError("state token payload is malformed")
        return cast(dict[str, Any], decoded)

    def validate(
        self,
        state_token: str,
        *,
        provider: str | None = None,
        redirect_uri: str | None = None,
    ) -> BrokerState:
        """Validate signature, expiry, single-use, provider and redirect."""
        claims = self._decode_claims(state_token)
        state_id = claims.get("sid")
        if not isinstance(state_id, str) or not state_id:
            raise BrokerStateError("state token is missing its identifier")
        now = _aware(self._clock())
        try:
            bound_expires = int(claims["exp"])
        except (KeyError, TypeError, ValueError) as exc:
            raise BrokerStateError("state token expiry is invalid") from exc
        if now.timestamp() >= bound_expires:
            self._records.pop(state_id, None)
            raise BrokerStateExpiredError("broker state expired")
        record = self._records.get(state_id)
        if record is None:
            raise BrokerStateError("state token is not recognized")
        state = record.state
        if not hmac.compare_digest(record.state_token.encode("utf-8"), state_token.encode("utf-8")):
            raise BrokerStateError("state token did not match the issued token")
        if bound_expires != int(state.expires_at.timestamp()):
            raise BrokerStateError("state token expiry did not match the issued state")
        if (
            claims.get("iid") != state.instance_id
            or claims.get("oid") != state.owner_id
            or claims.get("prv") != state.provider
            or claims.get("op") != state.operation
            or claims.get("nonce") != state.nonce
        ):
            raise BrokerStateError("state token claims did not match the issued state")
        if now >= state.expires_at:
            self._records.pop(state_id, None)
            raise BrokerStateExpiredError("broker state expired")
        if record.consumed:
            raise BrokerStateReusedError("broker state was already used")
        if provider is not None and provider != state.provider:
            raise BrokerProviderMismatchError("broker state provider mismatch")
        if redirect_uri is not None and redirect_uri != state.redirect_uri:
            raise BrokerRedirectMismatchError("broker state redirect mismatch")
        self._purge_expired(now)
        record.consumed = True
        return state

    def pending_count(self) -> int:
        """Count of outstanding state records (consumed or not) still retained."""
        return len(self._records)


class HostKeyRegistry:
    """Registered X25519 public keys for paired broker instances."""

    def __init__(self) -> None:
        self._keys: dict[str, bytes] = {}

    def register(self, instance_id: str, public_key: bytes) -> None:
        _validate_binding_label(instance_id, "instance_id")
        if len(public_key) != 32:
            raise ValueError("host public key must be 32 raw X25519 bytes")
        self._keys[instance_id] = bytes(public_key)

    def public_key_for(self, instance_id: str) -> bytes:
        key = self._keys.get(instance_id)
        if key is None:
            raise BrokerHandoffKeyError("host has no registered broker handoff public key")
        return key


class HandoffPayload(BaseModel):
    """Opened token handoff; secret fields are ``SecretStr`` and never logged."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    instance_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    state_id: str = Field(min_length=1)
    provider: Literal["google", "microsoft"]
    operation: str = Field(min_length=1)
    nonce: str = Field(min_length=1)
    access_token: SecretStr
    refresh_token: SecretStr | None = None
    id_token: SecretStr | None = None
    token_type: str = "Bearer"
    scope: str | None = None
    expires_at: datetime | None = None


class HandoffRecord(BaseModel):
    """One-time sealed handoff retained server-side until retrieved."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handoff_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    provider: Literal["google", "microsoft"]
    operation: str = Field(min_length=1)
    sealed: str = Field(min_length=1)
    created_at: datetime
    expires_at: datetime

    def receipt(self) -> HandoffReceipt:
        return HandoffReceipt(
            handoff_id=self.handoff_id,
            instance_id=self.instance_id,
            owner_id=self.owner_id,
            provider=self.provider,
            operation=self.operation,
            expires_at=self.expires_at,
        )


class HandoffReceipt(BaseModel):
    """Callback result without the sealed token material."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handoff_id: str = Field(min_length=1)
    instance_id: str = Field(min_length=1)
    owner_id: str = Field(min_length=1)
    provider: Literal["google", "microsoft"]
    operation: str = Field(min_length=1)
    expires_at: datetime


class HandoffStore(Protocol):
    """Storage port for one-time sealed handoffs (in-memory default)."""

    def put(self, record: HandoffRecord) -> None: ...

    def retrieve_once(
        self, handoff_id: str, *, instance_id: str, owner_id: str
    ) -> HandoffRecord | None: ...


class InMemoryHandoffStore:
    """In-memory single-use handoff store with expiry; never persisted."""

    def __init__(self, *, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock if clock is not None else _utc_now
        self._records: dict[str, HandoffRecord] = {}

    def _purge_expired(self, now: datetime) -> None:
        expired = [
            handoff_id
            for handoff_id, record in self._records.items()
            if now >= _aware(record.expires_at)
        ]
        for handoff_id in expired:
            self._records.pop(handoff_id, None)

    def put(self, record: HandoffRecord) -> None:
        now = _aware(self._clock())
        if now >= _aware(record.expires_at):
            raise BrokerHandoffError("handoff record is already expired")
        self._purge_expired(now)
        if record.handoff_id in self._records:
            raise BrokerHandoffError("handoff identifier collision")
        self._records[record.handoff_id] = record

    def retrieve_once(
        self, handoff_id: str, *, instance_id: str, owner_id: str
    ) -> HandoffRecord | None:
        now = _aware(self._clock())
        self._purge_expired(now)
        record = self._records.get(handoff_id)
        if record is None:
            return None
        if record.instance_id != instance_id or record.owner_id != owner_id:
            return None
        self._records.pop(handoff_id, None)
        return record

    def pending_count(self) -> int:
        return len(self._records)


def _crypto_modules() -> tuple[Any, Any, Any, Any, Any]:
    """Lazily import cryptography primitives (optional ``broker`` extra)."""
    try:
        serialization: Any = importlib.import_module("cryptography.hazmat.primitives.serialization")
        x25519: Any = importlib.import_module("cryptography.hazmat.primitives.asymmetric.x25519")
        hkdf_mod: Any = importlib.import_module("cryptography.hazmat.primitives.kdf.hkdf")
        aead_mod: Any = importlib.import_module("cryptography.hazmat.primitives.ciphers.aead")
        hashes: Any = importlib.import_module("cryptography.hazmat.primitives.hashes")
    except ImportError as exc:
        raise BrokerConfigurationError(
            "install the yantra[broker] extra to use the OAuth broker"
        ) from exc
    return serialization, x25519, hkdf_mod, aead_mod, hashes


def generate_host_keypair() -> tuple[bytes, bytes]:
    """Generate a raw X25519 host keypair ``(private_bytes, public_bytes)``."""
    serialization, x25519, _hkdf, _aead, _hashes = _crypto_modules()
    private_key = x25519.X25519PrivateKey.generate()
    private_bytes: bytes = private_key.private_bytes(
        serialization.Encoding.Raw,
        serialization.PrivateFormat.Raw,
        serialization.NoEncryption(),
    )
    public_bytes: bytes = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return private_bytes, public_bytes


def public_key_from_private(private_key_bytes: bytes) -> bytes:
    """Derive the raw X25519 public key from a raw private key."""
    serialization, x25519, _hkdf, _aead, _hashes = _crypto_modules()
    if len(private_key_bytes) != 32:
        raise ValueError("host private key must be 32 raw X25519 bytes")
    private_key = x25519.X25519PrivateKey.from_private_bytes(private_key_bytes)
    public_bytes: bytes = private_key.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    return public_bytes


def _handoff_aad(instance_id: str, owner_id: str, state_id: str) -> bytes:
    return f"{instance_id}|{owner_id}|{state_id}".encode()


def _payload_to_plain(payload: HandoffPayload) -> dict[str, Any]:
    plain: dict[str, Any] = {
        "instance_id": payload.instance_id,
        "owner_id": payload.owner_id,
        "state_id": payload.state_id,
        "provider": payload.provider,
        "operation": payload.operation,
        "nonce": payload.nonce,
        "access_token": payload.access_token.get_secret_value(),
        "token_type": payload.token_type,
        "scope": payload.scope,
        "expires_at": payload.expires_at.isoformat() if payload.expires_at is not None else None,
    }
    if payload.refresh_token is not None:
        plain["refresh_token"] = payload.refresh_token.get_secret_value()
    if payload.id_token is not None:
        plain["id_token"] = payload.id_token.get_secret_value()
    return plain


def _payload_from_plain(plain: Mapping[str, Any]) -> HandoffPayload:
    def optional_secret(name: str) -> SecretStr | None:
        value = plain.get(name)
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise BrokerHandoffOpenError("sealed handoff payload is malformed")
        return SecretStr(value)

    access = plain.get("access_token")
    expires_raw = plain.get("expires_at")
    expires_at = datetime.fromisoformat(expires_raw) if isinstance(expires_raw, str) else None
    if not isinstance(access, str) or not access:
        raise BrokerHandoffOpenError("sealed handoff payload is malformed")
    provider = plain.get("provider")
    if provider not in ("google", "microsoft"):
        raise BrokerHandoffOpenError("sealed handoff payload is malformed")
    try:
        return HandoffPayload(
            instance_id=cast(str, plain["instance_id"]),
            owner_id=cast(str, plain["owner_id"]),
            state_id=cast(str, plain["state_id"]),
            provider=provider,
            operation=cast(str, plain["operation"]),
            nonce=cast(str, plain["nonce"]),
            access_token=SecretStr(access),
            refresh_token=optional_secret("refresh_token"),
            id_token=optional_secret("id_token"),
            token_type=cast(str, plain.get("token_type") or "Bearer"),
            scope=cast(str | None, plain.get("scope")),
            expires_at=expires_at,
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise BrokerHandoffOpenError("sealed handoff payload is malformed") from exc


def _seal_handoff(
    payload: HandoffPayload,
    host_public_key: bytes,
    *,
    instance_id: str,
    owner_id: str,
    state_id: str,
) -> str:
    serialization, x25519, hkdf_mod, aead_mod, hashes = _crypto_modules()
    try:
        host_key = x25519.X25519PublicKey.from_public_bytes(host_public_key)
    except ValueError as exc:
        raise BrokerHandoffKeyError("registered host public key is invalid") from exc
    ephemeral = x25519.X25519PrivateKey.generate()
    shared = ephemeral.exchange(host_key)
    derived = hkdf_mod.HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=None,
        info=_HKDF_INFO,
    ).derive(shared)
    nonce = secrets.token_bytes(12)
    plaintext = json.dumps(_payload_to_plain(payload), separators=(",", ":")).encode("utf-8")
    aad = _handoff_aad(instance_id, owner_id, state_id)
    ciphertext = aead_mod.ChaCha20Poly1305(derived).encrypt(nonce, plaintext, aad)
    ephemeral_public: bytes = ephemeral.public_key().public_bytes(
        serialization.Encoding.Raw,
        serialization.PublicFormat.Raw,
    )
    envelope = {
        "v": 1,
        "sid": state_id,
        "epk": _b64url_encode(ephemeral_public),
        "n": _b64url_encode(nonce),
        "ct": _b64url_encode(cast(bytes, ciphertext)),
    }
    return _b64url_encode(json.dumps(envelope, separators=(",", ":")).encode("utf-8"))


def open_handoff(
    sealed: str,
    host_private_key: bytes,
    expected_instance: str,
    expected_owner: str,
) -> HandoffPayload:
    """Open a sealed handoff for the paired host using its registered key and AAD."""
    serialization, x25519, hkdf_mod, aead_mod, hashes = _crypto_modules()
    _ = serialization
    if len(host_private_key) != 32:
        raise BrokerHandoffOpenError("host private key is invalid")
    try:
        decoded_env: Any = json.loads(_b64url_decode(sealed, "sealed handoff").decode("utf-8"))
    except (BrokerStateError, ValueError, UnicodeError) as exc:
        raise BrokerHandoffOpenError("sealed handoff is malformed") from exc
    if not isinstance(decoded_env, dict):
        raise BrokerHandoffOpenError("sealed handoff is malformed")
    envelope = cast(dict[str, Any], decoded_env)
    if envelope.get("v") != 1:
        raise BrokerHandoffOpenError("sealed handoff version is unsupported")
    state_id = envelope.get("sid")
    epk_raw = envelope.get("epk")
    nonce_raw = envelope.get("n")
    ciphertext_raw = envelope.get("ct")
    if not all(
        isinstance(value, str) and value for value in (state_id, epk_raw, nonce_raw, ciphertext_raw)
    ):
        raise BrokerHandoffOpenError("sealed handoff is incomplete")
    state_id_str = cast(str, state_id)
    try:
        ephemeral_key = x25519.X25519PublicKey.from_public_bytes(
            _b64url_decode(cast(str, epk_raw), "ephemeral key")
        )
        host_key = x25519.X25519PrivateKey.from_private_bytes(host_private_key)
        shared = host_key.exchange(ephemeral_key)
        derived = hkdf_mod.HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=None,
            info=_HKDF_INFO,
        ).derive(shared)
        nonce = _b64url_decode(cast(str, nonce_raw), "nonce")
        ciphertext = _b64url_decode(cast(str, ciphertext_raw), "ciphertext")
        aad = _handoff_aad(expected_instance, expected_owner, state_id_str)
        plaintext: bytes = aead_mod.ChaCha20Poly1305(derived).decrypt(nonce, ciphertext, aad)
    except BrokerStateError as exc:
        raise BrokerHandoffOpenError("sealed handoff is malformed") from exc
    except Exception as exc:
        raise BrokerHandoffOpenError("sealed handoff could not be opened") from exc
    try:
        decoded_plain: Any = json.loads(plaintext.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise BrokerHandoffOpenError("sealed handoff payload is malformed") from exc
    if not isinstance(decoded_plain, dict):
        raise BrokerHandoffOpenError("sealed handoff payload is malformed")
    payload = _payload_from_plain(cast(Mapping[str, Any], decoded_plain))
    if (
        payload.instance_id != expected_instance
        or payload.owner_id != expected_owner
        or payload.state_id != state_id_str
    ):
        raise BrokerHandoffOpenError("sealed handoff binding mismatched")
    return payload


def _parse_json_object(response: httpx.Response) -> dict[str, Any]:
    try:
        decoded: Any = json.loads(response.content.decode("utf-8"))
    except (ValueError, UnicodeError) as exc:
        raise BrokerTokenExchangeError("provider token response is malformed") from exc
    if not isinstance(decoded, dict):
        raise BrokerTokenExchangeError("provider token response is malformed")
    return cast(dict[str, Any], decoded)


def _optional_oauth_string(payload: Mapping[str, Any], name: str) -> str | None:
    value = payload.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise BrokerTokenExchangeError(f"provider token response field {name} is invalid")
    return value


class BrokerCallback:
    """Validates provider callbacks, exchanges codes server-side and seals tokens."""

    def __init__(
        self,
        config: BrokerConfig,
        state_store: BrokerStateStore,
        handoff_store: HandoffStore,
        host_keys: HostKeyRegistry,
        http: httpx.AsyncClient,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not config.public_base_url.startswith("https://"):
            raise BrokerConfigurationError("broker public_base_url must use HTTPS")
        self._config = config
        self._states = state_store
        self._handoffs = handoff_store
        self._host_keys = host_keys
        self._http = http
        self._clock = clock if clock is not None else _utc_now

    async def handle(
        self,
        params: Mapping[str, str],
        *,
        redirect_uri: str | None = None,
    ) -> HandoffReceipt:
        """Validate callback state and exchange the code for a sealed handoff."""
        state_token = params.get("state")
        if not isinstance(state_token, str) or not state_token:
            raise BrokerStateError("callback is missing state")
        state = self._states.validate(
            state_token,
            redirect_uri=redirect_uri,
        )
        provider_config = self._config.provider(state.provider)
        if state.redirect_uri != provider_config.redirect_uri:
            raise BrokerRedirectMismatchError("callback redirect did not match registered redirect")
        if redirect_uri is not None and redirect_uri != provider_config.redirect_uri:
            raise BrokerRedirectMismatchError("callback redirect did not match registered redirect")

        provider_error = params.get("error")
        if provider_error is not None:
            if provider_error == "access_denied":
                raise BrokerConsentDeniedError("provider authorization was denied")
            raise BrokerAuthorizationError("provider authorization failed")
        code = params.get("code")
        if not isinstance(code, str) or not code:
            raise BrokerAuthorizationError("callback is missing the authorization code")

        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": provider_config.redirect_uri,
            "client_id": provider_config.client_id,
            "client_secret": provider_config.client_secret.get_secret_value(),
        }
        try:
            response = await self._http.post(
                provider_config.token_endpoint,
                data=form,
                headers={"Accept": "application/json"},
            )
        except httpx.HTTPError as exc:
            raise BrokerTokenExchangeError("provider token exchange request failed") from exc
        payload = _parse_json_object(response)
        if "error" in payload:
            if payload.get("error") == "invalid_grant":
                raise BrokerConsentDeniedError("provider rejected the authorization code")
            raise BrokerTokenExchangeError("provider token exchange returned an error")
        if response.status_code != 200:
            raise BrokerTokenExchangeError(
                f"provider token exchange failed with status {response.status_code}"
            )

        access_token = _optional_oauth_string(payload, "access_token")
        if access_token is None:
            raise BrokerTokenExchangeError("provider token response is missing access_token")
        refresh_token = _optional_oauth_string(payload, "refresh_token")
        id_token = _optional_oauth_string(payload, "id_token")
        token_type = _optional_oauth_string(payload, "token_type") or "Bearer"
        scope = _optional_oauth_string(payload, "scope")
        now = _aware(self._clock())
        expires_at: datetime | None = None
        expires_in = payload.get("expires_in")
        if isinstance(expires_in, (int, float)) and not isinstance(expires_in, bool):
            if expires_in > 0:
                expires_at = now + timedelta(seconds=float(expires_in))
        host_public_key = self._host_keys.public_key_for(state.instance_id)
        handoff_payload = HandoffPayload(
            instance_id=state.instance_id,
            owner_id=state.owner_id,
            state_id=state.state_id,
            provider=state.provider,
            operation=state.operation,
            nonce=state.nonce,
            access_token=SecretStr(access_token),
            refresh_token=SecretStr(refresh_token) if refresh_token is not None else None,
            id_token=SecretStr(id_token) if id_token is not None else None,
            token_type=token_type,
            scope=scope,
            expires_at=expires_at,
        )
        sealed = _seal_handoff(
            handoff_payload,
            host_public_key,
            instance_id=state.instance_id,
            owner_id=state.owner_id,
            state_id=state.state_id,
        )
        record = HandoffRecord(
            handoff_id=state.state_id,
            instance_id=state.instance_id,
            owner_id=state.owner_id,
            provider=state.provider,
            operation=state.operation,
            sealed=sealed,
            created_at=now,
            expires_at=now + self._config.handoff_ttl,
        )
        self._handoffs.put(record)
        logger.info(
            "oauth broker handoff created handoff_id=%s provider=%s state_id=%s",
            record.handoff_id,
            record.provider,
            state.state_id,
        )
        return record.receipt()
