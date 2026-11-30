"""Blob storage: streaming writes, atomic commit, size limits, ranges, no path traversal."""
from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

from zikomedia.backend import LocalBackend, StorageBackend, StorageError, TooLarge


def backend(tmp: Path) -> LocalBackend:
    b = LocalBackend(tmp / "files")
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
