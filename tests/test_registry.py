"""Child bot registry: encrypted tokens, ownership and limits."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from zikomedia.registry import BotRegistry, BotTaken, LimitReached  # noqa: E402

TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw1"


async def registry(tmp: Path, max_per_user: int = 1) -> BotRegistry:
    reg = BotRegistry(tmp / "bots.sqlite3", tmp / "bot-tokens.key", max_per_user=max_per_user)
    await reg.initialize()
    return reg


async def test_tokens_are_encrypted_at_rest_and_decrypt_after_reopen(tmp_path: Path) -> None:
    reg = await registry(tmp_path)
    record = await reg.add(user_id=7, bot_id=123456789, username="my_bot", token=TOKEN)
    assert record.token == "" and "AAH" not in repr(record)
    await reg.close()
    dump = "\n".join(sqlite3.connect(tmp_path / "bots.sqlite3").iterdump())
    assert TOKEN not in dump and TOKEN.split(":")[1] not in dump
    assert oct((tmp_path / "bot-tokens.key").stat().st_mode & 0o777) == "0o600"
    again = await registry(tmp_path)
    assert (await again.get(123456789, reveal=True)).token == TOKEN
    await again.close()


async def test_a_bot_belongs_to_one_user(tmp_path: Path) -> None:
    reg = await registry(tmp_path)
    await reg.add(user_id=7, bot_id=1001, username="a_bot", token=TOKEN)
    with pytest.raises(BotTaken):
        await reg.add(user_id=8, bot_id=1001, username="a_bot", token=TOKEN)
    refreshed = await reg.add(user_id=7, bot_id=1001, username="a_bot_new", token=TOKEN)
    assert refreshed.username == "a_bot_new"  # the owner may refresh their own token
    assert [r.bot_id for r in await reg.list_tenants(user_id=8)] == []
    await reg.close()


async def test_per_user_limit_and_admin_exemption(tmp_path: Path) -> None:
    reg = await registry(tmp_path, max_per_user=1)
    await reg.add(user_id=7, bot_id=1001, username="a", token=TOKEN)
    with pytest.raises(LimitReached):
        await reg.add(user_id=7, bot_id=1002, username="b", token=TOKEN)
    await reg.add(user_id=7, bot_id=1002, username="b", token=TOKEN, unlimited=True)
    assert len(await reg.list_tenants(user_id=7)) == 2
    await reg.close()


async def test_enable_disable_and_remove(tmp_path: Path) -> None:
    reg = await registry(tmp_path)
    await reg.add(user_id=7, bot_id=1001, username="a", token=TOKEN)
    assert await reg.set_tenant_enabled(1001, False)
    assert (await reg.get(1001)).enabled is False
    assert await reg.remove(1001) and await reg.get(1001) is None
    assert not await reg.remove(1001)
    await reg.close()
