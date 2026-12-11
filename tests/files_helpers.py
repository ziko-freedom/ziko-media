"""Shared helpers for the ZIKO Media tests (no network, no real Telegram)."""
from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from zikomedia.backend import LocalBackend
from zikomedia.config import FilesConfig
from zikomedia.service import FilesService
from zikomedia.store import FileStore


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def make_config(tmp: Path, **overrides: Any) -> FilesConfig:
    values: dict[str, Any] = dict(
        enabled=True, public_url="http://127.0.0.1:8095", bind_host="127.0.0.1", bind_port=8095,
        storage_dir=tmp / "files", db_path=tmp / "files.sqlite3", secret_key=b"k" * 32)
    values.update(overrides)
    return FilesConfig(**values)


async def make_service(tmp: Path, clock: Clock | None = None, **overrides: Any) -> FilesService:
    config = make_config(tmp, **overrides)
    store = FileStore(config.db_path, max_file_mb=config.max_file_mb,
                      default_expiry_days=config.default_expiry_days,
                      max_expiry_days=config.max_expiry_days, quota_mb=config.tenant_quota_mb,
                      clock=clock)
    service = FilesService(config, store=store, backend=LocalBackend(config.storage_dir), admin_ids=[1])
    await service.initialize()
    return service


async def store_blob(service: FilesService, tenant_id: int, data: bytes, *, name: str = "a.bin",
                     uploader: int = 7, expires_at: str | None = None, unique: str | None = None,
                     kind: str = "document", mime: str = "application/octet-stream",
                     auto_named: bool = False) -> Any:
    writer = service.backend.new_writer(len(data) + 1)
    writer.write(data)
    key, _existed = service.backend.commit(writer, tenant_id)
    return await service.for_tenant(tenant_id).add_file(
        uploader_id=uploader, sha256=writer.sha256, size=writer.size, storage_key=key, name=name, mime=mime,
        kind=kind, expires_at=expires_at, tg_unique_id=unique, auto_named=auto_named)


class FakeBot:
    """get_file / download_file like aiogram's Bot, served from memory."""

    def __init__(self, blobs: dict[str, bytes]) -> None:
        self.blobs = blobs
        self.downloads = 0

    async def get_file(self, file_id: str) -> Any:
        if file_id == "too-big":
            # The real exception type (ingest.py only treats TelegramBadRequest as "too big";
            # a RuntimeError here no longer matched once 1.6.0 narrowed that except clause).
            from aiogram.exceptions import TelegramBadRequest
            from aiogram.methods import GetFile
            raise TelegramBadRequest(method=GetFile(file_id=file_id), message="Bad Request: file is too big")
        return SimpleNamespace(file_size=len(self.blobs[file_id]), file_path=f"documents/{file_id}")

    async def download_file(self, path: str, destination: Any = None, timeout: int = 30,
                            chunk_size: int = 65536, seek: bool = True) -> Any:
        self.downloads += 1
        data = self.blobs[path.rsplit("/", 1)[-1]]
        for i in range(0, len(data), chunk_size):
            destination.write(data[i:i + chunk_size])
        if seek:
            destination.seek(0)
        return destination


def document_message(file_id: str, unique_id: str, size: int | None, name: str = "report.pdf") -> Any:
    document = SimpleNamespace(file_id=file_id, file_unique_id=unique_id, file_name=name,
                               mime_type="application/pdf", file_size=size)
    return SimpleNamespace(document=document, video=None, audio=None, voice=None, animation=None,
                           video_note=None, photo=None, sticker=None)


def sticker_message(file_id: str, unique_id: str, size: int | None, *, is_animated: bool = False,
                    is_video: bool = False) -> Any:
    sticker = SimpleNamespace(file_id=file_id, file_unique_id=unique_id, file_size=size,
                              is_animated=is_animated, is_video=is_video)
    return SimpleNamespace(document=None, video=None, audio=None, voice=None, animation=None,
                           video_note=None, photo=None, sticker=sticker)
