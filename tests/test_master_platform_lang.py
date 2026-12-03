"""Platform-wide language for the master bot's own pre-connect screens (welcome/connect/help),
decided to be a single platform-admin setting (zikomedia/master.py: platform_lang(),
zikomedia/i18n.py: load_platform_language/save_platform_language) -- distinct from LangCB, which
is one tenant's (child bot's) own settings.language in the files store.
"""
from __future__ import annotations

import socket
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("aiogram")
pytest.importorskip("aiosqlite")

from aiogram import Bot, Dispatcher  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Update  # noqa: E402

from conftest import _build_recording_session  # noqa: E402
from zikomedia.i18n import t  # noqa: E402
from zikomedia.master import MenuCB, PlatformLangCB, create_master_router  # noqa: E402
from zikomedia.registry import BotRegistry  # noqa: E402
from zikomedia.service import FilesController  # noqa: E402

MASTER_ID = 555000
ADMIN = 1
OWNER = 7
_ids = iter(range(1, 100_000))


class FakeManager:
    master_bot: Any = None  # only read inside hooks that this test suite never triggers

    def runtime_state(self, _bot_id: int) -> str:
        return "running"

    async def restart_tenant(self, _bot_id: int) -> None:
        pass

    async def stop_tenant(self, _bot_id: int) -> None:
        pass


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


async def harness(tmp: Path, *, data_dir: Path | None, probe_result: Any = "invalid") -> tuple[Any, Any, Any, BotRegistry]:
    registry = BotRegistry(tmp / "bots.sqlite3", tmp / "bot-tokens.key", max_per_user=1)
    await registry.initialize()
    manager = FakeManager()

    async def probe(_token: str) -> Any:
        return probe_result

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(create_master_router(
        registry=registry, manager=manager, controller=None, admin_ids=frozenset({ADMIN}),
        master_bot_id=MASTER_ID, probe=probe, data_dir=data_dir))
    session = _build_recording_session()
    bot = Bot(token="555000:" + "B" * 35, session=session)
    return dp, bot, session, registry


def sent(session: Any) -> list[str]:
    return [p.get("text", "") for name, p in session.calls if name in {"SendMessage", "EditMessageText"}]


def ack_texts(session: Any) -> list[str]:
    """Text of every callback-answer "toast" sent so far (ack(callback, text) calls)."""
    return [p.get("text", "") for name, p in session.calls if name == "AnswerCallbackQuery"]


def button_texts(session: Any) -> list[str]:
    """Text of every inline button sent so far (same convention as test_master_plans.py)."""
    out: list[str] = []
    for _name, payload in session.calls:
        markup = payload.get("reply_markup") or {}
        for row in markup.get("inline_keyboard", []):
            out += [btn.get("text", "") for btn in row]
    return out


async def test_welcome_is_persian_by_default_even_for_an_admin(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, message(ADMIN, "/start"))
    assert any(t("master.welcome", "fa") in text for text in sent(session))
    await registry.close()


async def test_non_admin_sees_no_platform_language_toggle_button(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, message(OWNER, "/start"))
    assert not any("Platform language" in b or "زبان پلتفرم" in b for b in button_texts(session))
    await registry.close()


async def test_admin_sees_the_toggle_button_and_can_switch_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, message(ADMIN, "/start"))
    assert any("Platform language: English" in b for b in button_texts(session))
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    assert any(t("master.welcome", "en") in text for text in sent(session))
    await dp.feed_update(bot, message(ADMIN, "/connect_bot"))
    assert any(t("master.connect_help", "en") in text for text in sent(session))
    await registry.close()


async def test_language_switch_persists_across_a_fresh_dispatcher(tmp_path: Path) -> None:
    """The setting lives in data_dir, not in-memory state -- a brand-new process reading the
    same data directory must see the admin's choice too."""
    dp1, bot1, _session1, registry1 = await harness(tmp_path, data_dir=tmp_path)
    await dp1.feed_update(bot1, press(ADMIN, PlatformLangCB(to="en").pack()))
    await registry1.close()

    dp2, bot2, session2, registry2 = await harness(tmp_path, data_dir=tmp_path)
    await dp2.feed_update(bot2, message(OWNER, "/start"))
    assert any(t("master.welcome", "en") in text for text in sent(session2))
    await registry2.close()


