"""Blob storage: streaming writes, atomic commit, size limits, ranges, no path traversal."""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

from zikomedia import blob_crypto
from zikomedia.backend import LocalBackend, StorageBackend, StorageError, TooLarge
from zikomedia.blob_crypto import BlobCryptoError


def backend(tmp: Path) -> LocalBackend:
    b = LocalBackend(tmp / "files")
    b.initialize()
    return b


def encrypted_backend(tmp: Path) -> LocalBackend:
    b = LocalBackend(tmp / "files", encryption_key=os.urandom(32))
    b.initialize()
    return b


def test_local_backend_satisfies_the_storage_backend_protocol(tmp_path: Path) -> None:
    """Any future backend (S3, R2, MinIO) is expected to satisfy this same shape; this pins that
    the current implementation genuinely does, not just that it happens to have similar names."""
    assert isinstance(backend(tmp_path), StorageBackend)


def test_telegram_input_wraps_the_stored_file_for_sending(tmp_path: Path) -> None:
    pytest.importorskip("aiogram")
    from aiogram.types import FSInputFile
    b = backend(tmp_path)
    w = b.new_writer(100)
    w.write(b"hello")
    key, _existed = b.commit(w, 7)
    source = b.telegram_input(key, "report.pdf")
    assert isinstance(source, FSInputFile)
    assert source.filename == "report.pdf"


def test_commit_is_content_addressed_per_tenant(tmp_path: Path) -> None:
    b = backend(tmp_path)
    w = b.new_writer(100)
    w.write(b"hello")
    key, existed = b.commit(w, 7)
    assert not existed and key == f"t7/{hashlib.sha256(b'hello').hexdigest()[:2]}/" \
        f"{hashlib.sha256(b'hello').hexdigest()[2:4]}/{hashlib.sha256(b'hello').hexdigest()}"
    w2 = b.new_writer(100)
    w2.write(b"hello")
    assert b.commit(w2, 7) == (key, True)
    w3 = b.new_writer(100)
    w3.write(b"hello")
    other, existed = b.commit(w3, 8)
    assert other != key and not existed  # tenants never share a blob
    assert list(b.incoming.iterdir()) == []
    assert oct(os.stat(b.root).st_mode & 0o777) == "0o700"


def test_size_limit_is_enforced_while_streaming(tmp_path: Path) -> None:
    b = backend(tmp_path)
    w = b.new_writer(10)
    w.write(b"12345")
    with pytest.raises(TooLarge):
        w.write(b"678901")
    w.abort()
    assert list(b.incoming.iterdir()) == []


@pytest.mark.parametrize("key", [
    "t1/../../etc/passwd", "/etc/passwd", "t1/aa/bb/" + "a" * 64, "t-1/aa/aa/" + "a" * 64,
    "t1/aa/aa/" + "a" * 63, "../t1/aa/aa/" + "a" * 64, "t1/AA/AA/" + "A" * 64,
])
def test_invalid_keys_are_rejected(tmp_path: Path, key: str) -> None:
    with pytest.raises(StorageError):
        backend(tmp_path).path_for(key)


async def test_ranged_reads_stream_in_chunks(tmp_path: Path) -> None:
    b = backend(tmp_path)
    data = os.urandom(2_500_000)  # a few times CHUNK (1 MiB), so a full read still spans several chunks
    w = b.new_writer(len(data))
    w.write(data)
    key, _ = b.commit(w, 1)
    chunks = [c async for c in b.read(key)]
    assert b"".join(chunks) == data and len(chunks) > 1
    assert b"".join([c async for c in b.read(key, 1000, 1999)]) == data[1000:2000]
    assert b.delete(key) and not b.exists(key) and not b.delete(key)


def test_sweep_removes_only_stale_partial_uploads(tmp_path: Path) -> None:
    b = backend(tmp_path)
    old, new = b.incoming / "old.part", b.incoming / "new.part"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    past = time.time() - 2 * 86400
    os.utime(old, (past, past))
    assert b.sweep_incoming() == 1
    assert not old.exists() and new.exists()


