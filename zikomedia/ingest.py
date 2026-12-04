"""Telegram message -> permanent stored file -> download link."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import mimetypes
import re
import unicodedata

from aiogram.exceptions import TelegramBadRequest

from typing import Any

from zikomedia.backend import StorageBackend, StorageError, TooLarge
from zikomedia.store import FileRecord, TenantFiles, tightest_cap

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
    auto_named: bool = False  # True: no real filename came from Telegram (photo, voice, sticker, ...)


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
    """The storable file of a message, or None (text, ...)."""
    if message.document:
        d = message.document
        name = safe_name(d.file_name, f"file_{d.file_unique_id}")
        return Incoming("document", d.file_id, d.file_unique_id, name,
                        _mime(name, d.mime_type, "application/octet-stream"), d.file_size,
                        auto_named=not d.file_name)
    if message.video:
        v = message.video
        name = safe_name(v.file_name, f"video_{v.file_unique_id}.mp4")
        return Incoming("video", v.file_id, v.file_unique_id, name, _mime(name, v.mime_type, "video/mp4"),
                        v.file_size, auto_named=not v.file_name)
    if message.audio:
        a = message.audio
        label = " - ".join(p for p in (a.performer, a.title) if p)
        name = safe_name(a.file_name or (f"{label}.mp3" if label else None), f"audio_{a.file_unique_id}.mp3")
        return Incoming("audio", a.file_id, a.file_unique_id, name, _mime(name, a.mime_type, "audio/mpeg"),
                        a.file_size, auto_named=not (a.file_name or label))
    if message.voice:
        v = message.voice
        return Incoming("voice", v.file_id, v.file_unique_id, f"voice_{v.file_unique_id}.ogg",
                        _mime("x.ogg", v.mime_type, "audio/ogg"), v.file_size, auto_named=True)
    if message.animation:
        a = message.animation
        name = safe_name(a.file_name, f"animation_{a.file_unique_id}.mp4")
        return Incoming("animation", a.file_id, a.file_unique_id, name, _mime(name, a.mime_type, "video/mp4"),
                        a.file_size, auto_named=not a.file_name)
    if message.video_note:
        v = message.video_note
        return Incoming("video_note", v.file_id, v.file_unique_id, f"video_note_{v.file_unique_id}.mp4",
                        "video/mp4", v.file_size, auto_named=True)
    if message.photo:
        p = message.photo[-1]  # largest size
        return Incoming("photo", p.file_id, p.file_unique_id, f"photo_{p.file_unique_id}.jpg",
                        "image/jpeg", p.file_size, auto_named=True)
    if message.sticker:
        s = message.sticker
        ext, mime = ("webm", "video/webm") if s.is_video else \
            ("tgs", "application/x-tgsticker") if s.is_animated else ("webp", "image/webp")
        return Incoming("sticker", s.file_id, s.file_unique_id, f"sticker_{s.file_unique_id}.{ext}",
                        mime, s.file_size, auto_named=True)
    return None


class Ingestor:
    """Downloads from Telegram (streamed) into the backend and records file + link."""

    def __init__(self, backend: StorageBackend, *, max_parallel: int = 4) -> None:
        self.backend = backend
        self._slots = asyncio.Semaphore(max_parallel)
        # Held while a blob is committed and recorded, and while unreferenced blobs are removed:
        # a new upload of the same content can never race with the deletion of the old copy.
        self.blob_lock = asyncio.Lock()

    async def ingest(
        self, bot: Any, files: TenantFiles, incoming: Incoming, *, uploader_id: int, is_owner: bool = True,
    ) -> IngestResult:
        """Stores a Telegram file and creates its link.

        Files up to the web limit (20 MB on the public Bot API) are copied to this server and get a
        web download link. Larger files, and files that do not fit the bot's storage quota (overall
        or, for a non-owner uploader, their own per-user share of it), are kept in Telegram only (no
        server storage) and are delivered by the bot itself.
        """
        settings = await files.settings()
        if settings.suspended or not settings.enabled:
            raise IngestError("suspended")
        cap_mb = tightest_cap(settings.max_file_mb, settings.plan_max_file_mb)
        cap = cap_mb * MB  # owner limit combined with the active plan's ceiling; 0 = unlimited
        if cap and incoming.size is not None and incoming.size > cap:
            raise IngestError("too_large", limit_mb=cap_mb)
        web_limit = settings.web_limit_mb * MB
        quota = settings.quota_mb * MB  # 0 = unlimited
        per_user_quota = 0 if is_owner else (
            tightest_cap(settings.per_user_quota_mb, settings.plan_per_user_quota_mb) * MB)
        expires_at = files.expiry_for(settings)

        async def keep_in_telegram(size: int | None) -> IngestResult:
            record = await files.add_telegram_file(
                uploader_id=uploader_id, size=size or 0, name=incoming.name, mime=incoming.mime,
                kind=incoming.kind, expires_at=expires_at, tg_file_id=incoming.file_id,
                tg_unique_id=incoming.unique_id, auto_named=incoming.auto_named)
            _link, token = await files.create_link(record.id, created_by=uploader_id)
            return IngestResult(record, token, False)

        async def over_quota(size: int) -> bool:
            if quota and usage["stored"] + size > quota:
                return True
            if per_user_quota and await files.uploader_usage(uploader_id) + size > per_user_quota:
                return True
            # Registration has no admin-approval gate, so any number of bots can be connected and
            # upload at once: without this, their combined writes can fill the disk and break the
            # one shared SQLite database for every tenant, not just this one. Falling back to
            # Telegram-only storage (like a quota overflow) keeps the upload working for the user
            # instead of just failing it.
            if not await asyncio.to_thread(self.backend.has_room_for, size):
                logger.warning("Disk low, storing tenant=%s file in Telegram only", files.tenant_id)
                return True
            return False

        async with self.blob_lock:
            reuse = await files.reusable_blob(incoming.unique_id)
            record = None
            # Only reused as a LOCAL (web-downloadable) copy if that still fits the current web
            # limit: a dedup hit must obey a web_limit_mb lowered (e.g. to 0, Telegram only)
            # since the file was first stored, not resurrect its old web link regardless of it.
            if reuse is not None and reuse[2] <= web_limit:
                _blob_id, sha256, size = reuse
                key = self.backend.key_for(files.tenant_id, sha256)
                if self.backend.exists(key):
                    record = await files.add_file(
                        uploader_id=uploader_id, sha256=sha256, size=size, storage_key=key,
                        name=incoming.name, mime=incoming.mime, kind=incoming.kind,
                        expires_at=expires_at, tg_unique_id=incoming.unique_id, tg_file_id=incoming.file_id,
                        auto_named=incoming.auto_named)
        if record is not None:
            _link, token = await files.create_link(record.id, created_by=uploader_id)
            return IngestResult(record, token, True)

        usage = await files.usage()
        if incoming.size is not None and (incoming.size > web_limit or await over_quota(incoming.size)):
            return await keep_in_telegram(incoming.size)

        async with self._slots:
            try:
                info = await bot.get_file(incoming.file_id)
            except TelegramBadRequest as exc:
                # Telegram's Bot API has no dedicated exception subclass for this; it is a
                # TelegramBadRequest whose message happens to say so. Narrowing the except to
                # this one aiogram class (not bare Exception) means an unrelated bad-request
                # error can no longer be silently misread as "too big" and routed to
                # keep_in_telegram -- it still logs and raises IngestError like any other case.
                message = str(exc)
                if "too big" in message.lower():
                    return await keep_in_telegram(incoming.size)
                # Only the class name is logged, never the message: aiogram/aiohttp error text
                # can embed the request URL, which contains the bot token (same rule as
                # master.py::probe_token).
                logger.warning("getFile failed tenant=%s error=%s", files.tenant_id, type(exc).__name__)
                raise IngestError("telegram") from None
            except Exception as exc:
                logger.warning("getFile failed tenant=%s error=%s", files.tenant_id, type(exc).__name__)
                raise IngestError("telegram") from None
            if info.file_size is not None and (info.file_size > web_limit or await over_quota(info.file_size)):
                return await keep_in_telegram(info.file_size)
            if not info.file_path:
                raise IngestError("telegram")
            writer = self.backend.new_writer(web_limit)
            try:
                try:
                    await bot.download_file(info.file_path, destination=writer,
                                            timeout=DOWNLOAD_TIMEOUT, chunk_size=1024 * 1024)
                except TooLarge:
                    writer.abort()
                    return await keep_in_telegram(incoming.size)
                except Exception as exc:
                    logger.warning("Telegram download failed tenant=%s error=%s",
                                   files.tenant_id, type(exc).__name__)
                    raise IngestError("telegram") from None
                if writer.size == 0:
                    raise IngestError("empty")
                if await over_quota(writer.size):
                    writer.abort()
                    return await keep_in_telegram(writer.size)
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
                        tg_unique_id=incoming.unique_id, tg_file_id=incoming.file_id, auto_named=incoming.auto_named)
            finally:
                if not writer.closed or writer.path.exists():
                    writer.abort()
        _link, token = await files.create_link(record.id, created_by=uploader_id)
        return IngestResult(record, token, existed)
