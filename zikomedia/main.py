"""ZIKO Media entry point: master bot, child bots, download server (python -m zikomedia.main)."""
from __future__ import annotations

import asyncio
import logging
import os

from aiogram import Dispatcher
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import BotCommand, BotCommandScopeChat

from zikomedia import __version__
from zikomedia.logs import setup_logging
from zikomedia.master import create_master_router
from zikomedia.registry import BotRegistry
from zikomedia.runner import ChildManager
from zikomedia.delivery import delete_sweeper
from zikomedia.master import probe_token
from zikomedia.service import start_files
from zikomedia.settings import load_settings
from zikomedia.telegram import BotFactory

logger = logging.getLogger("zikomedia.main")


async def run() -> None:
    settings = load_settings()
    os.umask(0o077)
    setup_logging(settings.log_level)
    settings.data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    registry = BotRegistry(settings.data_dir / "bots.sqlite3", settings.data_dir / "bot-tokens.key",
                           max_per_user=settings.max_bots_per_user)
    factory = BotFactory.from_env(os.environ, data_dir=settings.data_dir)
    await factory.prepare(settings.bot_token, int(settings.bot_token.split(":", 1)[0]))
    bot = factory.bot(settings.bot_token)
    manager = ChildManager(registry=registry, master_bot=bot, bots=factory, admin_ids=settings.admin_ids)
    controller = None
    sweeper: asyncio.Task[None] | None = None
    try:
        await registry.initialize()
        me = await bot.get_me()
        logger.info("ZIKO Media %s starting as @%s", __version__, me.username)
        # The files service is configured from the master bot (/files_setup); while it is off the
        # files routers pass every update on.
        controller = await start_files(settings=settings, registry=registry, manager=manager)
        controller.usernames[0] = me.username or ""
        sweeper = asyncio.create_task(delete_sweeper(controller.current, bot, 0), name="zikomedia-deletes-0")
        dp = Dispatcher(storage=MemoryStorage())
        dp.include_router(controller.create_setup_router())
        dp.include_router(controller.create_router(tenant_id=0, owner_ids=settings.admin_ids))
        dp.include_router(create_master_router(
            registry=registry, manager=manager, controller=controller,
            admin_ids=settings.admin_ids, master_bot_id=me.id,
            probe=lambda token: probe_token(token, factory), data_dir=settings.data_dir))
        await bot.delete_webhook(drop_pending_updates=False)
        await bot.set_my_commands([
            BotCommand(command="start", description="منوی اصلی"),
            BotCommand(command="connect_bot", description="اتصال ربات فایل"),
            BotCommand(command="cancel", description="لغو"),
            # Telegram's Bot Developer Terms of Service require these to be reachable by any
            # user of this bot, not just admins (see zikomedia/bot.py's legal commands, mounted
            # here too via controller.create_router(tenant_id=0, ...) in this file).
            BotCommand(command="privacy", description="حریم خصوصی"),
            BotCommand(command="terms", description="شرایط استفاده"),
            BotCommand(command="paysupport", description="پشتیبانی پرداخت"),
            BotCommand(command="delete_my_data", description="حذف داده‌های من"),
        ])
        for admin_id in settings.admin_ids:
            try:
                await bot.set_my_commands([
                    BotCommand(command="start", description="منوی اصلی"),
                    BotCommand(command="files_setup", description="تنظیمات فایل و لینک"),
                    BotCommand(command="files", description="فایلها و لینکها"),
                    BotCommand(command="panel", description="پنل وب"),
                    BotCommand(command="connect_bot", description="اتصال ربات فایل"),
                    BotCommand(command="privacy", description="حریم خصوصی"),
                    BotCommand(command="terms", description="شرایط استفاده"),
                    BotCommand(command="paysupport", description="پشتیبانی پرداخت"),
                    BotCommand(command="delete_my_data", description="حذف داده‌های من"),
                ], scope=BotCommandScopeChat(chat_id=admin_id))
            except Exception as exc:  # the admin has not started the bot yet
                logger.info("Admin command menu not set admin_id=%s error=%s", admin_id, type(exc).__name__)
        await manager.start_all()
        await dp.start_polling(bot, allowed_updates=["message", "callback_query"], close_bot_session=False)
    finally:
        if sweeper is not None:
            sweeper.cancel()
            await asyncio.gather(sweeper, return_exceptions=True)
        await manager.close()
        if controller is not None:
            await controller.close()
        await registry.close()
        await bot.session.close()


def main() -> None:
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
