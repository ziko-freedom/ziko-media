"""Schema v2: upgrade from v1, bundles, Telegram-only files, forced-join channels, scheduled deletes."""
from __future__ import annotations

import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from zikomedia.migrations import LATEST, MIGRATIONS  # noqa: E402
from zikomedia.store import FileStore  # noqa: E402
from files_helpers import Clock, make_service, store_blob  # noqa: E402


async def test_upgrade_from_v1_keeps_settings_and_adds_columns(tmp_path: Path) -> None:
    path = tmp_path / "files.sqlite3"
    db = sqlite3.connect(path)
    db.executescript(MIGRATIONS[0][1] + "\nPRAGMA user_version=1;")
    db.execute("INSERT INTO tenant_settings (tenant_id, upload_policy, quota_mb, brand_name, updated_at) "
               "VALUES (5, 'everyone', 300, 'Shop', '2026-11-27T00:00:00Z')")
    db.commit()
    db.close()
    store = FileStore(path)
    await store.initialize()
    assert await store.schema_version() == LATEST  # v1 -> latest in one upgrade (currently 3)
    settings = await store.for_tenant(5).settings()
    assert (settings.upload_policy, settings.quota_mb, settings.brand_name) == ("everyone", 300, "Shop")
    assert settings.protect_content is False and settings.autodelete_seconds == 0
    await store.for_tenant(5).update_settings("t", quota_mb=0, protect_content=True, autodelete_seconds=60)
    settings = await store.for_tenant(5).settings()
    assert settings.quota_mb == 0 and settings.protect_content and settings.autodelete_seconds == 60
    assert settings.per_user_quota_mb == 0  # added in schema v3; default for pre-existing tenants
    await store.close()
    assert (tmp_path / "files.sqlite3.pre-v1-upgrade.bak").exists()


async def test_fresh_database_gets_no_pre_migration_snapshot(tmp_path: Path) -> None:
    path = tmp_path / "files.sqlite3"
    store = FileStore(path)
    await store.initialize()
    assert await store.schema_version() == LATEST
    await store.close()
    assert not any(tmp_path.glob("*.bak"))


async def test_bundle_link_survives_partial_deletion(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    records = [await store_blob(svc, 101, bytes([i]) * 20, name=f"f{i}") for i in range(3)]
    link, token = await files.create_bundle_link([r.id for r in records], created_by=7)
    view = await svc.store.resolve_link(token)
    assert view.state == "ok" and [i.name for i in view.items] == ["f0", "f1", "f2"]
    await svc.delete_files(files, [records[0].id], actor="t")
    view = await svc.store.resolve_link(token)
    assert view.state == "ok" and [i.name for i in view.items] == ["f1", "f2"]
    await svc.delete_files(files, [records[1].id, records[2].id], actor="t")
    assert (await svc.store.resolve_link(token)).state == "deleted"
    other = await store_blob(svc, 202, b"other", name="x")
    with pytest.raises(Exception, match="not found"):
        await files.create_bundle_link([records[0].id, other.id], created_by=7)  # other tenant's file
    await svc.store.close()


async def test_telegram_only_files(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    record = await files.add_telegram_file(uploader_id=7, size=3 * 1024 ** 3, name="movie.mkv",
                                           mime="video/x-matroska", kind="video", expires_at=None, tg_file_id="TG1")
    assert record.storage == "telegram" and not record.web_downloadable
    assert (await files.get_file(record.id)) is not None
    assert (await svc.for_tenant(202).get_file(record.id)) is None
    assert (await files.usage())["stored"] == 0 and (await files.usage())["files"] == 1
    _link, token = await files.create_link(record.id, created_by=7)
    view = await svc.store.resolve_link(token)
    assert view.state == "ok" and view.telegram_only
    await svc.store.close()


async def test_required_channels_are_per_bot_and_limited(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(101)
    for i in range(5):
        await files.add_required_channel(chat_id=-100 - i, title=f"c{i}", invite_url=f"https://t.me/c{i}", actor="o")
    with pytest.raises(ValueError):
        await files.add_required_channel(chat_id=-200, title="x", invite_url="https://t.me/x", actor="o")
    with pytest.raises(ValueError):
        await files.add_required_channel(chat_id=-100, title="x", invite_url="http://evil", actor="o")
    assert len(await files.required_channels()) == 5 and await svc.for_tenant(202).required_channels() == []
    record = await store_blob(svc, 101, b"x")
    _link, token = await files.create_link(record.id, created_by=7)
    assert (await svc.store.resolve_link(token)).telegram_only  # membership is only checked in Telegram
    assert await files.remove_required_channel(-100, actor="o")
    assert not await svc.for_tenant(202).remove_required_channel(-101, actor="o")
    await svc.store.close()


async def test_scheduled_deletes(tmp_path: Path) -> None:
    clock = Clock()
    svc = await make_service(tmp_path, clock)
    files = svc.for_tenant(101)
    await files.schedule_deletes(55, [1, 2], 60)
    assert await files.due_deletes() == []
    clock.now += timedelta(seconds=61)
    due = await files.due_deletes()
    assert [(c, m) for _r, c, m in due] == [(55, 1), (55, 2)]
    assert await svc.for_tenant(202).due_deletes() == []
    await files.forget_deletes(r for r, _c, _m in due)
    assert await files.due_deletes() == []
    await svc.store.close()
