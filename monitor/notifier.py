"""Async Telegram Bot API client using aiohttp (zero heavy framework overhead)."""

from __future__ import annotations

import asyncio
import html
import logging
from typing import Any, Optional

import aiohttp

log = logging.getLogger("monitor.telegram")

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_MESSAGE_LEN = 4000


def esc(value: Any) -> str:
    return html.escape(str(value or ""), quote=True)


class TelegramClient:
    """Minimal resilient Telegram Bot API wrapper for alerts and long-polling."""

    def __init__(self, bot_token: str, default_chat_id: int) -> None:
        self.bot_token = bot_token
        self.default_chat_id = default_chat_id
        self._session: Optional[aiohttp.ClientSession] = None

    @property
    def base_url(self) -> str:
        return f"{TELEGRAM_API_BASE}/bot{self.bot_token}"

    async def start(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=40),
            )

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def api_call(
        self,
        method: str,
        payload: dict[str, Any],
        *,
        retries: int = 3,
        timeout: Optional[float] = None,
    ) -> Optional[dict[str, Any]]:
        if not self.bot_token:
            return None
        await self.start()
        assert self._session is not None

        url = f"{self.base_url}/{method}"
        req_timeout = aiohttp.ClientTimeout(total=timeout) if timeout else None

        for attempt in range(1, retries + 1):
            try:
                async with self._session.post(url, json=payload, timeout=req_timeout) as resp:
                    data = await resp.json(content_type=None)
                    if resp.status == 200 and data.get("ok"):
                        return data
                    if resp.status == 429:
                        retry_after = float(
                            (data.get("parameters") or {}).get("retry_after", 3)
                        )
                        log.warning("Telegram 429 rate limit: sleeping %.1fs", retry_after)
                        await asyncio.sleep(min(retry_after, 30.0))
                        continue
                    if resp.status >= 500 and attempt < retries:
                        await asyncio.sleep(1.5 * attempt)
                        continue
                    log.error(
                        "Telegram API %s failed (HTTP %d): %s",
                        method,
                        resp.status,
                        data.get("description", data),
                    )
                    return None
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt < retries:
                    await asyncio.sleep(1.5 * attempt)
                    continue
                log.error("Telegram API %s network error: %s", method, exc)
                return None
        return None

    async def send_message(
        self,
        text: str,
        *,
        chat_id: Optional[int] = None,
        parse_mode: str = "HTML",
    ) -> bool:
        target = chat_id if chat_id is not None else self.default_chat_id
        if not target or not self.bot_token:
            return False

        trimmed = text if len(text) <= MAX_MESSAGE_LEN else text[: MAX_MESSAGE_LEN - 20] + "\n…"
        res = await self.api_call(
            "sendMessage",
            {
                "chat_id": target,
                "text": trimmed,
                "parse_mode": parse_mode,
                "disable_web_page_preview": True,
            },
        )
        return res is not None

    async def get_updates(self, offset: int, timeout_seconds: int = 25) -> list[dict[str, Any]]:
        res = await self.api_call(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout_seconds,
                "allowed_updates": ["message"],
            },
            retries=1,
            timeout=timeout_seconds + 10,
        )
        if not res:
            return []
        result = res.get("result")
        return result if isinstance(result, list) else []