async def test_a_non_admin_cannot_switch_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, press(OWNER, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, message(OWNER, "/start"))
    assert any(t("master.welcome", "fa") in text for text in sent(session))
    assert not any(t("master.welcome", "en") in text for text in sent(session))
    await registry.close()


async def test_without_a_data_dir_the_toggle_is_hidden_and_text_stays_persian(tmp_path: Path) -> None:
    """Back-compat for callers that do not pass data_dir (e.g. the pre-existing test harness in
    test_master.py): the pre-connect screens must render exactly as before."""
    dp, bot, session, registry = await harness(tmp_path, data_dir=None)
    await dp.feed_update(bot, message(ADMIN, "/start"))
    assert any(t("master.welcome", "fa") in text for text in sent(session))
    assert not any("Platform language" in b for b in button_texts(session))
    # Even an admin cannot switch it without a data directory to persist the choice in.
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, message(ADMIN, "/start"))
    assert any(t("master.welcome", "fa") in text for text in sent(session))
    await registry.close()


async def test_help_screen_follows_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="help").pack()))
    assert any(t("master.help", "en") in text for text in sent(session))
    await registry.close()


# ---------------------------------------------------------------------- phase 3: my_bots + token
# validation messages (receive_token), same platform-wide language as welcome/connect/help.

async def test_my_bots_empty_state_follows_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="mine").pack()))
    assert any(t("master.my_bots.empty", "en") in text for text in sent(session))
    await registry.close()


async def test_my_bots_title_shows_the_count_in_the_chosen_language(tmp_path: Path) -> None:
    from zikomedia.registry import BotRegistry
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await registry.add(user_id=ADMIN, bot_id=777000, username="files_bot", token="x" * 10)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="mine").pack()))
    assert any("My bots</b> (1)" in text for text in sent(session))
    await registry.close()


async def test_bad_token_message_follows_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, message(ADMIN, "/connect_bot"))
    await dp.feed_update(bot, message(ADMIN, "not-a-token"))
    assert any(t("master.token.invalid_format", "en") in text for text in sent(session))
    await registry.close()


async def test_rejected_token_reason_follows_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path, probe_result="rejected")
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, message(ADMIN, "/connect_bot"))
    await dp.feed_update(bot, message(ADMIN, "777000:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"))
    assert any(t("master.token.reason_rejected", "en") in text for text in sent(session))
    await registry.close()


async def test_cancel_command_follows_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, message(ADMIN, "/cancel"))
    assert any(t("bot.cancelled", "en") in text for text in sent(session))
    await registry.close()


async def test_an_unrecognized_slash_input_while_awaiting_a_token_also_cancels_in_english(tmp_path: Path) -> None:
    """Exercises receive_token's own ``token.startswith("/")`` branch specifically (as opposed to
    the separate Command("cancel") handler above, which intercepts "/cancel" itself first)."""
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, message(ADMIN, "/connect_bot"))
    await dp.feed_update(bot, message(ADMIN, "/not_a_real_command"))
    assert any(t("bot.cancelled", "en") in text for text in sent(session))
    await registry.close()


# ---------------------------------------------------------------------- phase 4: bot-removal
# confirmation flow (ask_rm / rm), same platform-wide language as the rest of this file.

async def test_removal_confirmation_follows_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await registry.add(user_id=ADMIN, bot_id=777000, username="files_bot", token="x" * 10)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="ask_rm", bot_id=777000).pack()))
    assert any("Disconnect bot @files_bot" in text for text in sent(session))
    assert any(b in ("✅ Yes, disconnect", "✖️ Cancel") for b in button_texts(session))
    await registry.close()


async def test_removal_toast_and_resulting_my_bots_list_follow_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await registry.add(user_id=ADMIN, bot_id=777000, username="files_bot", token="x" * 10)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="rm", bot_id=777000).pack()))
    assert await registry.get(777000) is None
    assert any(t("master.rm.done", "en") in text for text in ack_texts(session))
    assert any(t("master.my_bots.empty", "en") in text for text in sent(session))
    await registry.close()


