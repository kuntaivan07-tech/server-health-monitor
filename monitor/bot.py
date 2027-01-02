"""Interactive Telegram bot commands for live ops inspection and maintenance windows."""

from __future__ import annotations

import asyncio
import logging
import time

from .collectors import format_duration
from .config import MonitorConfig
from .engine import MonitorEngine
from .notifier import TelegramClient, esc
from .state import MonitorStore

log = logging.getLogger("monitor.bot")

HELP_TEXT = (
    "🤖 <b>Server Health &amp; Uptime Monitor</b>\n\n"
    "<b>Commands:</b>\n"
    "/status — live CPU, RAM, Swap, Disks &amp; Services snapshot\n"
    "/top — top CPU and RAM processes\n"
    "/services — detailed status of systemd, TCP, HTTP &amp; SSL checks\n"
    "/uptime [hours] — availability % per check (default 24h)\n"
    "/incidents — recent ALERT / RESOLVED incident log\n"
    "/check — run a full health check immediately\n"
    "/mute <code>minutes</code> — silence alerts during maintenance (e.g. <code>/mute 30</code>)\n"
    "/unmute — resume alerts immediately\n"
    "/help — show this help"
)


class CommandBot:
    """Lightweight long-polling Telegram command handler."""

    def __init__(
        self,
        config: MonitorConfig,
        engine: MonitorEngine,
        store: MonitorStore,
        notifier: TelegramClient,
    ) -> None:
        self.config = config
        self.engine = engine
        self.store = store
        self.notifier = notifier
        self._offset = 0

    def _is_authorized(self, chat_id: int, user_id: int) -> bool:
        admins = self.config.telegram.admin_ids
        if admins:
            return user_id in admins or chat_id == self.config.telegram.chat_id
        return chat_id == self.config.telegram.chat_id

    async def handle_message(self, msg: dict) -> None:
        text = (msg.get("text") or "").strip()
        if not text.startswith("/"):
            return

        chat = msg.get("chat") or {}
        sender = msg.get("from") or {}
        chat_id = int(chat.get("id", 0))
        user_id = int(sender.get("id", 0))
        if not chat_id:
            return

        if not self._is_authorized(chat_id, user_id):
            await self.notifier.send_message("⛔ Unauthorized user.", chat_id=chat_id)
            return

        parts = text.split(maxsplit=1)
        cmd = parts[0].split("@", 1)[0].lower()
        arg = parts[1].strip() if len(parts) > 1 else ""

        if cmd in ("/start", "/help"):
            await self.notifier.send_message(HELP_TEXT, chat_id=chat_id)
            return

        if cmd in ("/status", "/check"):
            report = await self.engine.run_once(send_alerts=(cmd == "/check"))
            await self.notifier.send_message(
                self.engine.format_status_report(report),
                chat_id=chat_id,
            )
            return

        if cmd == "/top":
            reply = await self.engine.format_top_report()
            await self.notifier.send_message(reply, chat_id=chat_id)
            return

        if cmd == "/services":
            report = self.engine.last_report or await self.engine.run_once(send_alerts=False)
            await self.notifier.send_message(
                self.engine.format_services_report(report),
                chat_id=chat_id,
            )
            return

        if cmd == "/uptime":
            hours = 24.0
            if arg:
                try:
                    hours = max(1.0, min(168.0, float(arg)))
                except ValueError:
                    await self.notifier.send_message(
                        "Usage: <code>/uptime 24</code> (1–168 hours)",
                        chat_id=chat_id,
                    )
                    return
            await self.notifier.send_message(
                self.engine.format_uptime_report(hours=hours),
                chat_id=chat_id,
            )
            return

        if cmd == "/incidents":
            await self.notifier.send_message(
                self.engine.format_incidents_report(limit=12),
                chat_id=chat_id,
            )
            return

        if cmd == "/mute":
            try:
                minutes = float(arg) if arg else 30.0
                if not (1 <= minutes <= 1440):
                    raise ValueError
            except ValueError:
                await self.notifier.send_message(
                    "Usage: <code>/mute 30</code> (1–1440 minutes)",
                    chat_id=chat_id,
                )
                return
            until = time.time() + minutes * 60.0
            self.store.set_mute_until(until)
            await self.notifier.send_message(
                f"🔇 Alerts muted for <b>{esc(format_duration(minutes * 60))}</b> (maintenance window).",
                chat_id=chat_id,
            )
            return

        if cmd == "/unmute":
            self.store.set_mute_until(0.0)
            await self.notifier.send_message("🔔 Alerts resumed.", chat_id=chat_id)
            return

        await self.notifier.send_message(
            "Unknown command. Use <code>/help</code>.",
            chat_id=chat_id,
        )

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        log.info("Telegram command polling started")
        while not stop_event.is_set():
            try:
                updates = await self.notifier.get_updates(self._offset, timeout_seconds=20)
                for upd in updates:
                    uid = int(upd.get("update_id", 0))
                    if uid >= self._offset:
                        self._offset = uid + 1
                    msg = upd.get("message")
                    if isinstance(msg, dict):
                        await self.handle_message(msg)
            except asyncio.CancelledError:
                break
            except Exception:
                log.exception("Telegram polling loop error")
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    pass
