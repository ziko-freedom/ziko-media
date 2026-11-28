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


async def test_admin_disable_sticks_against_the_owners_own_toggle(tmp_path: Path) -> None:
    """An admin-level disable must not be reversible by the owner's own on/off switch."""
    reg = await registry(tmp_path)
    await reg.add(user_id=7, bot_id=1001, username="a", token=TOKEN)

    # The owner stopping/starting their own bot is unaffected while nothing is locked.
    assert await reg.set_tenant_enabled(1001, False)
    assert (await reg.get(1001)).enabled is False and (await reg.get(1001)).locked_by_admin is False
    assert await reg.set_tenant_enabled(1001, True)
    assert (await reg.get(1001)).enabled is True

    # An admin disable locks it: the owner's own re-enable is refused (and does nothing).
    assert await reg.set_tenant_enabled(1001, False, by_admin=True)
    record = await reg.get(1001)
    assert record.enabled is False and record.locked_by_admin is True
    assert not await reg.set_tenant_enabled(1001, True)  # owner's attempt: refused
    assert (await reg.get(1001)).enabled is False and (await reg.get(1001)).locked_by_admin is True

    # Only another admin action (by_admin=True) clears the lock.
    assert await reg.set_tenant_enabled(1001, True, by_admin=True)
    record = await reg.get(1001)
    assert record.enabled is True and record.locked_by_admin is False
    assert await reg.set_tenant_enabled(1001, False)  # the owner can stop it again normally
    assert await reg.set_tenant_enabled(1001, True)  # ...and start it again: no lock left behind
    await reg.close()


async def test_locked_by_admin_column_is_added_to_an_existing_database(tmp_path: Path) -> None:
    """A bots.sqlite3 created before this column existed must upgrade in place, not break."""
    path = tmp_path / "bots.sqlite3"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE bots (bot_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, username TEXT NOT NULL, "
        "token TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL)")
    conn.execute("INSERT INTO bots VALUES (1001, 7, 'a', 'enc', 1, '2026-01-01T00:00:00Z')")
    conn.commit()
    conn.close()
    reg = await registry(tmp_path)
    record = await reg.get(1001)
    assert record.enabled is True and record.locked_by_admin is False
    assert await reg.set_tenant_enabled(1001, False, by_admin=True)
    assert (await reg.get(1001)).locked_by_admin is True
    await reg.close()
