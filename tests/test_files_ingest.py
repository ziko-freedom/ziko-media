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
async def test_size_limits(tmp_path: Path, file_id: str, size: int | None) -> None:
    svc = await make_service(tmp_path)
    bot = FakeBot({"f1": b"x"})
    with pytest.raises(IngestError) as caught:
        await svc.ingestor.ingest(bot, svc.for_tenant(5), extract(document_message(file_id, "U", size)),
                                  uploader_id=9)
    assert caught.value.code == "too_large"
    await svc.store.close()


async def test_quota_and_suspension(tmp_path: Path) -> None:
    svc = await make_service(tmp_path)
    files = svc.for_tenant(5)
    await files.update_settings("admin:1", quota_mb=1)
    bot = FakeBot({"small": b"s" * 10, "big": b"b" * 1_100_000})
    await svc.ingestor.ingest(bot, files, extract(document_message("small", "U1", None)), uploader_id=9)
    with pytest.raises(IngestError) as caught:
        await svc.ingestor.ingest(bot, files, extract(document_message("big", "U2", None)), uploader_id=9)
    assert caught.value.code == "quota"
    assert list(svc.backend.incoming.iterdir()) == []  # the partial upload was removed
    await files.update_settings("admin:1", suspended=True)
    with pytest.raises(IngestError) as caught:
        await svc.ingestor.ingest(bot, files, extract(document_message("small", "U1", None)), uploader_id=9)
    assert caught.value.code == "suspended"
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
