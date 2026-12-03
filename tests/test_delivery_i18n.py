"""Language-aware delivery: deliver() replies in the tenant's chosen language (i18n Phase 1)."""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

pytest.importorskip("aiogram")
pytest.importorskip("aiosqlite")

from zikomedia.delivery import deliver  # noqa: E402
from zikomedia.i18n import t  # noqa: E402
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
        return SimpleNamespace(status=self.member_status)

    def texts(self) -> list[str]:
        return [k.get("text", "") for _n, k in self.calls]


async def setup(tmp: Path, *, language: str = "fa") -> tuple[Any, Any, str]:
    svc = await make_service(tmp)
    files = svc.for_tenant(101)
    await files.update_settings("admin:1", language=language)
    record = await store_blob(svc, 101, b"data", name="a.pdf")
    _link, token = await files.create_link(record.id, created_by=7, max_downloads=2)
    return svc, files, token


async def test_an_english_tenant_gets_the_exhausted_message_in_english(tmp_path: Path) -> None:
    svc, _files, token = await setup(tmp_path, language="en")
    bot = TgBot()
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token)  # 1st: ok
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token)  # 2nd: ok
    outcome = await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token)  # 3rd: exhausted
    assert outcome == "exhausted"
    assert t("state.exhausted", "en") in bot.texts()
    assert t("state.exhausted", "fa") not in bot.texts()
    await svc.store.close()


async def test_a_persian_tenant_gets_the_exhausted_message_in_persian_by_default(tmp_path: Path) -> None:
    svc, _files, token = await setup(tmp_path)  # default language: fa
    bot = TgBot()
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token)
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token)
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token)
    assert t("state.exhausted", "fa") in bot.texts()
    await svc.store.close()


async def test_an_unknown_link_is_reported_in_the_requesting_tenants_language(tmp_path: Path) -> None:
    """tenant 202 never created this link (test_links_of_other_bots_are_unknown's scenario in
    test_delivery.py), but it still has ITS OWN language setting to reply in."""
    svc, _files, token = await setup(tmp_path, language="fa")
    await svc.for_tenant(202).update_settings("admin:1", language="en")
    bot = TgBot()
    outcome = await deliver(bot, svc, tenant_id=202, chat_id=USER, user_id=USER, token=token)
    assert outcome == "not_found"
    assert t("state.not_found", "en") in bot.texts()
    await svc.store.close()


async def test_forced_join_button_text_follows_the_tenants_language(tmp_path: Path) -> None:
    svc, files, token = await setup(tmp_path, language="en")
    await files.add_required_channel(chat_id=-1001, title="News", invite_url="https://t.me/news", actor="o")
    bot = TgBot(member_status="left")
    await deliver(bot, svc, tenant_id=101, chat_id=USER, user_id=USER, token=token)
    markup = [k["reply_markup"] for n, k in bot.calls if n == "send_message" and "reply_markup" in k][-1]
    button_texts = [b.text for row in markup.inline_keyboard for b in row]
    assert any("Join" in txt or "I joined" in txt for txt in button_texts)
    assert not any("عضویت" in txt for txt in button_texts)
    await svc.store.close()
