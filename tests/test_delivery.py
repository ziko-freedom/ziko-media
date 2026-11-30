"""Delivery inside Telegram (fake bot, no network)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("aiogram")
pytest.importorskip("aiosqlite")

from zikomedia.delivery import deliver, delete_sweeper, missing_channels  # noqa: E402
from files_helpers import make_service, store_blob  # noqa: E402

USER = 8


class TgBot:
    def __init__(self, member_status: str = "member") -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.member_status = member_status
        self._next = 100

    def _msg(self) -> Any:
        self._next += 1
        return SimpleNamespace(message_id=self._next)

    def __getattr__(self, name: str) -> Any:
        if name.startswith("send_"):
            async def sender(*args: Any, **kwargs: Any) -> Any:
                if args:
                    kwargs = {"chat_id": args[0], "text": args[1] if len(args) > 1 else "", **kwargs}
                self.calls.append((name, kwargs))
                return self._msg()
            return sender
        raise AttributeError(name)

    async def get_chat_member(self, chat_id: int, user_id: int) -> Any:
        self.calls.append(("get_chat_member", {"chat_id": chat_id}))
        return SimpleNamespace(status=self.member_status)

    async def delete_message(self, chat_id: int, message_id: int) -> bool:
        self.calls.append(("delete_message", {"chat_id": chat_id, "message_id": message_id}))
        return True

    def names(self) -> list[str]:
        return [n for n, _ in self.calls]


async def setup(tmp: Path) -> tuple[Any, Any, str]:
    svc = await make_service(tmp)
    files = svc.for_tenant(101)
    record = await store_blob(svc, 101, b"data", name="a.pdf")
    _link, token = await files.create_link(record.id, created_by=7, max_downloads=2)
    return svc, files, token


async def test_delivers_the_file_and_counts_it(tmp_path: Path) -> None:
    svc, files, token = await setup(tmp_path)
    bot = TgBot()
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "ok"
    assert "send_document" in bot.names()  # stored before Telegram copies: sent from the server file
    assert (await svc.store.resolve_link(token)).link.downloads == 1
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "ok"
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "exhausted"
    await svc.store.close()


async def test_links_of_other_bots_are_unknown(tmp_path: Path) -> None:
    svc, _files, token = await setup(tmp_path)
    bot = TgBot()
    assert await deliver(bot, svc, tenant_id=202, chat_id=USER, user_id=USER, token=token) == "not_found"
    assert "send_document" not in bot.names()
    await svc.store.close()


async def test_forced_join_blocks_until_joined(tmp_path: Path) -> None:
    svc, files, token = await setup(tmp_path)
    await files.add_required_channel(chat_id=-1001, title="News", invite_url="https://t.me/news", actor="o")
    bot = TgBot(member_status="left")
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "join"
    join = [k for n, k in bot.calls if n == "send_message"][-1]
    assert "reply_markup" in join and "send_document" not in bot.names()
    bot.member_status = "member"
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "ok"
    assert await missing_channels(TgBot("administrator"), await files.required_channels(), USER) == []
    await svc.store.close()


async def test_password_protection_and_copy_protection(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    record = await files.add_telegram_file(uploader_id=7, size=10, name="v.mp4", mime="video/mp4", kind="video",
                                           expires_at=None, tg_file_id="TGVIDEO")
    _link, token = await files.create_link(record.id, created_by=7, password="pass1234")
    await files.update_settings("o", protect_content=True)
    bot = TgBot()
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "password"
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token,
                         password_ok=True) == "ok"
    sent = [k for n, k in bot.calls if n == "send_video"][-1]
    assert sent["video"] == "TGVIDEO" and sent["protect_content"] is True
    await svc.store.close()


async def test_autodelete_schedules_and_sweeper_deletes(tmp_path: Path) -> None:
    import asyncio
    svc, files, token = await setup(tmp_path)
    await files.update_settings("o", autodelete_seconds=30)
    bot = TgBot()
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token)
    rows = await svc.store._fetchall("SELECT message_id FROM scheduled_deletes WHERE tenant_id = 101")
    assert len(rows) == 2  # the file and the notice
    await svc.store._tx(lambda conn: conn.execute("UPDATE scheduled_deletes SET delete_at = '2000-01-01T00:00:00Z'"))
    task = asyncio.create_task(delete_sweeper(lambda: svc, bot, 101, interval=0.01))
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert bot.names().count("delete_message") == 2 and await files.due_deletes() == []
    await svc.store.close()


async def test_bundles_are_delivered_in_order(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    ids = []
    for i in range(3):
        rec = await files.add_telegram_file(uploader_id=7, size=1, name=f"f{i}", mime="application/pdf",
                                            kind="document", expires_at=None, tg_file_id=f"TG{i}")
        ids.append(rec.id)
    _link, token = await files.create_bundle_link(ids, created_by=7)
    bot = TgBot()
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "ok"
    assert [k["document"] for n, k in bot.calls if n == "send_document"] == ["TG0", "TG1", "TG2"]
    await svc.store.close()


async def test_auto_named_file_is_delivered_without_a_caption(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    real = await store_blob(svc, 101, b"data", name="invoice.pdf", unique="U1")
    made_up = await store_blob(svc, 101, b"pix", name="photo_U2.jpg", unique="U2", kind="photo",
                               mime="image/jpeg", auto_named=True)
    bot = TgBot()
    _link, real_token = await files.create_link(real.id, created_by=7)
    _link, made_up_token = await files.create_link(made_up.id, created_by=7)
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=real_token)
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=made_up_token)
    sent = [k for n, k in bot.calls if n in ("send_document", "send_photo")]
    assert sent[0].get("caption") == "invoice.pdf"  # a real name is still shown
    assert "caption" not in sent[1]  # a name we made up ourselves is not
    await svc.store.close()


async def test_sticker_delivery_has_no_caption(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    record = await files.add_telegram_file(uploader_id=7, size=10, name="sticker_U1.webp", mime="image/webp",
                                           kind="sticker", expires_at=None, tg_file_id="TGSTICK",
                                           auto_named=True)
    _link, token = await files.create_link(record.id, created_by=7)
    bot = TgBot()
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "ok"
    sent = [k for n, k in bot.calls if n == "send_sticker"][-1]
    assert sent["sticker"] == "TGSTICK" and "caption" not in sent
    await svc.store.close()


async def test_delivery_sends_a_view_panel_with_counts(tmp_path: Path) -> None:
    svc, files, token = await setup(tmp_path)
    bot = TgBot()
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "ok"
    panels = [k for n, k in bot.calls if n == "send_message" and "تعداد بازدید" in k.get("text", "")]
    assert panels and "1" in panels[-1]["text"]  # one delivery so far
    buttons = [b.text for row in panels[-1]["reply_markup"].inline_keyboard for b in row]
    assert "🗑 حذف" in buttons and "💬 ارسال نظر" in buttons and "0 like" in buttons and "0 dislike" in buttons
    await svc.store.close()


async def test_view_panel_is_not_sent_on_failed_delivery(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    record = await files.add_telegram_file(uploader_id=7, size=10, name="v.mp4", mime="video/mp4", kind="video",
                                           expires_at=None, tg_file_id="BAD")
    _link, token = await files.create_link(record.id, created_by=7)

    class FailingBot(TgBot):
        async def send_video(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("boom")

    bot = FailingBot()
    assert await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token) == "failed"
    assert not any("تعداد بازدید" in k.get("text", "") for n, k in bot.calls if n == "send_message")
    await svc.store.close()
