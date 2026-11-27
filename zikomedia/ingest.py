"""Telegram message -> permanent stored file -> download link."""
from __future__ import annotations

import asyncio
import logging
import mimetypes
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from zikomedia.backend import LocalBackend, StorageError, TooLarge
from zikomedia.store import FileRecord, TenantFiles

logger = logging.getLogger("zikomedia.ingest")
MB = 1024 * 1024
DOWNLOAD_TIMEOUT = 600


class IngestError(Exception):
    """User-facing failure; ``code`` selects the message shown in Telegram."""

    def __init__(self, code: str, **info: Any) -> None:
        super().__init__(code)
        self.code = code
        self.info = info


@dataclass(frozen=True, slots=True)
class Incoming:
    kind: str
    file_id: str
    unique_id: str
    name: str
    mime: str
    size: int | None


@dataclass(frozen=True, slots=True)
class IngestResult:
    file: FileRecord
    token: str
    deduplicated: bool


_UNSAFE = re.compile(r'[\x00-\x1f\x7f/\\:*?"<>|]+')


def safe_name(name: str | None, fallback: str) -> str:
    """A display/download name without path components or control characters."""
    text = unicodedata.normalize("NFC", name or "")
    text = text.replace("\u202e", "").replace("\u202d", "")  # no bidi spoofing of extensions
    text = _UNSAFE.sub("_", text).strip(" .")
    if not text:
        text = fallback
    if len(text) > 180:
        stem, dot, ext = text.rpartition(".")
        text = (stem[: 170 - len(ext)] + dot + ext) if dot and len(ext) <= 10 else text[:180]
    return text


def _mime(name: str, given: str | None, default: str) -> str:
    if given and re.fullmatch(r"[\w.+-]+/[\w.+-]+", given):
        return given.lower()
    return mimetypes.guess_type(name)[0] or default


def extract(message: Any) -> Incoming | None:
    """The storable file of a message, or None (stickers, text, ...)."""
    if message.document:
        d = message.document
        name = safe_name(d.file_name, f"file_{d.file_unique_id}")
        return Incoming("document", d.file_id, d.file_unique_id, name,
                        _mime(name, d.mime_type, "application/octet-stream"), d.file_size)
    if message.video:
        v = message.video
        name = safe_name(v.file_name, f"video_{v.file_unique_id}.mp4")
        return Incoming("video", v.file_id, v.file_unique_id, name, _mime(name, v.mime_type, "video/mp4"),
                        v.file_size)
    if message.audio:
        a = message.audio
        label = " - ".join(p for p in (a.performer, a.title) if p)
        name = safe_name(a.file_name or (f"{label}.mp3" if label else None), f"audio_{a.file_unique_id}.mp3")
        return Incoming("audio", a.file_id, a.file_unique_id, name, _mime(name, a.mime_type, "audio/mpeg"),
                        a.file_size)
    if message.voice:
        v = message.voice
        return Incoming("voice", v.file_id, v.file_unique_id, f"voice_{v.file_unique_id}.ogg",
                        _mime("x.ogg", v.mime_type, "audio/ogg"), v.file_size)
    if message.animation:
        a = message.animation
        name = safe_name(a.file_name, f"animation_{a.file_unique_id}.mp4")
        return Incoming("animation", a.file_id, a.file_unique_id, name, _mime(name, a.mime_type, "video/mp4"),
                        a.file_size)
    if message.video_note:
        v = message.video_note
        return Incoming("video_note", v.file_id, v.file_unique_id, f"video_note_{v.file_unique_id}.mp4",
                        "video/mp4", v.file_size)
    if message.photo:
        p = message.photo[-1]  # largest size
        return Incoming("photo", p.file_id, p.file_unique_id, f"photo_{p.file_unique_id}.jpg",
                        "image/jpeg", p.file_size)
    return None


class Ingestor:
    """Downloads from Telegram (streamed) into the backend and records file + link."""

    def __init__(self, backend: LocalBackend, *, max_parallel: int = 4) -> None:
        self.backend = backend
        self._slots = asyncio.Semaphore(max_parallel)
        # Held while a blob is committed and recorded, and while unreferenced blobs are removed:
        # a new upload of the same content can never race with the deletion of the old copy.
        self.blob_lock = asyncio.Lock()

    async def ingest(
        self, bot: Any, files: TenantFiles, incoming: Incoming, *, uploader_id: int,
    ) -> IngestResult:
        settings = await files.settings()
        if settings.suspended or not settings.enabled:
            raise IngestError("suspended")
        limit = settings.max_file_mb * MB
        if incoming.size is not None and incoming.size > limit:
            raise IngestError("too_large", limit_mb=settings.max_file_mb)
        usage = await files.usage()
        quota = settings.quota_mb * MB
        expires_at = files.expiry_for(settings)

        async with self.blob_lock:
            reuse = await files.reusable_blob(incoming.unique_id)
            record = None
            if reuse is not None:
                _blob_id, sha256, size = reuse
                key = self.backend.key_for(files.tenant_id, sha256)
                if self.backend.exists(key):
                    record = await files.add_file(
                        uploader_id=uploader_id, sha256=sha256, size=size, storage_key=key,
                        name=incoming.name, mime=incoming.mime, kind=incoming.kind,
                        expires_at=expires_at, tg_unique_id=incoming.unique_id)
        if record is not None:
            _link, token = await files.create_link(record.id, created_by=uploader_id)
            return IngestResult(record, token, True)

        if incoming.size is not None and usage["stored"] + incoming.size > quota:
            raise IngestError("quota", quota_mb=settings.quota_mb)

        async with self._slots:
            try:
                info = await bot.get_file(incoming.file_id)
            except Exception as exc:
                if "too big" in str(exc).lower():
                    raise IngestError("too_large", limit_mb=min(settings.max_file_mb, 20)) from None
                logger.warning("getFile failed tenant=%s error=%s", files.tenant_id, type(exc).__name__)
                raise IngestError("telegram") from None
            if info.file_size is not None and info.file_size > limit:
                raise IngestError("too_large", limit_mb=settings.max_file_mb)
            if not info.file_path:
                raise IngestError("telegram")
            writer = self.backend.new_writer(limit)
            try:
                try:
                    await bot.download_file(info.file_path, destination=writer,
                                            timeout=DOWNLOAD_TIMEOUT, chunk_size=256 * 1024)
                except TooLarge:
                    raise IngestError("too_large", limit_mb=settings.max_file_mb) from None
                except Exception as exc:
                    logger.warning("Telegram download failed tenant=%s error=%s",
                                   files.tenant_id, type(exc).__name__)
                    raise IngestError("telegram") from None
                if writer.size == 0:
                    raise IngestError("empty")
                if usage["stored"] + writer.size > quota:
                    raise IngestError("quota", quota_mb=settings.quota_mb)
                async with self.blob_lock:
                    try:
                        key, existed = await asyncio.to_thread(self.backend.commit, writer, files.tenant_id)
                    except (OSError, StorageError) as exc:
                        logger.error("Storing a file failed tenant=%s error=%s",
                                     files.tenant_id, type(exc).__name__)
                        raise IngestError("storage") from None
                    record = await files.add_file(
                        uploader_id=uploader_id, sha256=writer.sha256, size=writer.size, storage_key=key,
                        name=incoming.name, mime=incoming.mime, kind=incoming.kind, expires_at=expires_at,
                        tg_unique_id=incoming.unique_id)
            finally:
                if not writer.closed or writer.path.exists():
                    writer.abort()
        _link, token = await files.create_link(record.id, created_by=uploader_id)
        return IngestResult(record, token, existed)