# ---------------------------------------------------------------------- at-rest encryption (S10)

async def test_encrypted_round_trip_small_exact_multiple_and_partial_chunk(tmp_path: Path) -> None:
    """Regression for finding S10 of the 1.6.0 review: every stored file sat on disk as plain
    bytes. Exercises BlobWriter -> commit -> read() end to end for three size classes relative to
    blob_crypto.CHUNK_SIZE: smaller than one chunk, an exact multiple, and multiple chunks plus a
    partial final one -- the three cases that could each hide an off-by-one independently."""
    b = encrypted_backend(tmp_path)
    for data in (
        b"hello world" * 5,  # smaller than one chunk
        os.urandom(blob_crypto.CHUNK_SIZE * 2),  # exact multiple of the chunk size
        os.urandom(blob_crypto.CHUNK_SIZE * 2 + 12345),  # multiple chunks + a partial last one
    ):
        w = b.new_writer(len(data) + 10)
        w.write(data)
        key, existed = b.commit(w, 1)
        assert not existed
        on_disk = b.path_for(key).read_bytes()
        assert on_disk[:5] == blob_crypto.MAGIC  # never plaintext on disk
        assert len(on_disk) == blob_crypto.plaintext_size_to_disk_size(len(data))
        full = b"".join([c async for c in b.read(key)])
        assert full == data
        b.delete(key)


async def test_encrypted_range_reads_match_plaintext_across_chunk_boundaries(tmp_path: Path) -> None:
    """The whole point of chunked (not whole-file) encryption: web.py::raw()'s HTTP Range support
    must keep working, decrypting only the chunks a given [start, end] slice touches."""
    b = encrypted_backend(tmp_path)
    data = os.urandom(blob_crypto.CHUNK_SIZE * 2 + 12345)
    w = b.new_writer(len(data) + 10)
    w.write(data)
    key, _ = b.commit(w, 1)
    size = blob_crypto.CHUNK_SIZE
    for start, end in (
        (0, 9), (0, len(data) - 1), (size - 5, size + 5), (size, size),
        (2 * size - 1, 2 * size + 1), (len(data) - 1, len(data) - 1), (len(data) - 50, len(data) - 1),
    ):
        got = b"".join([c async for c in b.read(key, start, end)])
        assert got == data[start:end + 1], (start, end)
    # end=None ("read to EOF") must also work, including from a non-zero start.
    assert b"".join([c async for c in b.read(key, size + 100)]) == data[size + 100:]


async def test_a_tampered_encrypted_blob_fails_to_decrypt_instead_of_returning_garbage(
        tmp_path: Path) -> None:
    """Each chunk authenticates independently (its own GCM tag) -- corruption must be detected,
    never silently served as if it were valid plaintext."""
    b = encrypted_backend(tmp_path)
    data = b"some receipt or private document content" * 100
    w = b.new_writer(len(data) + 10)
    w.write(data)
    key, _ = b.commit(w, 1)
    path = b.path_for(key)
    raw = bytearray(path.read_bytes())
    raw[blob_crypto.HEADER_SIZE + 5] ^= 0xFF  # flip one bit inside the first chunk's ciphertext
    path.write_bytes(bytes(raw))
    with pytest.raises(BlobCryptoError):
        _ = b"".join([c async for c in b.read(key, 0, 9)])


async def test_reading_an_encrypted_blob_with_no_key_configured_fails_loudly(tmp_path: Path) -> None:
    """An operator who turns ZM_ENCRYPT_BLOBS off after some blobs were already encrypted with it
    must get a clear error, never silently-served ciphertext mistaken for plaintext."""
    enc = encrypted_backend(tmp_path)
    data = b"secret file content"
    w = enc.new_writer(len(data) + 10)
    w.write(data)
    key, _ = enc.commit(w, 1)

    no_key_backend = LocalBackend(enc.root, encryption_key=None)
    with pytest.raises(StorageError, match="no blob encryption key"):
        _ = b"".join([c async for c in no_key_backend.read(key)])