# ---------------------------------------------------------------------- phase 5: bot_card's state
# display and the enable/disable toggle, same platform-wide language as the rest of this file.

async def test_bot_card_running_state_follows_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await registry.add(user_id=ADMIN, bot_id=777000, username="files_bot", token="x" * 10)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="card", bot_id=777000).pack()))
    assert any(t("master.state.running", "en") in text for text in sent(session))
    assert any(b == t("master.btn_toggle_stop", "en") for b in button_texts(session))
    await registry.close()


async def test_toggle_off_shows_the_stopped_toast_and_state_in_english(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await registry.add(user_id=ADMIN, bot_id=777000, username="files_bot", token="x" * 10)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="toggle", bot_id=777000).pack()))
    assert any(t("master.toggle.stopped", "en") in text for text in ack_texts(session))
    assert any(t("master.state.paused", "en") in text for text in sent(session))
    assert any(b == t("master.btn_toggle_start", "en") for b in button_texts(session))
    await registry.close()


async def test_toggle_on_an_admin_disabled_bot_shows_the_locked_alert_in_english(tmp_path: Path) -> None:
    dp, bot, session, registry = await harness(tmp_path, data_dir=tmp_path)
    await registry.add(user_id=ADMIN, bot_id=777000, username="files_bot", token="x" * 10)
    assert await registry.set_tenant_enabled(777000, False, by_admin=True)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="toggle", bot_id=777000).pack()))
    assert any(t("master.toggle.admin_locked", "en") in text for text in ack_texts(session))
    await registry.close()


# ---------------------------------------------------------------------- phase 6: bot_card's stats
# and plan section, same platform-wide language -- needs a REAL running FilesController (not
# controller=None like the harness above), so a second, heavier harness is used just for these.

def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def full_harness(tmp: Path) -> tuple[Any, Any, Any, Any, BotRegistry]:
    settings = SimpleNamespace(database_path=tmp / "ziko.sqlite3", admin_ids=frozenset({ADMIN}))
    registry_stub = SimpleNamespace(list_tenants=None, set_tenant_enabled=None)
    environ = {"ZM_ENABLED": "1", "ZM_PUBLIC_URL": "https://files.example.com",
              "ZM_BIND": f"127.0.0.1:{_free_port()}"}
    ctl = FilesController(settings=settings, registry=registry_stub, manager=FakeManager(), environ=environ)
    running, error = await ctl.apply()
    assert running, error
    registry = BotRegistry(tmp / "bots.sqlite3", tmp / "bot-tokens.key", max_per_user=1)
    await registry.initialize()

    async def probe(_token: str) -> Any:
        return "invalid"

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(create_master_router(
        registry=registry, manager=FakeManager(), controller=ctl, admin_ids=frozenset({ADMIN}),
        master_bot_id=MASTER_ID, probe=probe, data_dir=tmp))
    session = _build_recording_session()
    bot = Bot(token="555000:" + "B" * 35, session=session)
    return dp, bot, session, registry, ctl


async def test_bot_card_stats_and_plan_section_follow_the_platform_language(tmp_path: Path) -> None:
    dp, bot, session, registry, ctl = await full_harness(tmp_path)
    await registry.add(user_id=ADMIN, bot_id=777000, username="files_bot", token="x" * 10)
    await dp.feed_update(bot, press(ADMIN, PlatformLangCB(to="en").pack()))
    await dp.feed_update(bot, press(ADMIN, MenuCB(action="card", bot_id=777000).pack()))
    texts = sent(session)
    assert any(t("master.card.stats_title", "en") in text for text in texts)
    assert any("Users: 0 (active: 0)" in text for text in texts)
    assert any(t("master.card.plan_none", "en") in text for text in texts)
    assert any(b == t("master.btn_upgrade_plan", "en") for b in button_texts(session))
    assert any(b == t("master.btn_refresh", "en") for b in button_texts(session))
    assert any(b == t("master.btn_delete_bot", "en") for b in button_texts(session))
    assert any(b == t("master.btn_back_to_my_bots", "en") for b in button_texts(session))
    await ctl.close()
    await registry.close()
