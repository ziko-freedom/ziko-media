"""Master bot: step-by-step bot connection and per-owner management (no network)."""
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
from zikomedia.master import Identity, MenuCB, create_master_router  # noqa: E402
from zikomedia.registry import BotRegistry  # noqa: E402

MASTER_ID = 555000
TOKEN = "777000:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"
_ids = iter(range(1, 100_000))


class FakeManager:
    def __init__(self) -> None:
        self.started: list[int] = []
        self.stopped: list[int] = []

    def runtime_state(self, _bot_id: int) -> str:
        return "running"

    async def restart_tenant(self, bot_id: int) -> None:
        self.started.append(bot_id)

    async def stop_tenant(self, bot_id: int) -> None:
        self.stopped.append(bot_id)


def message(user_id: int, text: str) -> Update:
    n = next(_ids)
    payload: dict[str, Any] = {
        "message_id": n, "date": int(datetime(2026, 11, 27, tzinfo=UTC).timestamp()),
        "chat": {"id": user_id, "type": "private", "first_name": "u"},
        "from": {"id": user_id, "is_bot": False, "first_name": "u"}, "text": text}
    if text.startswith("/"):
        payload["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return Update.model_validate({"update_id": n, "message": payload})


def press(user_id: int, data: str) -> Update:
    n = next(_ids)
    return Update.model_validate({"update_id": n, "callback_query": {
        "id": f"cb{n}", "from": {"id": user_id, "is_bot": False, "first_name": "u"},
        "chat_instance": "x", "data": data,
        "message": {"message_id": n, "date": 1795700000, "chat": {"id": user_id, "type": "private"},
                    "from": {"id": MASTER_ID, "is_bot": True, "first_name": "bot"}, "text": "menu"}}})


async def harness(tmp: Path, probe_result: Any) -> tuple[Dispatcher, Bot, Any, BotRegistry, FakeManager]:
    registry = BotRegistry(tmp / "bots.sqlite3", tmp / "bot-tokens.key", max_per_user=1)
    await registry.initialize()
    manager = FakeManager()

    async def probe(_token: str) -> Any:
        return probe_result

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(create_master_router(registry=registry, manager=manager, controller=None,
                                           admin_ids=frozenset({1}), master_bot_id=MASTER_ID, probe=probe))
    session = _build_recording_session()
    return dp, Bot(token="555000:" + "B" * 35, session=session), session, registry, manager


def sent(session: Any) -> list[str]:
    return [p.get("text", "") for name, p in session.calls if name in {"SendMessage", "EditMessageText"}]


async def test_connect_flow_registers_and_starts_the_bot(tmp_path: Path) -> None:
    dp, bot, session, registry, manager = await harness(tmp_path, Identity(777000, "files_bot", True))
    await dp.feed_update(bot, message(7, "/connect_bot"))
    await dp.feed_update(bot, message(7, TOKEN))
    record = await registry.get(777000, reveal=True)
    assert record is not None and record.user_id == 7 and record.token == TOKEN
    assert manager.started == [777000]
    assert any(name == "DeleteMessage" for name, _ in session.calls)  # token message removed
    assert any("files_bot" in text for text in sent(session))
    assert not any(TOKEN in text for text in sent(session))
    await registry.close()


@pytest.mark.parametrize(("result", "text"), [
    ("rejected", "777000:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"),
    (Identity(MASTER_ID, "master", True), "777000:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"),
    (Identity(777000, "x", True), "not-a-token"),
])
async def test_bad_tokens_are_refused(tmp_path: Path, result: Any, text: str) -> None:
    dp, bot, _session, registry, manager = await harness(tmp_path, result)
    await dp.feed_update(bot, message(7, "/connect_bot"))
    await dp.feed_update(bot, message(7, text))
    assert await registry.list_tenants() == [] and manager.started == []
    await registry.close()


async def test_connect_attempts_are_rate_limited_per_user(tmp_path: Path) -> None:
    """Submitting candidate tokens is throttled, independent of whether each one is valid --
    otherwise someone could script rapid attempts to claim a bot before its real owner connects
    it (BotTaken only protects whoever gets there first; the attempt RATE needs its own limit)."""
    dp, bot, session, registry, _manager = await harness(tmp_path, "rejected")
    await dp.feed_update(bot, message(7, "/connect_bot"))
    for _ in range(5):
        await dp.feed_update(bot, message(7, TOKEN))
    texts = sent(session)
    assert not any("زیاد بود" in t for t in texts)  # the first 5 attempts are not yet limited
    await dp.feed_update(bot, message(7, TOKEN))  # the 6th attempt in the same window
    assert any("زیاد بود" in t for t in sent(session))
    await registry.close()


async def test_owner_cannot_re_enable_a_bot_the_admin_disabled(tmp_path: Path) -> None:
    dp, bot, _session, registry, manager = await harness(tmp_path, None)
    await registry.add(user_id=7, bot_id=777000, username="files_bot", token=TOKEN)
    assert await registry.set_tenant_enabled(777000, False, by_admin=True)
    manager.stopped.clear()
    await dp.feed_update(bot, press(7, MenuCB(action="toggle", bot_id=777000).pack()))
    record = await registry.get(777000)
    # Refused: still disabled, still locked, and nothing was (re)started.
    assert record.enabled is False and record.locked_by_admin is True and manager.started == []
    # An admin re-enable clears the lock, and the owner's own toggle works normally again.
    assert await registry.set_tenant_enabled(777000, True, by_admin=True)
    await dp.feed_update(bot, press(7, MenuCB(action="toggle", bot_id=777000).pack()))
    record = await registry.get(777000)
    assert record.enabled is False and manager.stopped == [777000]
    await registry.close()


async def test_owners_cannot_manage_each_others_bots(tmp_path: Path) -> None:
    dp, bot, _session, registry, manager = await harness(tmp_path, None)
    await registry.add(user_id=7, bot_id=777000, username="files_bot", token=TOKEN)
    for action in ("toggle", "rm"):
        await dp.feed_update(bot, press(8, MenuCB(action=action, bot_id=777000).pack()))
    record = await registry.get(777000)
    assert record is not None and record.enabled and manager.stopped == []
    await dp.feed_update(bot, press(7, MenuCB(action="toggle", bot_id=777000).pack()))
    assert (await registry.get(777000)).enabled is False and manager.stopped == [777000]
    await dp.feed_update(bot, press(7, MenuCB(action="rm", bot_id=777000).pack()))
    assert await registry.get(777000) is None
    await registry.close()