async def test_a_legacy_plaintext_blob_still_reads_correctly_once_encryption_is_turned_on(
        tmp_path: Path) -> None:
    """A mixed deployment -- some blobs from before ZM_ENCRYPT_BLOBS existed, uploaded as plain
    bytes, alongside newly-encrypted ones -- must keep serving the old ones correctly. Detected
    by the absence of the ZMBLB magic header, never by trying (and failing) to decrypt them."""
    plain = backend(tmp_path)  # writes this one with NO encryption key, like a pre-1.6.1 upload
    data = b"old file uploaded before encryption existed" * 50
    w = plain.new_writer(len(data) + 10)
    w.write(data)
    key, _ = plain.commit(w, 1)

    mixed = LocalBackend(plain.root, encryption_key=os.urandom(32))  # same files, encryption now ON
    full = b"".join([c async for c in mixed.read(key)])
    assert full == data
    partial = b"".join([c async for c in mixed.read(key, 5, 14)])
    assert partial == data[5:15]


def test_committing_an_encrypted_blob_twice_still_deduplicates(tmp_path: Path) -> None:
    """commit()'s "already exists" short-circuit compares the ON-DISK size, which for an
    encrypted blob is larger than the plaintext size (header + a GCM tag per chunk) -- this must
    still correctly recognize the second write as a duplicate, not re-write it or miscompare."""
    b = encrypted_backend(tmp_path)
    data = os.urandom(5000)
    w1 = b.new_writer(len(data) + 10)
    w1.write(data)
    key1, existed1 = b.commit(w1, 1)
    assert not existed1
    w2 = b.new_writer(len(data) + 10)
    w2.write(data)
    key2, existed2 = b.commit(w2, 1)
    assert existed2 and key2 == key1
    assert list(b.incoming.iterdir()) == []  # the duplicate's temp file was cleaned up, not left behind


def test_telegram_input_streams_a_decrypted_blob_instead_of_the_raw_local_path(tmp_path: Path) -> None:
    """Regression: telegram_input() used to always hand aiogram a bare FSInputFile pointing at
    the on-disk path -- for an encrypted blob that path holds ciphertext, so sending it natively
    through a bot (delivery.py) would have delivered a corrupted file."""
    pytest.importorskip("aiogram")
    from aiogram.types import FSInputFile
    b = encrypted_backend(tmp_path)
    data = b"receipt content delivered back through the bot"
    w = b.new_writer(len(data) + 10)
    w.write(data)
    key, _ = b.commit(w, 1)
    source = b.telegram_input(key, "receipt.pdf")
    assert not isinstance(source, FSInputFile)  # NOT a bare path to the ciphertext on disk
    assert source.filename == "receipt.pdf"


async def test_turning_encryption_off_keeps_already_encrypted_blobs_readable(tmp_path: Path) -> None:
    """ZM_ENCRYPT_BLOBS on, then off again: new writes are plain, but blobs written while it was
    on must still be served -- service.py passes the existing key as read_key for exactly this."""
    enc = encrypted_backend(tmp_path)
    data = b"written while encryption was on" * 100
    w = enc.new_writer(len(data) + 10)
    w.write(data)
    key, _ = enc.commit(w, 1)

    off = LocalBackend(enc.root, encryption_key=None, read_key=enc._key)
    assert b"".join([c async for c in off.read(key)]) == data
    w2 = off.new_writer(20)
    w2.write(b"new plain blob")
    key2, _ = off.commit(w2, 1)
    assert not off.path_for(key2).read_bytes().startswith(b"ZMBLB")  # new writes are not encrypted
