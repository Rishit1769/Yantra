"""Optional FastAPI OAuth broker service for provider-approved web flows (§17.3–17.4).

The broker is an optional deployment component (``yantra[broker]`` extra). It
is never required for local/native agent use. HTTPS termination is the
deployment's responsibility; this app refuses to start unless
``config.public_base_url`` is HTTPS.

Routes:

* ``POST /v1/authorize`` — authenticated instance requests a signed expiring
  provider authorization URL bound to its identity and operation.
* ``GET /v1/callback`` — provider redirect endpoint returning only a static
  HTML page; codes and tokens never appear in URLs, bodies or logs.
* ``POST /v1/handoff`` — authenticated instance retrieves its single sealed
  handoff once; the record is deleted on retrieval.
"""

from __future__ import annotations

import importlib
import inspect
import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, Literal, cast
from urllib.parse import urlencode, urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .broker_core import (
    BrokerCallback,
    BrokerConfig,
    BrokerConfigurationError,
    BrokerError,
    BrokerIdentity,
    BrokerStateStore,
    HandoffReceipt,
    HandoffStore,
    HostKeyRegistry,
    InstanceAuthenticator,
)
from .policy import ConnectorPolicyError, ProviderDataPolicy

logger = logging.getLogger(__name__)

try:  # pragma: no cover - exercised only without the optional extra
    _fastapi: Any = importlib.import_module("fastapi")
    _fastapi_responses: Any = importlib.import_module("fastapi.responses")
except ImportError as exc:  # pragma: no cover
    raise ImportError(
        "install the yantra[broker] extra to use the optional OAuth broker app"
    ) from exc

FastAPI: Any = _fastapi.FastAPI
Request: Any = _fastapi.Request
HTMLResponse: Any = _fastapi_responses.HTMLResponse
JSONResponse: Any = _fastapi_responses.JSONResponse

_CALLBACK_SUCCESS_PAGE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>YANTRA</title></head>"
    "<body><p>Authorization complete. You can close this window and return to "
    "YANTRA.</p></body></html>"
)
_CALLBACK_ERROR_PAGE = (
    "<!doctype html><html><head><meta charset='utf-8'><title>YANTRA</title></head>"
    "<body><p>Authorization could not be completed. Return to YANTRA and try "
    "again.</p></body></html>"
)


class AuthorizeRequest(BaseModel):
    """Authenticated instance authorization request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    provider: Literal["google", "microsoft"]
    operation: str = Field(min_length=1)
    nonce: str | None = None
    scopes: tuple[str, ...] | None = None


class HandoffRequest(BaseModel):
    """Authenticated instance handoff retrieval request."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    handoff_id: str = Field(min_length=1)


async def _authenticate(
    authenticator: InstanceAuthenticator, authorization: str | None
) -> BrokerIdentity | None:
    if authorization is None or not authorization.strip():
        return None
    try:
        result: Any = authenticator.authenticate(authorization)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, BrokerIdentity):
            return result
        return BrokerIdentity.model_validate(result)
    except Exception:
        return None


async def _json_object(request: Any) -> dict[str, Any] | None:
    try:
        decoded: Any = await request.json()
    except Exception:
        return None
    if not isinstance(decoded, dict):
        return None
    return cast(dict[str, Any], decoded)


