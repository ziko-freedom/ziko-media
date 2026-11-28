"""Runs every enabled child bot as its own long-polling task (isolated dispatcher per bot)."""
from __future__ import annotations

import asyncio
import logging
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


class ChildManager:
    def __init__(self, *, registry: BotRegistry, master_bot: Bot | None = None,
                 bots: BotFactory | None = None) -> None:
        self.registry = registry
        self.master_bot = master_bot
        self.bots = bots or BotFactory()
        self.files: Any = None  # FilesController, set by zikomedia.service.start_files
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._state: dict[int, str] = {}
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

    async def _supervise(self, record: BotRecord) -> None:
        delay = 2
        bot_id = record.bot_id
        while not self._closing:
            await self.bots.prepare(record.token, bot_id)
            bot = self.bots.bot(record.token)
            sweeper: asyncio.Task[None] | None = None
            try:
                me = await asyncio.wait_for(bot.get_me(), timeout=60)
                if me.id != bot_id:
                    raise TokenMismatch()
                await bot.delete_webhook(drop_pending_updates=False)
                await bot.set_my_commands([
                    BotCommand(command="start", description="راهنما"),
                    BotCommand(command="files", description="فایلها و لینکهای دانلود"),
                    BotCommand(command="panel", description="ورود به پنل وب"),
                ])
                self._state[bot_id] = "running"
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
