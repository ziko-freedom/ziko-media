"""Runs every enabled child bot as its own long-polling task (isolated dispatcher per bot)."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramUnauthorizedError
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand

from zikomedia.child import create_child_router
from zikomedia.delivery import delete_sweeper
from zikomedia.registry import BotRecord, BotRegistry
from zikomedia.telegram import BotFactory

logger = logging.getLogger("zikomedia.runner")
MAX_DELAY = 60


class TokenMismatch(RuntimeError):
    """The stored token now belongs to another bot."""


CRASH_ALERT_THRESHOLD = 5  # consecutive failed polling attempts before alerting admins


class ChildManager:
    def __init__(self, *, registry: BotRegistry, master_bot: Bot | None = None,
                 bots: BotFactory | None = None, admin_ids: frozenset[int] = frozenset()) -> None:
        self.registry = registry
        self.master_bot = master_bot
        self.bots = bots or BotFactory()
        self.admin_ids = admin_ids
        self.files: Any = None  # FilesController, set by zikomedia.service.start_files
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._state: dict[int, str] = {}
        self._failures: dict[int, int] = {}  # consecutive failures per bot, reset on a clean run
        self._alerted: set[int] = set()  # bot ids already alerted for the current failure streak
        self._closing = False
        self._lock = asyncio.Lock()

    def runtime_state(self, bot_id: int) -> str:
        return self._state.get(bot_id, "stopped")

    async def start_all(self) -> None:
        for record in await self.registry.list_tenants(reveal_tokens=True):
            if record.enabled:
                await self.start_tenant(record)

    async def start_tenant(self, record: BotRecord) -> None:
        async with self._lock:
            if self._closing or not record.enabled:
                return
            task = self._tasks.get(record.bot_id)
            if task is not None and not task.done():
                return
            self._state[record.bot_id] = "starting"
            self._tasks[record.bot_id] = asyncio.create_task(
                self._supervise(record), name=f"zikomedia-child-{record.bot_id}")

    async def stop_tenant(self, bot_id: int) -> None:
        async with self._lock:
            task = self._tasks.pop(bot_id, None)
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._state[bot_id] = "stopped"

    async def restart_tenant(self, bot_id: int) -> None:
        await self.stop_tenant(bot_id)
        record = await self.registry.get(bot_id, reveal=True)
        if record is not None and record.enabled:
            await self.start_tenant(record)

    async def close(self) -> None:
        async with self._lock:
            self._closing = True
            tasks = list(self._tasks.values())
            self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def dispatcher(self, record: BotRecord) -> Dispatcher:
        dp = Dispatcher(storage=MemoryStorage())
        if self.files is not None:
            # First: takes uploads, /files and /panel from users permitted in THIS bot only.
            dp.include_router(self.files.create_router(
                tenant_id=record.bot_id, owner_ids=frozenset({record.user_id})))
        dp.include_router(create_child_router(bot_id=record.bot_id, owner_id=record.user_id,
                                              controller=self.files))
        return dp

    STABLE_AFTER_SECONDS = 60  # staying "running" at least this long counts as a real recovery

    async def _supervise(self, record: BotRecord) -> None:
        delay = 2
        bot_id = record.bot_id
        while not self._closing:
            await self.bots.prepare(record.token, bot_id)
            bot = self.bots.bot(record.token)
            sweeper: asyncio.Task[None] | None = None
            started_at = 0.0
            try:
                me = await asyncio.wait_for(bot.get_me(), timeout=60)
                if me.id != bot_id:
                    raise TokenMismatch()
                await bot.delete_webhook(drop_pending_updates=False)
                await bot.set_my_commands([
                    BotCommand(command="start", description="راهنما"),
                    BotCommand(command="files", description="فایلها و لینکهای دانلود"),
                    BotCommand(command="reports", description="گزارش‌های تخلف (مالک ربات)"),
                    # Telegram's Bot Developer Terms of Service require these to be reachable
                    # (see zikomedia/bot.py::create_files_router's legal commands); 1.6.0 added
                    # the handlers but never registered them here, so they stayed invisible in
                    # Telegram's own command menu.
                    BotCommand(command="privacy", description="حریم خصوصی"),
                    BotCommand(command="terms", description="شرایط استفاده"),
                    BotCommand(command="paysupport", description="پشتیبانی پرداخت"),
                    BotCommand(command="delete_my_data", description="حذف داده‌های من"),
                ])
                self._state[bot_id] = "running"
                started_at = time.monotonic()
                if self.files is not None:
                    self.files.usernames[bot_id] = me.username or ""
                    sweeper = asyncio.create_task(delete_sweeper(self.files.current, bot, bot_id),
                                                  name=f"zikomedia-deletes-{bot_id}")
                logger.info("Child bot polling bot_id=%s", bot_id)
                await self.dispatcher(record).start_polling(
                    bot, allowed_updates=["message", "callback_query"], handle_signals=False,
                    close_bot_session=False)
                delay = 2
            except asyncio.CancelledError:
                raise
            except (TelegramUnauthorizedError, TokenMismatch):
                logger.error("Child bot token rejected bot_id=%s; bot disabled", bot_id)
                self._state[bot_id] = "token_revoked"
                await self.registry.set_tenant_enabled(bot_id, False)
                await self._notify_owner(record)
                return
            except Exception as exc:  # network and Telegram errors: retry with backoff
                logger.warning("Child bot stopped bot_id=%s error=%s; retry in %ss",
                               bot_id, type(exc).__name__, delay)
                # A failure shortly after reaching "running" is still part of the same crash
                # loop (the bot never actually stayed up); only a real stretch of uptime clears
                # the streak, otherwise a bot that connects but immediately drops every time
                # would reset to zero on every attempt and this would never fire.
                if started_at and time.monotonic() - started_at >= self.STABLE_AFTER_SECONDS:
                    self._failures.pop(bot_id, None)
                    self._alerted.discard(bot_id)
                self._failures[bot_id] = self._failures.get(bot_id, 0) + 1
                if self._failures[bot_id] >= CRASH_ALERT_THRESHOLD and bot_id not in self._alerted:
                    self._alerted.add(bot_id)
                    await self._notify_admins_of_crash_loop(record, self._failures[bot_id])
            finally:
                if sweeper is not None:
                    sweeper.cancel()
                    await asyncio.gather(sweeper, return_exceptions=True)
                await bot.session.close()
            if self._closing:
                break
            self._state[bot_id] = "backoff"
            await asyncio.sleep(delay)
            delay = min(delay * 2, MAX_DELAY)
        self._state[bot_id] = "stopped"

    async def _notify_owner(self, record: BotRecord) -> None:
        if self.master_bot is None:
            return
        try:
            await self.master_bot.send_message(
                chat_id=record.user_id,
                text=(f"⚠️ توکن ربات @{record.username} دیگر معتبر نیست و ربات متوقف شد.\n"
                      "اگر توکن را در @BotFather عوض کردهاید، از «➕ اتصال ربات» توکن جدید را بفرستید."))
        except Exception as exc:
            logger.info("Owner notification failed bot_id=%s error=%s", record.bot_id, type(exc).__name__)

    async def _notify_admins_of_crash_loop(self, record: BotRecord, failures: int) -> None:
        """Alerts the platform admins (not just the bot's owner): a bot that cannot stay connected
        for CRASH_ALERT_THRESHOLD consecutive attempts is very likely a server-side problem
        (network, rate limiting, a bad token file) worth an operator's attention, not something
        the owner can fix by reconnecting their own bot."""
        if self.master_bot is None or not self.admin_ids:
            return
        text = (f"⚠️ ربات @{record.username} (owner {record.user_id}) {failures} بار پیاپی "
               "قطع شده و دوباره وصل نشده است. وضعیت سرور را بررسی کنید.")
        for admin_id in self.admin_ids:
            try:
                await self.master_bot.send_message(chat_id=admin_id, text=text)
            except Exception as exc:
                logger.info("Admin crash-loop alert failed admin_id=%s error=%s",
                           admin_id, type(exc).__name__)
