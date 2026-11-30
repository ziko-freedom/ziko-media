"""Content-addressed blob storage.

Telegram is only the *source* of a file: a ``file_id`` is an opaque, bot-specific handle and
``getFile`` gives a temporary path that the Bot API serves for about an hour (and, on the public
Bot API, only for files up to 20 MB). ZIKO therefore copies every file into permanent storage
once and serves downloads from there; deleting the Telegram message never affects a stored file.

LocalBackend layout (all paths are derived from validated integers and hex digests only):

    <root>/incoming/<random>.part        streaming target of an upload in progress
    <root>/t<tenant>/<aa>/<bb>/<sha256>  committed blob of one tenant (per-tenant deduplication)

Writes are streamed chunk by chunk (never the whole file in memory), fsync'ed and moved into
place atomically, so an interrupted upload never leaves a partial blob behind.
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import re
import secrets
import shutil
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

CHUNK = 1024 * 1024  # a larger chunk means far fewer asyncio.to_thread() round-trips per file
_KEY = re.compile(r"^t(\d{1,20})/([0-9a-f]{2})/([0-9a-f]{2})/([0-9a-f]{64})$")


class StorageError(RuntimeError):
    pass


class TooLarge(StorageError):
    pass


class BlobWriter:
    """File-like sink for aiogram's ``download_file``: hashes and counts while writing."""

    def __init__(self, path: Path, limit: int) -> None:
        self.path = path
        self.limit = limit
        self.size = 0
        self._hash = hashlib.sha256()
        self._fh = open(path, "xb")  # noqa: SIM115 - closed in commit/abort
        self.closed = False

    def write(self, chunk: bytes) -> int:
        self.size += len(chunk)
        if self.size > self.limit:
            raise TooLarge("file exceeds the size limit")
        self._hash.update(chunk)
        return self._fh.write(chunk)

    def seek(self, *_args: object) -> int:  # aiogram calls seek(0) after downloading
        return 0

    def flush(self) -> None:
        self._fh.flush()

    @property
    def sha256(self) -> str:
        return self._hash.hexdigest()

    def finish(self) -> None:
        if not self.closed:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self.closed = True

    def abort(self) -> None:
        if not self.closed:
            self._fh.close()
            self.closed = True
        try:
            self.path.unlink()
        except FileNotFoundError:
            pass


@runtime_checkable
class StorageBackend(Protocol):
    """What the rest of the app needs from a storage backend -- deliberately small, so adding a
    new backend (S3, R2, MinIO) means implementing this shape, not reading every call site.

    ``LocalBackend`` below is the only implementation today. A cloud backend's ``key_for`` does
    not need to produce a filesystem-safe path (object keys are just strings), but should stay
    content-addressed (derived from tenant_id + sha256) to keep deduplication working the same
    way; its ``sweep_incoming`` can be a no-op if the backend has no local partial-upload leftovers
    to clean up (e.g. an S3 multipart upload expires on its own via a bucket lifecycle rule).

    One real limitation this interface does not hide: ``telegram_input`` exists because sending a
    file natively through a bot (zikomedia/delivery.py) needs something aiogram can read from --
    a local path (``FSInputFile``) for ``LocalBackend``, but a cloud backend has no local path at
    all. Implementing this for a cloud backend means either a presigned URL (``URLInputFile`` --
    only works if the object is publicly/temporarily fetchable) or streaming the object through
    this server to Telegram (defeats the point of not holding the bytes locally). Any S3-family
    backend built on this Protocol must decide this explicitly; it is not solved generically here.
    """

    name: str

    def initialize(self) -> None: ...
    def key_for(self, tenant_id: int, sha256: str) -> str: ...
    def new_writer(self, limit: int) -> "BlobWriter": ...
    def has_room_for(self, size: int) -> bool: ...
    def commit(self, writer: "BlobWriter", tenant_id: int) -> tuple[str, bool]: ...
    def exists(self, key: str) -> bool: ...
    def size(self, key: str) -> int: ...
    def delete(self, key: str) -> bool: ...
    def read(self, key: str, start: int = 0, end: int | None = None) -> AsyncIterator[bytes]: ...
    def sweep_incoming(self, older_than_seconds: float = 86400) -> int: ...
    def disk_usage(self) -> tuple[int, int]: ...
    def telegram_input(self, key: str, name: str) -> Any: ...


