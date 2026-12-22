"""Thin FastAPI application for the optional relay service.

Implements spec 21.6, 21.6.1 and 22.3: hosts the Telegram webhook and Discord
interactions endpoints plus a health check. FastAPI is imported lazily via
``importlib`` inside ``create_relay_app`` so importing this module (or the
relay core) does not require the optional ``relay`` extra. Raw request bodies
are used for provider signature/secret verification and responses never
contain secrets.
"""

import importlib
from typing import Any
from urllib.parse import urlparse

from yantra.remote.relay_core import RelayRouter, RelayServiceConfig
from yantra.remote.relay_discord import DiscordRelay
from yantra.remote.relay_telegram import TelegramRelay


def _require_https_base_url(value: str) -> None:
    parsed = urlparse(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("relay requires an https public_base_url")


def create_relay_app(
    config: RelayServiceConfig,
    router: RelayRouter,
    telegram: TelegramRelay | None = None,
    discord: DiscordRelay | None = None,
) -> Any:
    """Create the relay FastAPI app; refuses non-https public base URLs."""

    _require_https_base_url(config.public_base_url)
    try:
        fastapi: Any = importlib.import_module("fastapi")
        responses: Any = importlib.import_module("fastapi.responses")
    except ImportError as exc:
        raise RuntimeError("install the yantra[relay] extra to create the relay app") from exc

    app: Any = fastapi.FastAPI(
        title="YANTRA Relay",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/health")
    async def health() -> dict[str, object]:
        channels: list[str] = []
        if telegram is not None:
            channels.append("telegram")
        if discord is not None:
            channels.append("discord")
        return {
            "status": "ok",
            "channels": channels,
            "metadata": router.metadata_summary(),
        }

    async def telegram_webhook(request: Any) -> Any:
        if telegram is None:
            return responses.JSONResponse(
                status_code=404, content={"error": "telegram_not_configured"}
            )
        raw_body = await request.body()
        secret_header = request.headers.get("X-Telegram-Bot-Api-Secret-Token")
        response = telegram.handle_update(raw_body, secret_header)
        content = response.model_dump(mode="json", exclude_none=True)
        return responses.JSONResponse(status_code=response.status_code, content=content)

    telegram_webhook.__annotations__["request"] = fastapi.Request
    app.add_api_route(
        "/telegram/webhook",
        telegram_webhook,
        methods=["POST"],
        response_model=None,
    )

    async def discord_interactions(request: Any) -> Any:
        if discord is None:
            return responses.JSONResponse(
                status_code=404, content={"error": "discord_not_configured"}
            )
        raw_body = await request.body()
        headers = {key.lower(): value for key, value in request.headers.items()}
        response = discord.handle_interaction(raw_body, headers)
        return responses.JSONResponse(status_code=response.status_code, content=response.body)

    discord_interactions.__annotations__["request"] = fastapi.Request
    app.add_api_route(
        "/discord/interactions",
        discord_interactions,
        methods=["POST"],
        response_model=None,
    )

    return app


__all__ = ["create_relay_app"]
