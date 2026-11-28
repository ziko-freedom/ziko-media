"""Child bot owner panel: reply keyboard, stats, power switch, users recorded on /start."""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiogram")
pytest.importorskip("aiosqlite")

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Update  # noqa: E402

from conftest import _build_recording_session  # noqa: E402
from files_helpers import make_service  # noqa: E402
from zikomedia.child import B_POWER, B_STATS, create_child_router  # noqa: E402

OWNER, USER, BOT_ID = 7, 8, 101
_ids = iter(range(1, 100_000))


class Controller:
    def __init__(self, service: Any) -> None:
        self.service = service

    def current(self) -> Any:
        return self.service


def message(user_id: int, text: str) -> Update:
    n = next(_ids)
    payload: dict[str, Any] = {
        "message_id": n, "date": int(datetime(2026, 11, 27, tzinfo=UTC).timestamp()),
        "chat": {"id": user_id, "type": "private", "first_name": "u"},
        "from": {"id": user_id, "is_bot": False, "first_name": "u"}, "text": text}
    if text.startswith("/"):
        payload["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return Update.model_validate({"update_id": n, "message": payload})


async def harness(tmp: Path) -> tuple[Any, Dispatcher, Bot, Any]:
    svc = await make_service(tmp)
    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(create_child_router(bot_id=BOT_ID, owner_id=OWNER, controller=Controller(svc)))
    session = _build_recording_session()
    return svc, dp, Bot(token="101:" + "C" * 35, session=session), session


def texts(session: Any) -> list[str]:
    return [p.get("text", "") for name, p in session.calls if name == "SendMessage"]


async def test_owner_gets_the_keyboard_and_users_are_recorded(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, message(OWNER, "/start"))
    owner_reply = [p for name, p in session.calls if name == "SendMessage"][-1]
    assert "keyboard" in owner_reply.get("reply_markup", {})
    await dp.feed_update(bot, message(USER, "/start"))
    users = {u["user_id"] for u in await svc.for_tenant(BOT_ID).list_users()}
    assert users == {OWNER, USER}
    await svc.store.close()


async def test_stats_and_power_switch(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, message(USER, "/start"))
    await dp.feed_update(bot, message(OWNER, B_STATS))
    assert any("آمار کامل ربات" in t for t in texts(session))
    await dp.feed_update(bot, message(OWNER, B_POWER))
    assert (await svc.for_tenant(BOT_ID).settings()).enabled is False
    await dp.feed_update(bot, message(USER, "/start"))
    assert "خاموش" in texts(session)[-1]
    await dp.feed_update(bot, message(OWNER, B_POWER))
    assert (await svc.for_tenant(BOT_ID).settings()).enabled is True
    await svc.store.close()


async def test_non_owner_cannot_use_owner_buttons(tmp_path: Path) -> None:
    svc, dp, bot, session = await harness(tmp_path)
    await dp.feed_update(bot, message(USER, B_POWER))
    assert (await svc.for_tenant(BOT_ID).settings()).enabled is True
    assert not any("آمار" in t for t in texts(session))
    await svc.store.close()