class LocalBackend:
    name = "local"

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.incoming = self.root / "incoming"

    def initialize(self) -> None:
        for directory in (self.root, self.incoming):
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(directory, 0o700)

    @staticmethod
    def key_for(tenant_id: int, sha256: str) -> str:
        if tenant_id < 0 or not re.fullmatch(r"[0-9a-f]{64}", sha256):
            raise StorageError("invalid blob identity")
        return f"t{tenant_id}/{sha256[:2]}/{sha256[2:4]}/{sha256}"

    def path_for(self, key: str) -> Path:
        match = _KEY.fullmatch(key)
        if match is None or match.group(2) + match.group(3) != match.group(4)[:4]:
            raise StorageError("invalid storage key")
        path = (self.root / key).resolve()
        if not path.is_relative_to(self.root.resolve()):
            raise StorageError("invalid storage key")
        return path

    def new_writer(self, limit: int) -> BlobWriter:
        return BlobWriter(self.incoming / f"{secrets.token_hex(16)}.part", limit)

    # A fixed safety margin for metadata, WAL files and other writes that are not blob bytes, so
    # the free-space check below still leaves room for the database to keep working.
    FREE_SPACE_MARGIN_MB = 256

    def has_room_for(self, size: int) -> bool:
        """False once free disk space would drop below the safety margin after writing ``size``
        more bytes. The registration process has no admin-approval gate, so without this check
        an open server would keep accepting uploads from any number of bots until the disk is
        full and the shared SQLite database itself stops being able to write."""
        try:
            free = shutil.disk_usage(self.root).free
        except OSError:
            return True  # cannot tell; do not block uploads over a transient stat failure
        return free - size >= self.FREE_SPACE_MARGIN_MB * 1024 * 1024

    def commit(self, writer: BlobWriter, tenant_id: int) -> tuple[str, bool]:
        """Moves a finished upload into place. Returns (storage key, already existed)."""
        writer.finish()
        key = self.key_for(tenant_id, writer.sha256)
        target = self.path_for(key)
        if target.is_file() and target.stat().st_size == writer.size:
            writer.abort()
            return key, True
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.replace(writer.path, target)
        directory = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return key, False

    def exists(self, key: str) -> bool:
        try:
            return self.path_for(key).is_file()
        except StorageError:
            return False

    def size(self, key: str) -> int:
        return self.path_for(key).stat().st_size

    def delete(self, key: str) -> bool:
        path = self.path_for(key)
        try:
            path.unlink()
        except FileNotFoundError:
            return False
        for parent in (path.parent, path.parent.parent):
            try:
                parent.rmdir()  # only succeeds when empty
            except OSError:
                break
        return True

    async def read(self, key: str, start: int = 0, end: int | None = None) -> AsyncIterator[bytes]:
        """Streams bytes start..end (inclusive) in CHUNK-sized pieces, off the event loop."""
        path = self.path_for(key)
        fh = await asyncio.to_thread(open, path, "rb")
        try:
            await asyncio.to_thread(fh.seek, start)
            remaining = None if end is None else end - start + 1
            while remaining is None or remaining > 0:
                size = CHUNK if remaining is None else min(CHUNK, remaining)
                chunk = await asyncio.to_thread(fh.read, size)
                if not chunk:
                    break
                if remaining is not None:
                    remaining -= len(chunk)
                yield chunk
        finally:
            await asyncio.to_thread(fh.close)

    def sweep_incoming(self, older_than_seconds: float = 86400) -> int:
        """Removes upload leftovers of crashed processes."""
        removed = 0
        cutoff = time.time() - older_than_seconds
        for path in self.incoming.glob("*.part"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except FileNotFoundError:
                continue
        return removed

    def disk_usage(self) -> tuple[int, int]:
        import shutil
        usage = shutil.disk_usage(self.root)
        return usage.used, usage.free

    def telegram_input(self, key: str, name: str) -> Any:
        """An aiogram input-file object for ``bot.send_document``/etc.

        Imported lazily so this module (and every test of it) stays usable without aiogram
        installed -- only code that actually delivers a file through a bot needs aiogram.
        """
        from aiogram.types import FSInputFile
        return FSInputFile(self.path_for(key), filename=name)