def _validate_public_base_url(config: BrokerConfig) -> None:
    parsed = urlsplit(config.public_base_url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise BrokerConfigurationError("broker public_base_url must use HTTPS")


def create_broker_app(
    config: BrokerConfig,
    store: BrokerStateStore,
    *,
    host_keys: HostKeyRegistry,
    handoffs: HandoffStore,
    authenticator: InstanceAuthenticator,
    http: Any,
    clock: Callable[[], datetime] | None = None,
) -> Any:
    """Build the optional FastAPI broker application around injected ports."""
    if not config.public_base_url.startswith("https://"):
        raise BrokerConfigurationError("broker public_base_url must use HTTPS")
    _validate_public_base_url(config)
    callback_handler = BrokerCallback(
        config,
        store,
        handoffs,
        host_keys,
        http,
        clock=clock,
    )
    policy = ProviderDataPolicy()
    app = FastAPI(title="YANTRA OAuth Broker", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.broker_config = config
    app.state.broker_states = store
    app.state.broker_handoffs = handoffs
    app.state.broker_host_keys = host_keys

    def _register(method: str, path: str, handler: Any) -> None:
        # FastAPI injects Starlette's Request by annotation identity; bind the
        # runtime Request class here so this module type-checks without the
        # optional dependency installed.
        handler.__annotations__ = {"request": Request, "return": Any}
        app.add_api_route(path, handler, methods=[method])

    async def authorize(request: Any) -> Any:
        identity = await _authenticate(authenticator, request.headers.get("authorization"))
        if identity is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        body = await _json_object(request)
        if body is None:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        try:
            payload = AuthorizeRequest.model_validate(body)
        except ValidationError:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        provider_config = config.providers.get(payload.provider)
        if provider_config is None:
            return JSONResponse({"error": "provider_not_configured"}, status_code=400)
        requested = payload.scopes if payload.scopes is not None else provider_config.scopes
        try:
            scopes = policy.validate_requested_scopes(payload.provider, requested)
        except (ConnectorPolicyError, ValueError):
            return JSONResponse({"error": "scope_not_allowed"}, status_code=400)
        if not set(scopes) <= set(provider_config.scopes):
            return JSONResponse({"error": "scope_not_allowed"}, status_code=400)
        try:
            issued = store.issue(
                instance_id=identity.instance_id,
                owner_id=identity.owner_id,
                provider=payload.provider,
                operation=payload.operation,
                redirect_uri=provider_config.redirect_uri,
                scopes=scopes,
                nonce=payload.nonce,
            )
        except BrokerError:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        params: dict[str, str] = {
            "response_type": "code",
            "client_id": provider_config.client_id,
            "redirect_uri": provider_config.redirect_uri,
            "scope": " ".join(scopes),
            "state": issued.state_token,
            "nonce": issued.nonce,
        }
        if payload.provider == "google":
            params["access_type"] = "offline"
            params["prompt"] = "consent"
        authorization_url = f"{provider_config.authorization_endpoint}?{urlencode(params)}"
        logger.info(
            "oauth broker authorization issued provider=%s state_id=%s",
            payload.provider,
            issued.state_id,
        )
        return JSONResponse(
            {
                "authorization_url": authorization_url,
                "expires_at": issued.expires_at.isoformat(),
                "provider": payload.provider,
                "operation": payload.operation,
                "state_id": issued.state_id,
            }
        )

    _register("POST", "/v1/authorize", authorize)

    async def callback(request: Any) -> Any:
        items = list(request.query_params.multi_items())
        keys = [key for key, _value in items]
        if len(keys) != len(set(keys)):
            logger.warning("oauth broker callback rejected duplicate parameters")
            return HTMLResponse(_CALLBACK_ERROR_PAGE, status_code=400)
        params = {key: value for key, value in items}
        try:
            receipt: HandoffReceipt = await callback_handler.handle(params)
        except BrokerError as exc:
            logger.warning("oauth broker callback rejected error=%s", exc.code)
            return HTMLResponse(_CALLBACK_ERROR_PAGE, status_code=400)
        except Exception as exc:
            logger.error("oauth broker callback failed type=%s", type(exc).__name__)
            return HTMLResponse(_CALLBACK_ERROR_PAGE, status_code=500)
        logger.info(
            "oauth broker callback completed handoff_id=%s provider=%s",
            receipt.handoff_id,
            receipt.provider,
        )
        return HTMLResponse(_CALLBACK_SUCCESS_PAGE)

    _register("GET", "/v1/callback", callback)

    async def handoff(request: Any) -> Any:
        identity = await _authenticate(authenticator, request.headers.get("authorization"))
        if identity is None:
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        body = await _json_object(request)
        if body is None:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        try:
            payload = HandoffRequest.model_validate(body)
        except ValidationError:
            return JSONResponse({"error": "invalid_request"}, status_code=400)
        record = handoffs.retrieve_once(
            payload.handoff_id,
            instance_id=identity.instance_id,
            owner_id=identity.owner_id,
        )
        if record is None:
            return JSONResponse({"error": "handoff_unavailable"}, status_code=404)
        logger.info(
            "oauth broker handoff retrieved handoff_id=%s provider=%s",
            record.handoff_id,
            record.provider,
        )
        return JSONResponse(
            {
                "handoff_id": record.handoff_id,
                "sealed": record.sealed,
                "expires_at": record.expires_at.isoformat(),
            }
        )

    _register("POST", "/v1/handoff", handoff)

    return app
