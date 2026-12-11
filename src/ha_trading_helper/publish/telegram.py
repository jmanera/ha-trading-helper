"""Notices to a Telegram channel through the Bot API.

Every app sends its notices straight to the channel set in its options
(``telegram_bot_token`` and ``telegram_chat_id``). The bot must be an administrator of
the channel. Sending never raises: a notice that fails is logged and dropped, so
Telegram being down never stops a scan, a sync or an order.

The token is part of the Bot API URL, so it is removed from anything that is logged.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import structlog

from ha_trading_helper.config import Settings

log = structlog.get_logger(__name__)

API_URL = "https://api.telegram.org"
TEXT_LIMIT = 4096
CAPTION_LIMIT = 1024
MAX_RETRY_AFTER = 30.0  # seconds we are willing to wait after a 429


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def keyboard_markup(rows: list[str]) -> dict[str, Any]:
    """Inline keyboard from rows like ``"Comprar:/hth buy SOL-USDC, Otro:/x"``."""
    keyboard = []
    for row in rows:
        buttons = []
        for item in row.split(","):
            label, _, data = item.strip().partition(":")
            buttons.append({"text": label.strip(), "callback_data": data.strip()})
        keyboard.append(buttons)
    return {"inline_keyboard": keyboard}


class TelegramNotifier:
    def __init__(
        self,
        token: str,
        chat_id: str,
        *,
        http: httpx.AsyncClient | None = None,
        base_url: str = API_URL,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._token = token
        self.chat_id = chat_id
        self._http = http or httpx.AsyncClient(timeout=20.0)
        self._base = f"{base_url}/bot{token}"
        self._sleep = sleep

    @classmethod
    def from_settings(
        cls, settings: Settings, *, http: httpx.AsyncClient | None = None
    ) -> TelegramNotifier | None:
        """A notifier for the channel in the options, or None when it is not configured."""
        if not settings.telegram_ready:
            return None
        return cls(settings.telegram_bot_token or "", settings.telegram_chat_id or "", http=http)

    def _redact(self, text: str) -> str:
        return text.replace(self._token, "***") if self._token else text

    async def _call(self, method: str, **kwargs: Any) -> bool:
        for attempt in range(2):
            try:
                response = await self._http.post(f"{self._base}/{method}", **kwargs)
            except httpx.HTTPError as exc:
                log.warning("telegram_send_failed", method=method, error=self._redact(str(exc)))
                return False
            if response.status_code == 429 and attempt == 0:
                wait = float(_json(response).get("parameters", {}).get("retry_after", 1))
                await self._sleep(min(wait, MAX_RETRY_AFTER))
                continue
            body = _json(response)
            if response.is_success and body.get("ok"):
                return True
            log.warning(
                "telegram_send_failed",
                method=method,
                status=response.status_code,
                error=self._redact(str(body.get("description", response.text[:200]))),
            )
            return False
        return False  # pragma: no cover - the loop always returns

    async def send(self, text: str, *, keyboard: list[str] | None = None) -> bool:
        """Plain text to the channel; True when Telegram accepted it."""
        payload: dict[str, Any] = {
            "chat_id": self.chat_id,
            "text": clip(text, TEXT_LIMIT),
            "link_preview_options": {"is_disabled": True},
        }
        if keyboard:
            payload["reply_markup"] = keyboard_markup(keyboard)
        return await self._call("sendMessage", json=payload)

    async def send_photo(self, png: bytes, caption: str = "") -> bool:
        return await self._call(
            "sendPhoto",
            data={"chat_id": self.chat_id, "caption": clip(caption, CAPTION_LIMIT)},
            files={"photo": ("grafico.png", png, "image/png")},
        )

    async def aclose(self) -> None:
        await self._http.aclose()


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}
