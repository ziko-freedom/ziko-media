"""Telegram file -> stored blob -> link, with a fake Bot (no network)."""
from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("aiosqlite")

from zikomedia.ingest import IngestError, extract, safe_name  # noqa: E402
from files_helpers import FakeBot, document_message, make_service  # noqa: E402


async def test_upload_is_stored_and_linked(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    bot = FakeBot({"f1": b"A" * 700_000})
    files = svc.for_tenant(5)
    result = await svc.ingestor.ingest(bot, files, extract(document_message("f1", "U1", 700_000)), uploader_id=9)
    assert result.file.size == 700_000 and not result.deduplicated
    assert (await svc.store.resolve_link(result.token)).state == "ok"
    assert svc.backend.exists(result.file.storage_key)
    assert list(svc.backend.incoming.iterdir()) == []
    await svc.store.close()


async def test_same_telegram_file_is_not_downloaded_twice_within_a_tenant(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    bot = FakeBot({"f1": b"A" * 1000})
    message = document_message("f1", "U1", 1000)
    await svc.ingestor.ingest(bot, svc.for_tenant(5), extract(message), uploader_id=9)
    again = await svc.ingestor.ingest(bot, svc.for_tenant(5), extract(message), uploader_id=9)
    assert again.deduplicated and bot.downloads == 1
    other = await svc.ingestor.ingest(bot, svc.for_tenant(6), extract(message), uploader_id=9)
    assert not other.deduplicated and bot.downloads == 2  # no cross-tenant reuse
    await svc.store.close()


@pytest.mark.parametrize(("file_id", "size"), [("f1", 50 * 1024 * 1024), ("too-big", None)])
async def test_files_above_the_web_limit_stay_in_telegram(tmp_path: Path, file_id: str, size: int | None) -> None:
    svc = await make_service(tmp_path)
    bot = FakeBot({"f1": b"x"})
    result = await svc.ingestor.ingest(bot, svc.for_tenant(5), extract(document_message(file_id, "U", size)),
                                       uploader_id=9)
    assert result.file.storage == "telegram" and result.file.tg_file_id == file_id
    assert not result.file.web_downloadable and bot.downloads == 0
    assert (await svc.for_tenant(5).usage())["stored"] == 0  # no server storage used
    view = await svc.store.resolve_link(result.token)
    assert view.state == "ok" and view.telegram_only
    await svc.store.close()


async def test_owner_size_cap_and_unlimited(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    bot = FakeBot({"f1": b"x"})
    await files.update_settings("owner:7", max_file_mb=10)
    with pytest.raises(IngestError) as caught:
        await svc.ingestor.ingest(bot, files, extract(document_message("f1", "U", 50 * 1024 * 1024)), uploader_id=9)
    assert caught.value.code == "too_large" and caught.value.info["limit_mb"] == 10
    await files.update_settings("owner:7", max_file_mb=None)  # unlimited again
    assert (await files.settings()).max_file_mb == 0
    result = await svc.ingestor.ingest(bot, files, extract(document_message("f1", "U", 3 * 1024 ** 3)), uploader_id=9)
    assert result.file.storage == "telegram" and result.file.size == 3 * 1024 ** 3
    await svc.store.close()


async def test_quota_overflow_falls_back_to_telegram_and_unlimited_quota(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    await files.update_settings("admin:1", quota_mb=1)
    bot = FakeBot({"small": b"s" * 10, "big": b"b" * 1_100_000})
    small = await svc.ingestor.ingest(bot, files, extract(document_message("small", "U1", None)), uploader_id=9)
    assert small.file.storage == "local"
    big = await svc.ingestor.ingest(bot, files, extract(document_message("big", "U2", None)), uploader_id=9)
    assert big.file.storage == "telegram"  # over quota: kept in Telegram instead of being refused
    assert list(svc.backend.incoming.iterdir()) == []
    await files.update_settings("admin:1", quota_mb=0)  # 0 = unlimited
    assert (await files.settings()).quota_mb == 0
    again = await svc.ingestor.ingest(bot, files, extract(document_message("big", "U3", None)), uploader_id=9)
    assert again.file.storage == "local"
    await files.update_settings("admin:1", suspended=True)
    with pytest.raises(IngestError) as caught:
        await svc.ingestor.ingest(bot, files, extract(document_message("small", "U1", None)), uploader_id=9)
    assert caught.value.code == "suspended"
    await svc.store.close()


async def test_low_disk_space_falls_back_to_telegram_only(tmp_path: Path) -> None:
    """Protects the shared SQLite database: an unapproved flood of bots must not be able to fill
    the disk, since every tenant writes to the same database file."""
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    bot = FakeBot({"f": b"x" * 1000})
    svc.backend.FREE_SPACE_MARGIN_MB = 1  # keep the test from depending on the real free space
    svc.backend.has_room_for = lambda size: False
    result = await svc.ingestor.ingest(bot, files, extract(document_message("f", "U1", None)), uploader_id=9)
    assert result.file.storage == "telegram"
    assert list(svc.backend.incoming.iterdir()) == []  # nothing was written to disk
    svc.backend.has_room_for = lambda size: True  # disk freed up again
    again = await svc.ingestor.ingest(bot, files, extract(document_message("f", "U2", None)), uploader_id=9)
    assert again.file.storage == "local"
    await svc.store.close()


def test_file_names_are_sanitised() -> None:
    assert "/" not in safe_name("../../etc/passwd", "x") and "\\" not in safe_name("a\\b", "x")
    assert safe_name("\u202egpj.exe", "x") == "gpj.exe"
    assert safe_name("", "fallback") == "fallback"
    long = safe_name("a" * 300 + ".pdf", "x")
    assert len(long) <= 180 and long.endswith(".pdf")


def test_stickers_and_text_are_not_storable() -> None:
    message = document_message("f", "u", 1)
    message.document = None
    assert extract(message) is None
