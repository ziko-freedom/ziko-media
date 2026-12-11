"""1.6.4 bridge: reading the formats 1.7.0 writes (key store, ZMBLB2 blobs, zmc1 columns)."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from zikomedia import blob_crypto, column_crypto
from zikomedia.backend import LocalBackend, StorageError
from zikomedia.blob_crypto import BlobCryptoError
from zikomedia.keystore import KeyDestroyed, KeyMissing, KeyStore, KeyStoreError, describe
from zm_writers import add_dek, fingerprint, make_keystore, zmblb2, zmc1

CHUNK = 64 * 1024


def collect(gen):  # type: ignore[no-untyped-def]
    async def run() -> bytes:
        return b"".join([c async for c in gen])
    return run()


def place(backend: LocalBackend, raw: bytes) -> str:
    key = backend.key_for(101, hashlib.sha256(raw).hexdigest())
    path = backend.path_for(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(raw)
    return key


def setup(tmp_path: Path, **kw: object) -> tuple[LocalBackend, bytes, bytes, KeyStore]:
    kek = make_keystore(tmp_path / "keys")
    key_id, dek = add_dek(tmp_path / "keys", kek, **kw)  # type: ignore[arg-type]
    ks = KeyStore.open(tmp_path / "keys")
    assert ks is not None
    backend = LocalBackend(tmp_path / "files", keystore=ks)
    backend.initialize()
    return backend, key_id, dek, ks


# ---------------------------------------------------------------- key store
def test_no_key_store_is_normal_before_1_7_0(tmp_path: Path) -> None:
    assert KeyStore.open(tmp_path / "keys") is None
    assert describe(tmp_path / "keys")["state"] == "absent"


def test_a_half_present_or_unsafe_key_store_is_refused(tmp_path: Path) -> None:
    keys = tmp_path / "keys"
    make_keystore(keys)
    (keys / "keystore.sqlite3").unlink()
    with pytest.raises(KeyStoreError, match="keystore.sqlite3 is missing"):
        KeyStore.open(keys)
    make_keystore(keys, mode=0o644)
    with pytest.raises(KeyStoreError, match="readable by other users"):
        KeyStore.open(keys)
    os.chmod(keys / "kek", 0o600)
    (keys / "kek").write_bytes(b"short")
    with pytest.raises(KeyStoreError, match="exactly 32 bytes"):
        KeyStore.open(keys)
    assert describe(keys)["state"] == "error"


def test_keys_unwrap_and_missing_destroyed_or_foreign_keys_fail_clearly(tmp_path: Path) -> None:
    keys = tmp_path / "keys"
    kek = make_keystore(keys)
    key_id, dek = add_dek(keys, kek)
    gone, _ = add_dek(keys, kek, destroyed=True)
    ks = KeyStore.open(keys)
    assert ks is not None and ks.dek(key_id) == dek
    assert ks.fingerprint == fingerprint(kek)
    assert kek.hex() not in repr(ks) and dek.hex() not in repr(ks)
    with pytest.raises(KeyMissing):
        ks.dek(os.urandom(16))
    with pytest.raises(KeyDestroyed):
        ks.dek(gone)
    assert ks.summary() == {"fingerprint": fingerprint(kek), "keys": 1, "destroyed": 1}
    (keys / "kek").write_bytes(os.urandom(32))  # another KEK: wrapped keys must not open
    other = KeyStore.open(keys)
    assert other is not None
    with pytest.raises(KeyStoreError, match="does not unwrap"):
        other.dek(key_id)


def test_the_default_key_store_is_outside_the_data_directory(tmp_path: Path) -> None:
    from zikomedia.config import FilesConfig
    config = FilesConfig.from_env({}, data_dir=tmp_path / "data")
    assert not config.keys_dir.is_relative_to(tmp_path / "data")
    assert FilesConfig.from_env({"ZM_KEYS_DIR": str(tmp_path / "k")}, data_dir=tmp_path).keys_dir == tmp_path / "k"


# ---------------------------------------------------------------- ZMBLB2
@pytest.mark.parametrize("size", [0, 1, CHUNK - 1, CHUNK, CHUNK + 1, 3 * CHUNK + 17])
async def test_zmblb2_reads_whole_files_and_every_range(tmp_path: Path, size: int) -> None:
    backend, key_id, dek, _ks = setup(tmp_path)
    data = os.urandom(size)
    key = place(backend, zmblb2(dek, key_id, data))
    assert await collect(backend.read(key)) == data
    for start, end in [(0, 0), (CHUNK - 2, CHUNK + 2), (size // 2, size - 1), (size - 1, None)]:
        if size == 0 or start >= size:
            continue
        stop = size if end is None else min(end, size - 1) + 1
        assert await collect(backend.read(key, start, end)) == data[start:stop]


@pytest.mark.parametrize("damage", ["key_id", "nonce", "length", "chunk_size", "body", "swap",
                                    "truncate", "drop_last", "extra"])
async def test_zmblb2_rejects_every_kind_of_tampering(tmp_path: Path, damage: str) -> None:
    backend, key_id, dek, _ks = setup(tmp_path)
    raw = bytearray(zmblb2(dek, key_id, os.urandom(2 * CHUNK), chunk_size=CHUNK))
    h, step = blob_crypto.HEADER_V2_SIZE, CHUNK + blob_crypto.TAG_SIZE
    if damage == "key_id":
        raw[6] ^= 1
    elif damage == "nonce":
        raw[22] ^= 1
    elif damage == "length":
        raw[h - 1] ^= 1
    elif damage == "chunk_size":
        raw[h - 10] ^= 1
    elif damage == "body":
        raw[h + 5] ^= 1
    elif damage == "swap":
        raw[h:h + 2 * step] = raw[h + step:h + 2 * step] + raw[h:h + step]
    elif damage == "truncate":
        del raw[-1]
    elif damage == "drop_last":
        del raw[h + step:]
    elif damage == "extra":
        raw += b"\0"
    key = place(backend, bytes(raw))
    with pytest.raises((BlobCryptoError, StorageError)):
        await collect(backend.read(key))


async def test_zmblb2_without_a_key_store_or_with_a_destroyed_key_is_never_served(tmp_path: Path) -> None:
    backend, key_id, dek, ks = setup(tmp_path)
    key = place(backend, zmblb2(dek, key_id, b"secret"))
    no_keys = LocalBackend(backend.root)
    with pytest.raises(StorageError, match="no key store"):
        await collect(no_keys.read(key))
    gone, _unused = add_dek(tmp_path / "keys", ks._kek, destroyed=True)  # noqa: SLF001
    key2 = place(backend, zmblb2(os.urandom(32), gone, b"erased"))
    with pytest.raises(StorageError, match="destroyed"):
        await collect(backend.read(key2))


def test_zmblb2_files_are_never_handed_to_telegram_as_raw_bytes(tmp_path: Path) -> None:
    backend, key_id, dek, _ks = setup(tmp_path)
    key = place(backend, zmblb2(dek, key_id, b"x" * 10))
    assert backend._peek_is_encrypted(backend.path_for(key))  # noqa: SLF001


async def test_old_formats_still_read_exactly_as_before(tmp_path: Path) -> None:
    backend, *_ = setup(tmp_path)
    plain = place(backend, b"legacy plain bytes")
    assert await collect(backend.read(plain)) == b"legacy plain bytes"
    v1 = LocalBackend(tmp_path / "v1", encryption_key=os.urandom(32))
    v1.initialize()
    w = v1.new_writer(100)
    w.write(b"zmblb1 data")
    k, _ = v1.commit(w, 1)
    assert await collect(v1.read(k)) == b"zmblb1 data"


# ---------------------------------------------------------------- zmc1 columns
def test_zmc1_round_trip_and_failures(tmp_path: Path) -> None:
    _b, key_id, dek, ks = setup(tmp_path)
    value = zmc1(dek, key_id, "گزارش «نهایی».pdf", table="files", column="name", row_id=5)
    kw = {"table": "files", "column": "name"}
    assert column_crypto.decode(value, row_id=5, keystore=ks, **kw) == "گزارش «نهایی».pdf"
    assert column_crypto.decode("plain.pdf", row_id=5, keystore=None, **kw) == "plain.pdf"
    assert column_crypto.decode(None, row_id=5, keystore=None, **kw) is None
    for bad in [dict(row_id=6, keystore=ks, **kw),                                    # moved row
                dict(row_id=5, keystore=ks, table="files", column="tg_file_id"),     # moved column
                dict(row_id=5, keystore=None, **kw)]:                                # no key store
        with pytest.raises(column_crypto.ColumnCryptoError):
            column_crypto.decode(value, **bad)  # type: ignore[arg-type]
    with pytest.raises(column_crypto.ColumnCryptoError):
        column_crypto.decode("zmc1:not*base64", row_id=5, keystore=ks, **kw)


async def test_the_store_shows_encrypted_names_receipts_and_comments_decrypted(tmp_path: Path) -> None:
    from files_helpers import make_service, store_blob
    svc = await make_service(tmp_path)
    kek = make_keystore(tmp_path / "keys")
    key_id, dek = add_dek(tmp_path / "keys", kek)
    svc.store.keystore = KeyStore.open(tmp_path / "keys")
    tenant = svc.for_tenant(101)
    try:
        f = await store_blob(svc, 101, b"x" * 10, name="placeholder")
        conn = svc.store._require()  # noqa: SLF001
        await conn.execute("UPDATE files SET name = ?, tg_file_id = ? WHERE id = ?",
                           (zmc1(dek, key_id, "secret.pdf", table="files", column="name", row_id=f.id),
                            zmc1(dek, key_id, "AgADtg", table="files", column="tg_file_id", row_id=f.id), f.id))
        got = await tenant.get_file(f.id)
        assert got is not None and got.name == "secret.pdf" and got.tg_file_id == "AgADtg"
        await tenant.create_link(f.id, created_by=7)
        assert (await tenant.list_links())[0][1] == "secret.pdf"
        await tenant.audit("user:7", "comment", str(f.id), "placeholder")
        aid = (await (await conn.execute("SELECT MAX(id) FROM audit")).fetchone())[0]
        await conn.execute("UPDATE audit SET detail = ? WHERE id = ?",
                           (zmc1(dek, key_id, "my comment", table="audit", column="detail", row_id=aid), aid))
        assert (await tenant.audit_log())[0]["detail"] == "my comment"
        plan = await svc.store.create_plan(name="P", quota_mb=1, price_toman=1, duration_days=1, actor="admin:1")
        r = await tenant.submit_receipt(requested_by=7, plan_id=plan.id, amount_toman=1, photo_file_id="ph")
        await conn.execute("UPDATE payment_receipts SET photo_file_id = ? WHERE id = ?",
                           (zmc1(dek, key_id, "PHOTO", table="payment_receipts", column="photo_file_id",
                                 row_id=r.id), r.id))
        assert (await svc.store.get_receipt(r.id)).photo_file_id == "PHOTO"  # type: ignore[union-attr]
        svc.store.keystore = None  # e.g. key store lost: an error, never ciphertext on screen
        with pytest.raises(column_crypto.ColumnCryptoError):
            await tenant.get_file(f.id)
    finally:
        await svc.store.close()


# ---------------------------------------------------------------- migration 13 + status
async def test_migration_13_creates_the_empty_1_7_0_tables(tmp_path: Path) -> None:
    from files_helpers import make_service
    from zikomedia.migrations import LATEST
    svc = await make_service(tmp_path)
    try:
        assert LATEST == 13 and await svc.store.schema_version() == 13
        for table in ("jobs", "deletion_requests", "key_refs"):
            row = await svc.store._fetchone(f"SELECT COUNT(*) AS n FROM {table}")  # noqa: S608, SLF001
            assert row["n"] == 0
    finally:
        await svc.store.close()


def test_status_reports_the_key_store_without_key_material(tmp_path: Path, capsys: object) -> None:
    from zikomedia import status
    keys = tmp_path / "keys"
    kek = make_keystore(keys)
    add_dek(keys, kek)
    env = {"ZM_KEYS_DIR": str(keys)}
    assert status.cmd_status(env, tmp_path, as_json=True, backup_dir=tmp_path / "b") == 0
    out = capsys.readouterr().out  # type: ignore[attr-defined]
    report = json.loads(out)
    assert report["keys"]["state"] == "ok" and report["keys"]["keys"] == 1
    assert kek.hex() not in out
    os.chmod(keys / "kek", 0o644)
    assert status.cmd_status(env, tmp_path, backup_dir=tmp_path / "b") == 1
    assert "ERROR" in capsys.readouterr().out  # type: ignore[attr-defined]
