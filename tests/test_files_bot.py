"""Telegram router: uploads reach ZIKO Media, everything else reaches the existing routers."""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("aiogram")
pytest.importorskip("aiosqlite")

from aiogram import Bot, Dispatcher, Router  # noqa: E402
from aiogram.fsm.storage.memory import MemoryStorage  # noqa: E402
from aiogram.types import Message, Update  # noqa: E402

from conftest import _build_recording_session  # noqa: E402
from files_helpers import make_service, store_blob  # noqa: E402
from zikomedia.bot import FilesCB  # noqa: E402
from zikomedia.delivery import CommentCB  # noqa: E402

OWNER, STRANGER = 7, 8
TOKEN = "123456:" + "A" * 35


_counter = iter(range(1, 10_000))


def update(user_id: int, *, text: str | None = None, document: bool = False) -> Update:
    n = next(_counter)
    message: dict[str, Any] = {
        "message_id": n, "date": int(datetime(2026, 11, 27, tzinfo=UTC).timestamp()),
        "chat": {"id": user_id, "type": "private", "first_name": "u"},
        "from": {"id": user_id, "is_bot": False, "first_name": "u"},
    }
    if text is not None:
        message["text"] = text
        if text.startswith("/"):
            message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    if document:
        message["document"] = {"file_id": "f", "file_unique_id": "u", "file_size": 10, "file_name": "a.txt"}
    return Update.model_validate({"update_id": n, "message": message})


def press(user_id: int, data: str) -> Update:
    n = next(_counter)
    return Update.model_validate({"update_id": n, "callback_query": {
        "id": f"cb{n}", "from": {"id": user_id, "is_bot": False, "first_name": "u"},
        "chat_instance": "x", "data": data,
        "message": {"message_id": n, "date": 1795700000, "chat": {"id": user_id, "type": "private"},
                    "from": {"id": OWNER, "is_bot": True, "first_name": "bot"}, "text": "file"}}})


async def harness(tmp: Path, policy: str = "owner") -> tuple[Any, Dispatcher, Bot, list[str], Any]:
    svc = await make_service(tmp)
    await svc.for_tenant(101).update_settings("t", upload_policy=policy)
    seen: list[str] = []
    fallback = Router(name="existing")

    @fallback.message()
    async def existing(message: Message) -> None:
        seen.append(message.text or "media")

    dp = Dispatcher(storage=MemoryStorage())
    dp.include_router(svc.create_router(tenant_id=101, owner_ids=frozenset({OWNER})))
    dp.include_router(fallback)
    session = _build_recording_session()
    return svc, dp, Bot(token=TOKEN, session=session), seen, session


async def test_owner_upload_is_taken_by_files(tmp_path: Path) -> None:
    svc, dp, bot, seen, session = await harness(tmp_path)
    await dp.feed_update(bot, update(OWNER, document=True))
    assert seen == []  # consumed by the files router
    assert any(name == "SendMessage" for name, _ in session.calls)
    await svc.store.close()


async def test_stranger_upload_and_text_fall_through(tmp_path: Path) -> None:
    svc, dp, bot, seen, _session = await harness(tmp_path)
    await dp.feed_update(bot, update(STRANGER, document=True))
    await dp.feed_update(bot, update(OWNER, text="hello"))
    assert seen == ["media", "hello"]
    await svc.store.close()


async def test_everyone_policy_and_disabled_tenant(tmp_path: Path) -> None:
    svc, dp, bot, seen, _session = await harness(tmp_path, policy="everyone")
    await dp.feed_update(bot, update(STRANGER, document=True))
    assert seen == []
    await svc.for_tenant(101).update_settings("t", enabled=False)
    await dp.feed_update(bot, update(OWNER, document=True))
    assert seen == ["media"]  # feature off: previous behaviour
    await svc.store.close()


async def test_panel_command_only_for_owner(tmp_path: Path) -> None:
    svc, dp, bot, seen, session = await harness(tmp_path, policy="everyone")
    await dp.feed_update(bot, update(STRANGER, text="/panel"))
    assert seen == ["/panel"]
    await dp.feed_update(bot, update(OWNER, text="/panel"))
    sent = [payload.get("text", "") for name, payload in session.calls if name == "SendMessage"]
    assert any("/panel/login?t=" in text for text in sent)
    await svc.store.close()


async def test_upload_shows_no_web_link_when_platform_is_telegram_only(tmp_path: Path) -> None:
    svc, dp, bot, _seen, session = await harness(tmp_path)
    svc.store.defaults["max_file_mb"] = 0  # ZM_MAX_MB=0: Telegram-only for every bot
    await dp.feed_update(bot, update(OWNER, document=True))
    sent = [payload.get("text", "") for name, payload in session.calls if name == "SendMessage"]
    assert any("فایل ذخیره شد" in text for text in sent)  # the upload itself still succeeded
    assert not any("دانلود مستقیم" in text or "/d/" in text for text in sent)
    await svc.store.close()


async def test_regenerating_a_link_also_respects_telegram_only_mode(tmp_path: Path) -> None:
    """A file stored locally while the web limit was still > 0 must stop offering a web link the
    moment the admin switches the platform to Telegram-only -- it must not keep the web link
    forever just because that is how it happened to be stored at upload time."""
    svc, dp, bot, _seen, session = await harness(tmp_path)
    record = await store_blob(svc, 101, b"x" * 100, name="old.pdf", unique="OLD")
    assert record.web_downloadable
    svc.store.defaults["max_file_mb"] = 0  # admin now switches the platform to Telegram-only
    await dp.feed_update(bot, press(OWNER, FilesCB(action="new", file_id=record.id).pack()))
    sent = [payload.get("text", "") for name, payload in session.calls if name == "SendMessage"]
    assert any("لینک جدید" in text for text in sent)
    assert not any("دانلود مستقیم" in text or "/d/" in text for text in sent)
    await svc.store.close()


async def test_a_comment_is_recorded_even_when_no_admin_can_be_reached(tmp_path: Path) -> None:
    """The comment's own text must never exist only inside a Telegram message nobody got: if no
    admin has started this bot's chat (every send_message raises, as in this test's default
    recording session), the comment is still readable later from the audit log."""
    svc, dp, bot, _seen, session = await harness(tmp_path)
    record = await store_blob(svc, 101, b"x" * 100, name="f.pdf", unique="U1")
    await dp.feed_update(bot, press(STRANGER, CommentCB(file_id=record.id).pack()))
    await dp.feed_update(bot, update(STRANGER, text="این فایل عالی بود"))
    entries = await svc.for_tenant(101).audit_log()
    comments = [e for e in entries if e["action"] == "comment"]
    assert len(comments) == 1
    assert comments[0]["detail"] == "این فایل عالی بود"
    assert comments[0]["target"] == str(record.id)
    await svc.store.close()


async def test_an_empty_comment_is_not_recorded(tmp_path: Path) -> None:
    svc, dp, bot, _seen, session = await harness(tmp_path)
    record = await store_blob(svc, 101, b"x" * 100, name="f.pdf", unique="U2")
    await dp.feed_update(bot, press(STRANGER, CommentCB(file_id=record.id).pack()))
    await dp.feed_update(bot, update(STRANGER, text="   "))
    entries = await svc.for_tenant(101).audit_log()
    assert not [e for e in entries if e["action"] == "comment"]
    await svc.store.close()
