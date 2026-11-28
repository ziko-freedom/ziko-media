"""Creates aiogram Bot clients for the Telegram cloud or a local Bot API server.

With a local server (ZM_BOT_API_URL) bots can download files up to 2000 MB, so web links work for
large files too. Telegram requires every bot to call logOut on the cloud once before it is used
with a local server; prepare() does that exactly once per bot and remembers it on disk.
After switching back to the cloud, Telegram accepts the bot again only after about 10 minutes.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from aiogram import Bot

logger = logging.getLogger("zikomedia.telegram")
SERVER_FILES_DIR = Path("/var/lib/telegram-bot-api")  # path inside the official server container
MARKER_FILE = "bot-api-logged-out.json"


class BotFactory:
    def __init__(self, api_url: str = "", files_dir: Path | None = None, data_dir: Path | None = None) -> None:
        self.api_url = api_url.rstrip("/")
        self.files_dir = Path(files_dir) if files_dir else None
        self.data_dir = Path(data_dir) if data_dir else None

    @classmethod
    def from_env(cls, environ: Mapping[str, str], *, data_dir: Path) -> BotFactory:
        url = (environ.get("ZM_BOT_API_URL") or "").strip()
        files = (environ.get("ZM_BOT_API_FILES") or str(data_dir / "bot-api")).strip()
        return cls(url, Path(files), data_dir)

    @property
    def local(self) -> bool:
        return bool(self.api_url)

    def session(self) -> Any:
        if not self.local:
            return None
        from aiogram.client.session.aiohttp import AiohttpSession
        from aiogram.client.telegram import SimpleFilesPathWrapper, TelegramAPIServer
        wrapper = SimpleFilesPathWrapper(SERVER_FILES_DIR, self.files_dir or SERVER_FILES_DIR)
        api = TelegramAPIServer.from_base(self.api_url, is_local=True, wrap_local_file=wrapper)
        return AiohttpSession(api=api)

    def bot(self, token: str) -> Bot:
        session = self.session()
        return Bot(token=token, session=session) if session is not None else Bot(token=token)

    # ---------------------------------------------------------------- cloud logOut (once per bot)
    def _marker(self) -> Path | None:
        return self.data_dir / MARKER_FILE if self.data_dir else None

    def logged_out(self) -> set[int]:
        path = self._marker()
        try:
            return {int(x) for x in json.loads(path.read_text(encoding="utf-8"))} if path else set()
        except (OSError, ValueError, TypeError):
            return set()

    def _remember(self, bot_id: int) -> None:
        path = self._marker()
        if path is None:
            return
        ids = sorted(self.logged_out() | {bot_id})
        tmp = path.with_name(f".{MARKER_FILE}.tmp")
        tmp.write_text(json.dumps(ids), encoding="utf-8")
        os.replace(tmp, path)

    async def prepare(self, token: str, bot_id: int, *, cloud: Any = None) -> None:
        """Logs the bot out of the cloud once before it is used with the local server."""
        if not self.local or bot_id in self.logged_out():
            return
        client = cloud if cloud is not None else Bot(token=token)
        try:
            await client.log_out()
            logger.info("Bot logged out of the Telegram cloud for the local Bot API bot_id=%s", bot_id)
        except Exception as exc:  # already logged out, or a network problem (retried next start)
            name = type(exc).__name__
            if "Network" in name or "Timeout" in name or "Connect" in name:
                logger.warning("Cloud logOut failed bot_id=%s error=%s; retrying next start", bot_id, name)
                return
            logger.info("Cloud logOut not needed bot_id=%s (%s)", bot_id, name)
        finally:
            if cloud is None:
                await client.session.close()
        self._remember(bot_id)
