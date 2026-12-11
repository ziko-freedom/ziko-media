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
    """File-like sink for aiogram's ``download_file``: hashes and counts the PLAINTEXT while
    writing, and -- when ``encryption_key`` is given -- transparently encrypts it to disk in
    fixed-size chunks (zikomedia/blob_crypto.py, finding S10 of the 1.6.0 review) before anything
    touches the filesystem. The hash and size always describe the plaintext, unchanged by
    encryption: content-addressing, deduplication, and the receipt/report duplicate-detection
    hash in store.py all depend on that staying true."""

    def __init__(self, path: Path, limit: int, encryption_key: bytes | None = None) -> None:
        self.path = path
        self.limit = limit
        self.size = 0
        self._hash = hashlib.sha256()
        self._fh = open(path, "xb")  # noqa: SIM115 - closed in commit/abort
        self.closed = False
        self._key = encryption_key
        self._nonce_prefix: bytes | None = None
        self._chunk_index = 0
        self._buffer = bytearray()
        if self._key is not None:
            from zikomedia import blob_crypto
            self._nonce_prefix = blob_crypto.new_nonce_prefix()
            self._fh.write(blob_crypto.encode_header(self._nonce_prefix))

    def write(self, chunk: bytes) -> int:
        n = len(chunk)
        self.size += n
        if self.size > self.limit:
            raise TooLarge("file exceeds the size limit")
        self._hash.update(chunk)
        if self._key is None:
            self._fh.write(chunk)
            return n
        self._buffer += chunk
        from zikomedia import blob_crypto
        while len(self._buffer) >= blob_crypto.CHUNK_SIZE:
            self._flush_chunk(blob_crypto.CHUNK_SIZE)
        return n

    def _flush_chunk(self, take: int) -> None:
        from zikomedia import blob_crypto
        plaintext = bytes(self._buffer[:take])
        del self._buffer[:take]
        ciphertext = blob_crypto.encrypt_chunk(self._key, self._nonce_prefix, self._chunk_index, plaintext)
        self._fh.write(ciphertext)
        self._chunk_index += 1

    def seek(self, *_args: object) -> int:  # aiogram calls seek(0) after downloading
        return 0

    def flush(self) -> None:
        self._fh.flush()

    @property
    def sha256(self) -> str:
        return self._hash.hexdigest()

    @property
    def encrypted(self) -> bool:
        return self._key is not None

    def finish(self) -> None:
        if not self.closed:
            if self._key is not None and self._buffer:
                self._flush_chunk(len(self._buffer))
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

    def __init__(self, root: Path, encryption_key: bytes | None = None, *,
                 read_key: bytes | None = None, keystore: Any = None) -> None:
        self.root = Path(root)
        # zikomedia.keystore.KeyStore (or None): resolves the per-user data key of a ZMBLB2 blob
        # written by 1.7.0. 1.6.4 never writes ZMBLB2 itself.
        self._keystore = keystore
        self.incoming = self.root / "incoming"
        # encryption_key: NEW writes are encrypted with it (None: written as plain bytes).
        # read_key: decrypts blobs already encrypted on disk; defaults to encryption_key. Kept
        # separate so an operator who turns ZM_ENCRYPT_BLOBS off again (or a 1.6.x default-off
        # install that once had it on) can still serve every blob written while it was on.
        # read() fails loudly rather than serving ciphertext if neither key is available.
        self._key = encryption_key
        self._read_key = read_key if read_key is not None else encryption_key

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
        return BlobWriter(self.incoming / f"{secrets.token_hex(16)}.part", limit, encryption_key=self._key)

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
        # The on-disk size is the PLAINTEXT size only when this write was not encrypted; an
        # existing committed blob (or this new one) may be encrypted, which adds a fixed header
        # plus a 16-byte GCM tag per chunk -- expected_size accounts for that either way.
        from zikomedia import blob_crypto
        expected_size = blob_crypto.plaintext_size_to_disk_size(writer.size) if writer.encrypted else writer.size
        if target.is_file() and target.stat().st_size == expected_size:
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
        """Streams PLAINTEXT bytes start..end (inclusive; end=None means 'to EOF'), off the event
        loop. Transparently decrypts a blob written by an encryption-enabled BlobWriter (detected
        by its ZMBLB1 header, see zikomedia/blob_crypto.py); a legacy pre-encryption blob streams
        exactly as before -- callers (web.py::raw(), tests) never need to know which one a given
        key is."""
        path = self.path_for(key)
        fh = await asyncio.to_thread(open, path, "rb")
        try:
            from zikomedia import blob_crypto
            header = await asyncio.to_thread(fh.read, blob_crypto.HEADER_SIZE)
            if blob_crypto.is_v2(header):
                async for piece in self._read_v2(fh, header, start, end):
                    yield piece
                return
            if blob_crypto.is_encrypted(header):
                if self._read_key is None:
                    raise StorageError("blob is encrypted but no blob encryption key is configured")
                nonce_prefix = blob_crypto.decode_header(header)
                chunk_index = start // blob_crypto.CHUNK_SIZE
                last_chunk = None if end is None else end // blob_crypto.CHUNK_SIZE
                await asyncio.to_thread(fh.seek, blob_crypto.disk_offset_for_chunk(chunk_index))
                while last_chunk is None or chunk_index <= last_chunk:
                    raw = await asyncio.to_thread(fh.read, blob_crypto.CHUNK_SIZE + blob_crypto.TAG_SIZE)
                    if not raw:
                        break
                    plaintext = blob_crypto.decrypt_chunk(self._read_key, nonce_prefix, chunk_index, raw)
                    chunk_abs_start = chunk_index * blob_crypto.CHUNK_SIZE
                    lo = max(start, chunk_abs_start) - chunk_abs_start
                    hi_abs = chunk_abs_start + len(plaintext) - 1
                    hi = (min(end, hi_abs) if end is not None else hi_abs) - chunk_abs_start
                    if lo <= hi:
                        yield plaintext[lo:hi + 1]
                    chunk_index += 1
                return
            # Legacy plaintext (or a file shorter than HEADER_SIZE, definitely not ours either
            # way): the header bytes just peeked above were actual data, so seek back to the
            # real start before streaming.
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

    async def _read_v2(self, fh: Any, prefix: bytes, start: int, end: int | None) -> AsyncIterator[bytes]:
        """ZMBLB2 (blob_crypto.py): per-user key from the key store, authenticated header, exact
        size check, then only the chunks covering [start, end] are read and decrypted."""
        from zikomedia import blob_crypto
        from zikomedia.keystore import KeyStoreError
        header = prefix + await asyncio.to_thread(fh.read, blob_crypto.HEADER_V2_SIZE - len(prefix))
        key_id, nonce_prefix, chunk_size, plaintext_len = blob_crypto.parse_header_v2(header)
        disk_size = await asyncio.to_thread(lambda: os.fstat(fh.fileno()).st_size)
        if disk_size != blob_crypto.disk_size_v2(plaintext_len, chunk_size):
            raise blob_crypto.BlobCryptoError("ZMBLB2 blob is truncated or has extra bytes")
        if self._keystore is None:
            raise StorageError("blob uses a per-user key (ZMBLB2) but no key store is configured")
        try:
            dek = await asyncio.to_thread(self._keystore.dek, key_id)
        except KeyStoreError as exc:
            raise StorageError(f"blob key unavailable: {exc}") from exc
        chunks = blob_crypto.chunk_count_v2(plaintext_len, chunk_size)
        if plaintext_len == 0:
            # Still authenticate the single (empty) chunk, so a forged header cannot pass.
            raw = await asyncio.to_thread(fh.read, blob_crypto.TAG_SIZE)
            blob_crypto.decrypt_chunk_v2(dek, header, nonce_prefix, 0, True, raw)
            return
        last_byte = plaintext_len - 1 if end is None else min(end, plaintext_len - 1)
        if start > last_byte:
            return
        index = start // chunk_size
        await asyncio.to_thread(fh.seek, blob_crypto.HEADER_V2_SIZE + index * (chunk_size + blob_crypto.TAG_SIZE))
        while index * chunk_size <= last_byte:
            is_last = index == chunks - 1
            length = (plaintext_len - index * chunk_size) if is_last else chunk_size
            raw = await asyncio.to_thread(fh.read, length + blob_crypto.TAG_SIZE)
            plain = blob_crypto.decrypt_chunk_v2(dek, header, nonce_prefix, index, is_last, raw)
            base = index * chunk_size
            lo = max(start, base) - base
            hi = min(last_byte, base + len(plain) - 1) - base
            if lo <= hi:
                yield plain[lo:hi + 1]
            index += 1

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

        An encrypted blob (zikomedia/blob_crypto.py) CANNOT be handed to aiogram as a bare local
        path (``FSInputFile``) -- that would send Telegram the raw ciphertext. Detected with a
        cheap peek at the file's own header (same ZMBLB1 magic read() already checks), and
        streamed back through this backend's own read() -- which already decrypts -- via a small
        InputFile subclass, so delivery.py needs no encryption-awareness of its own.
        """
        path = self.path_for(key)
        if self._peek_is_encrypted(path):
            return _decrypting_input_file_class()(self, key, filename=name)
        from aiogram.types import FSInputFile
        return FSInputFile(path, filename=name)

    def _peek_is_encrypted(self, path: Path) -> bool:
        from zikomedia import blob_crypto
        try:
            with open(path, "rb") as fh:
                header = fh.read(blob_crypto.HEADER_SIZE)
        except OSError:
            return False
        # ZMBLB2 too (1.6.4): otherwise a 1.7.0 per-user-key blob would go to Telegram as
        # raw ciphertext through FSInputFile.
        return blob_crypto.is_encrypted(header) or blob_crypto.is_v2(header)


_DECRYPTING_INPUT_FILE_CLASS: type | None = None


def _decrypting_input_file_class() -> type:
    """Builds (once, cached) the InputFile subclass that streams a decrypted blob to Telegram.
    Built lazily -- only once aiogram is actually imported -- so this module keeps working
    without aiogram installed, same reasoning as telegram_input()'s own lazy import."""
    global _DECRYPTING_INPUT_FILE_CLASS
    if _DECRYPTING_INPUT_FILE_CLASS is None:
        from aiogram.types.input_file import InputFile

        class _DecryptingTelegramInput(InputFile):
            def __init__(self, backend: "LocalBackend", key: str, filename: str) -> None:
                super().__init__(filename=filename)
                self._backend = backend
                self._key = key

            async def read(self, chunk_size: int) -> AsyncIterator[bytes]:
                async for chunk in self._backend.read(self._key):
                    yield chunk

        _DECRYPTING_INPUT_FILE_CLASS = _DecryptingTelegramInput
    return _DECRYPTING_INPUT_FILE_CLASS
